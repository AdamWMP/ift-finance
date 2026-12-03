"""ONtraport API client + invoice ingest.

Pulls every Invoice (object_id 46), stores it, and aggregates per-contact
payment_status onto raw_students. Replaces the manual paid/collections/
declined tracking.
"""
from __future__ import annotations
import os
from datetime import datetime, timezone

import requests

from .db import INVOICE_STATUS, aggregate_payment_status, get_db

OP_APP_ID  = os.environ.get("OP_APP_ID",  "2_98540_7LPYP2Ces")
OP_API_KEY = os.environ.get("OP_API_KEY", "1l3In6M39GMuhtX")
OP_BASE    = "https://api.ontraport.com/1"
HEADERS    = {"Api-Appid": OP_APP_ID, "Api-Key": OP_API_KEY}
INVOICE_OBJECT_ID = 46
PAGE = 50  # ONtraport's hard cap

DROP_OFF_TAG_ID = 2031  # "Drop off (Not coming back)"
CUSTOMER_TAG_ID = 50    # "Customers" — anyone who's bought a product
DEFERRAL_TAG_PATTERNS = ("deferral",)  # any tag with this substring counts
GRANT_TAG_PATTERNS    = ("dsp", "grant", "tesg", "skillnet")

def _to_float(v) -> float:
    if v in (None, "", "null"): return 0.0
    try: return float(v)
    except (TypeError, ValueError): return 0.0

def _ts_to_iso(v) -> str | None:
    """ONtraport sends timestamps as Unix seconds (string) for some fields,
    YYYY-MM-DD strings for date fields."""
    if not v: return None
    s = str(v)
    if s.isdigit():
        try: return datetime.fromtimestamp(int(s), tz=timezone.utc).date().isoformat()
        except (ValueError, OSError): return None
    return s[:10]  # already a date

def fetch_invoices_for_contacts(contact_ids: list[str]) -> list[dict]:
    """Fetch invoices filtered to a specific list of contact_ids — orders of
    magnitude smaller than the full table.

    ONtraport's `condition` param uses base64-ish JSON. We chunk the IDs to
    keep URL length under 8KB and merge results.
    """
    import time, json as _json
    out = []
    chunks = [contact_ids[i:i+50] for i in range(0, len(contact_ids), 50)]
    for ci, chunk in enumerate(chunks, 1):
        cond = _json.dumps([{
            "field": {"field": "contact_id"},
            "op": "IN",
            "value": {"list": [{"value": c} for c in chunk]},
        }])
        start, sub = 0, []
        while True:
            t0 = time.time()
            # Backoff on 429 — this step runs right after ~1,000 tag calls
            # and was the first casualty of a rate-limit burst (2 Oct 2026).
            for attempt in range(5):
                r = requests.get(f"{OP_BASE}/objects",
                                 params={"objectID": INVOICE_OBJECT_ID, "range": PAGE,
                                         "start": start, "condition": cond},
                                 headers=HEADERS, timeout=30)
                if r.status_code == 429:
                    time.sleep(2 ** attempt)
                    continue
                break
            r.raise_for_status()
            time.sleep(0.3)
            rows = r.json().get("data", [])
            dt = time.time() - t0
            print(f"  chunk {ci}/{len(chunks)} start={start:>3}  +{len(rows):>2} rows ({dt:.1f}s)", flush=True)
            if not rows: break
            sub.extend(rows)
            if len(rows) < PAGE: break
            start += PAGE
        out.extend(sub)
    return out

def fetch_all_invoices(*_, **__):
    raise RuntimeError("Use fetch_invoices_for_contacts(ids) — full pull is too large.")

def ingest_invoices(contact_ids: list[str] | None = None) -> dict:
    if contact_ids is None:
        with get_db() as c:
            contact_ids = sorted({r["contact_id"] for r in c.execute(
                "SELECT DISTINCT contact_id FROM students WHERE contact_id != ''"
            ).fetchall()})
    print(f"fetching invoices for {len(contact_ids)} contacts ...", flush=True)
    rows = fetch_invoices_for_contacts(contact_ids)
    print(f"fetched {len(rows)} invoices total", flush=True)

    by_contact: dict[str, list[dict]] = {}
    with get_db() as c:
        c.execute("DELETE FROM invoices")
        for r in rows:
            code = int(r.get("status") or 0) if r.get("status") not in (None, "") else None
            inv = {
                "id": int(r["id"]),
                "contact_id": str(r.get("contact_id") or "").strip(),
                "status_code": code,
                "status": INVOICE_STATUS.get(code, str(r.get("status"))),
                "total": _to_float(r.get("total")),
                "total_paid": _to_float(r.get("total_paid")),
                "balance": _to_float(r.get("balance")),
                "invoice_date": _ts_to_iso(r.get("invoice_date") or r.get("date")),
                "closed_date": _ts_to_iso(r.get("closed_date")),
                "due_date": _ts_to_iso(r.get("due_date")),
                "last_recharge_date": _ts_to_iso(r.get("last_recharge_date")),
                "recharge_attempts": int(r.get("recharge_attempts") or 0) if r.get("recharge_attempts") not in (None,"","null") else 0,
            }
            c.execute("""
                INSERT INTO invoices (id, contact_id, status_code, status, total,
                    total_paid, balance, invoice_date, closed_date, due_date,
                    last_recharge_date, recharge_attempts)
                VALUES (:id,:contact_id,:status_code,:status,:total,:total_paid,
                    :balance,:invoice_date,:closed_date,:due_date,
                    :last_recharge_date,:recharge_attempts)
            """, inv)
            by_contact.setdefault(inv["contact_id"], []).append(inv)

        # Aggregate payment_status onto students
        updated = 0
        for cid, invs in by_contact.items():
            status = aggregate_payment_status(invs)
            cur = c.execute(
                "UPDATE students SET payment_status=? WHERE contact_id=?",
                (status, cid)).rowcount
            updated += cur

    summary = {
        "invoices_total": len(rows),
        "contacts_with_invoices": len(by_contact),
        "students_status_updated": updated,
        "by_status": {},
    }
    with get_db() as c:
        for r in c.execute(
            "SELECT status, COUNT(*) AS n, ROUND(SUM(total),0) AS total, "
            "ROUND(SUM(total_paid),0) AS paid, ROUND(SUM(balance),0) AS balance "
            "FROM invoices GROUP BY status_code ORDER BY status_code"
        ).fetchall():
            summary["by_status"][r["status"]] = {
                "count": r["n"], "total": r["total"], "paid": r["paid"], "balance": r["balance"],
            }
    return summary

def fetch_contact_meta() -> dict:
    """Get the Contact (objectID=0) field metadata. Used to decode dropdown
    values (e.g. f2288=586 → "2026")."""
    r = requests.get(f"{OP_BASE}/objects/meta", params={"objectID": 0, "format": "byId"},
                     headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json().get("data", {}).get("0", {}).get("fields", {}) or {}

# field_id → CSV column name (mirrors v1's CSV layout). Verified against
# /objects/meta — see comment lookup tables in app/ontraport_meta.txt.
FIELD_MAP = {
    "f2290": "PT Course Qualifications",  "f2291": "PT Course Location",
    "f2292": "PT Course Timetable",       "f2293": "PT Course Start Date",
    "f2294": "PT Course Price",           "f2334": "PT Course Spent",
    "f2296": "PT Course Payment Plan",    "f2295": "PT Payment Method",
    "f2288": "PT Course Year",
    "f2302": "Pilates Course Qualifications", "f2303": "Pilates Course Location",
    "f2304": "Pilates Course Timetable",      "f2305": "Pilates Course Start Date",
    # Pilates Course Spent: switched from f2335 (raw rollup) to f2725
    # (Matwork Pilates Course Fees Spent — sum of Paid purchases where product
    # starts with "Pilates Course"). Clean "starts with" filter matches
    # "Pilates Course" + "Pilates Course Grant Funding" but not "Reformer
    # Pilates Course", so Reformer money can't leak in via the July-24 split.
    "f2306": "Pilates Course Price",          "f2725": "Pilates Course Spent",
    "f2309": "Pilates Course Payment Plan",   "f2538": "Pilates Payment Method",
    "f2300": "Pilates Course Year",
    "f2592": "Reformer Course Qualification", "f2593": "Reformer Course Location",
    "f2594": "Reformer Course Timetable",     "f2595": "Reformer Course Start Date",
    # Reformer Pilates Course Spent: switched from f2599 (raw rollup) to f2726
    # (sum of Paid purchases where product name starts with "Reformer Pilates
    # Course"). Same rationale — filtered rollup, no Matwork/Reformer leak.
    "f2596": "Reformer Course Price",         "f2726": "Reformer Pilates Course Spent",
    "f2598": "Reformer Pilates Payment Plan",
    "f2590": "Reformer Course Year",
    # Follow-on streams — discovered via the "course marker" drop fields; revenue_period
    # comes from earliest paid invoice rather than a stream-specific Year field
    # (see backfill_followon_periods in queries.py).
    "f2318": "S&C Course",          "f2316": "S&C Location",
    "f2317": "S&C Qualification",   "f2315": "S&C Start Date",
    "f2319": "S&C Price",           "f2322": "S&C Spent",
    "f2321": "S&C Payment Plan",
    "f2323": "PPN Course",          "f2324": "PPN Price",
    "f2327": "PPN Spent",           "f2326": "PPN Payment Plan",
    "f2329": "AN Course",           "f2330": "AN Price",
    "f2333": "AN Spent",            "f2332": "AN Payment Plan",
    "f2614": "FBA Enrolled",        "f2615": "FBA Start Date",
    "f2616": "FBA Price",           "f2617": "FBA Spent",
}

# Year option IDs that map to "2026" — different per course (!)
# 2026-09-15: Pilates and Reformer year dropdowns were rebuilt in ONtraport
# (option IDs reassigned). Discovery for those two streams was returning
# zero rows against the old IDs — hence attendance rosters missing entire
# Pilates + Reformer cohorts. Verified against /objects/meta:
#   f2288 (PT):       586 = 2026  (unchanged)
#   f2300 (Pilates):  754 = 2026  (was 587)
#   f2590 (Reformer): 760 = 2026  (was 616)
YEAR_2026 = {
    "f2288": "586",  # PT
    "f2300": "754",  # Pilates
    "f2590": "760",  # Reformer
}

# NOTE: Follow-on stream discovery (S&C / PPN / AN / FBA) intentionally
# disabled — those streams come from the Sales Board only to keep finances
# matching the SB exactly and to avoid old-term contacts (whose course marker
# is still set from a prior term) appearing in the current view.
# If we re-enable later, the marker constants needed are:
#   f2318=528 (S&C), f2323=529 (PPN), f2329=530 (AN), f2614=1 (FBA Enrolled)

def _decode_value(field_id: str, raw, fields_meta: dict):
    """Translate ONtraport raw values to human-readable strings."""
    if raw in (None, "", "0"): return ""
    meta = fields_meta.get(field_id, {})
    ftype = meta.get("type")
    s = str(raw).strip()
    if ftype == "drop":
        opts = meta.get("options") or {}
        return opts.get(s, s)
    if ftype == "fulldate" or ftype == "timestamp":
        if s.isdigit():
            from datetime import datetime, timezone
            try: return datetime.fromtimestamp(int(s), tz=timezone.utc).strftime("%-d-%-m-%Y")
            except (ValueError, OSError): return ""
        return s
    if ftype == "price":
        try: return f"{float(s):.2f}"
        except ValueError: return s
    return s

def _discover_by_condition(cond_obj: dict, label: str, ids: set[str]) -> None:
    """Helper: paginate a single OP search condition and add matching IDs."""
    import json as _json
    cond = _json.dumps([cond_obj])
    start = 0
    while True:
        r = requests.get(f"{OP_BASE}/objects",
                         params={"objectID": 0, "range": PAGE, "start": start,
                                 "condition": cond, "listFields": "id"},
                         headers=HEADERS, timeout=30)
        r.raise_for_status()
        rows = r.json().get("data", []) or []
        for row in rows:
            cid = str(row.get("id", "")).strip()
            if cid: ids.add(cid)
        print(f"  {label}: +{len(rows)} (total {len(ids)})", flush=True)
        if len(rows) < PAGE: break
        start += PAGE


def discover_s26_contact_ids() -> list[str]:
    """Find every contact enrolled in a PT / Pilates / Reformer course.

    Primary discovery: PT Year = 2026 (f2288=586 — still populated).
    Fallback discovery: any contact with a Pilates OR Reformer Start Date
    set. The Pilates + Reformer Year drops (f2300, f2590) were rebuilt in
    ONtraport and are no longer populated by the sales automation, so
    Year-based lookup returns zero rows for those two streams. Start-date
    lookup catches every enrollee; period assignment downstream
    (period_for) tags them into the correct term (S26 / A25 / A26 / …).

    Reformer-only contacts are fetched + decoded but never written as student
    rows (Reformer revenue lives on the Sales Board, not in raw_students).
    Follow-on streams (S&C / PPN / AN / FBA / NutriCert) are intentionally
    NOT discovered here — those revenues come from the Sales Board aggregate
    cells only, which avoids both double-counting and old-term contact leak.
    """
    ids: set[str] = set()
    # PT — still identified via Year dropdown. 2025 is included so the
    # seeded A25 rows get their `spent` refreshed every sync (the live
    # replacement for the A25 workbook's phone-number SUMIFS); the ingest
    # guard on is_seeded means nothing else on those rows is touched.
    for value, label in (("774", "PT 2027"), ("586", "PT 2026"), ("543", "PT 2025")):
        _discover_by_condition(
            {"field": {"field": "f2288"}, "op": "=", "value": {"value": value}},
            f"f2288={value} ({label})", ids,
        )
    # PT fallback by start date, same as Pilates/Reformer: the Year dropdown
    # gains a new option id every year (2027 = 774) and nothing here knew
    # about it, so 50 PT students starting Jan/Mar 2027 were counted in no
    # term at all (3 Dec 2026). Any PT start from 2027 on is now found
    # whatever the Year field says.
    _discover_by_condition(
        {"field": {"field": "f2293"}, "op": ">=", "value": {"value": "1798761600"}},  # 2027-01-01 UTC
        "f2293>=2027-01-01 (PT start date)", ids,
    )
    # Pilates — fallback to Start Date populated
    _discover_by_condition(
        {"field": {"field": "f2305"}, "op": ">", "value": {"value": "0"}},
        "f2305>0 (Pilates start date set)", ids,
    )
    # Reformer — fallback to Start Date populated
    _discover_by_condition(
        {"field": {"field": "f2595"}, "op": ">", "value": {"value": "0"}},
        "f2595>0 (Reformer start date set)", ids,
    )
    return sorted(ids)

def fetch_contacts_full(contact_ids: list[str]) -> list[dict]:
    """Fetch full contact records and decode dropdowns/dates/prices.
    Returns rows shaped like the .op_live_s26.csv columns expected by ingest.

    Rate-limit resilient: 300ms delay between batches, exponential backoff
    on 429. Without this, a large discovery (800+ contacts × 50/batch = 16+
    back-to-back API calls) trips ONtraport's rate limiter and callers
    that fall back to the stale CSV get an incomplete picture.
    """
    import time as _time
    if not contact_ids: return []
    fields_meta = fetch_contact_meta()
    out = []
    # ONtraport's batch-by-IDs endpoint accepts up to 50 ids at once
    for chunk_start in range(0, len(contact_ids), 50):
        chunk = contact_ids[chunk_start:chunk_start+50]
        ids_param = ",".join(chunk)
        # Retry with exponential backoff on 429 / transient failure
        rows = []
        for attempt in range(5):
            r = requests.get(f"{OP_BASE}/objects",
                             params={"objectID": 0, "ids": ids_param},
                             headers=HEADERS, timeout=30)
            if r.status_code == 429:
                wait = 2 ** attempt
                print(f"  rate-limited on batch {chunk_start}-{chunk_start+50}; sleeping {wait}s (attempt {attempt+1}/5)", flush=True)
                _time.sleep(wait)
                continue
            r.raise_for_status()
            rows = r.json().get("data", []) or []
            break
        # Pace future batches to stay under the limiter
        _time.sleep(0.3)
        for c in rows:
            row = {
                "Contact ID":  str(c.get("id", "")),
                "Name":        f"{(c.get('firstname') or '').strip()} {(c.get('lastname') or '').strip()}".strip(),
                "Last Name":   (c.get("lastname") or "").strip(),
                "Email":       (c.get("email") or "").strip(),
                "SMS Number":  (c.get("sms_number") or c.get("cell_phone") or "").strip(),
                # EUR / GBP — Derry, Harlow and Braintree students pay in £.
                "Currency":    (c.get("last_currency_used") or "").strip().upper(),
            }
            for fid, col in FIELD_MAP.items():
                row[col] = _decode_value(fid, c.get(fid), fields_meta)
            out.append(row)
    return out

def refresh_s26_csv() -> dict:
    """Top-level fetcher: discover + fetch + write to .op_live_s26.csv.
    Replaces the v1 ID-list-based sync. Adds new sales automatically."""
    import csv
    from .db import DATA_DIR
    csv_path = DATA_DIR / ".op_live_s26.csv"
    print(f"discovering S26 contacts in ONtraport …", flush=True)
    ids = discover_s26_contact_ids()
    print(f"  found {len(ids)} S26 contact IDs", flush=True)
    rows = fetch_contacts_full(ids)
    print(f"  fetched + decoded {len(rows)} contacts", flush=True)
    if not rows: return {"count": 0}
    # Build CSV columns from union of keys in fetched rows + a stable preferred order
    preferred = ["Contact ID","Name","Last Name","Email","SMS Number","Currency"] + list(FIELD_MAP.values())
    extras = sorted({k for r in rows for k in r if k not in preferred})
    cols = preferred + extras
    with csv_path.open("w", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows: w.writerow(r)
    print(f"  wrote {csv_path.name}", flush=True)
    return {"count": len(rows), "ids": len(ids)}


def fetch_tags() -> dict[int, str]:
    """All tags in the account → {id: name}."""
    out, start = {}, 0
    while True:
        r = requests.get(f"{OP_BASE}/objects",
                         params={"objectID": 14, "range": PAGE, "start": start},
                         headers=HEADERS, timeout=30)
        r.raise_for_status()
        rows = r.json().get("data", [])
        if not rows: break
        for row in rows:
            try: out[int(row["tag_id"])] = (row.get("tag_name") or "").strip()
            except (KeyError, ValueError, TypeError): continue
        if len(rows) < PAGE: break
        start += PAGE
    return out

def fetch_contact_tag_map(contact_ids: list[str]) -> dict[str, list[int]]:
    """For each contact_id, list of tag IDs they're tagged with.
    Uses the Contact's `contact_cat` field, which contains a comma-list
    of tag IDs (ONtraport convention)."""
    import time as _time
    out: dict[str, list[int]] = {cid: [] for cid in contact_ids}

    def _parse(raw: str) -> list[int]:
        raw = (raw or "").strip().strip("*/")
        if not raw: return []
        ids = []
        for tok in raw.replace("*/*", ",").split(","):
            tok = tok.strip().strip("*").strip("/")
            if tok.isdigit(): ids.append(int(tok))
        return ids

    # Batched: the /objects?ids= endpoint returns contact_cat for up to 50
    # contacts per call, so ~1,000 contacts is ~20 requests instead of
    # ~1,000. (The per-contact /object loop this replaced was the source
    # of the 429 storms that starved the invoice step — 2 Oct 2026.)
    for i in range(0, len(contact_ids), 50):
        chunk = contact_ids[i:i + 50]
        try:
            for attempt in range(5):
                r = requests.get(f"{OP_BASE}/objects",
                                 params={"objectID": 0, "ids": ",".join(chunk),
                                         "listFields": "id,contact_cat"},
                                 headers=HEADERS, timeout=30)
                if r.status_code == 429:
                    _time.sleep(2 ** attempt)
                    continue
                break
            r.raise_for_status()
            for c in r.json().get("data", []) or []:
                out[str(c.get("id") or "")] = _parse(c.get("contact_cat"))
        except Exception as e:
            print(f"  tag fetch failed for batch {i}-{i + len(chunk)}: {e}", flush=True)
        _time.sleep(0.3)
    return out

def fetch_contact_diagnostics(contact_ids: list[str]) -> list[dict]:
    """For each contact, pull back the modification timestamp and every rollup
    that could explain a 'money moved' story:
      • dlm — date modified (unix)
      • f2725 — Matwork Pilates Course Fees Spent (filtered rollup)
      • f2726 — Reformer Pilates Course Fees Spent (filtered rollup)
      • f2334 — PT Course Spent (rollup)
      • f2305 — Pilates Course Start Date
      • f2595 — Reformer Course Start Date
      • f2293 — PT Course Start Date
    Batches of 50 (ONtraport hard cap). Returns list of dicts sorted by dlm desc.
    """
    from datetime import datetime as _dt, timezone as _tz
    if not contact_ids:
        return []
    fields = "id,firstname,lastname,dlm,f2725,f2726,f2334,f2305,f2595,f2293"
    out = []
    for i in range(0, len(contact_ids), 50):
        chunk = contact_ids[i:i+50]
        r = requests.get(
            f"{OP_BASE}/objects",
            params={"objectID": 0, "ids": ",".join(chunk), "listFields": fields},
            headers=HEADERS, timeout=30,
        )
        r.raise_for_status()
        for c in r.json().get("data", []) or []:
            dlm_raw = c.get("dlm") or ""
            dlm_iso = None
            if str(dlm_raw).isdigit():
                try:
                    dlm_iso = _dt.fromtimestamp(int(dlm_raw), tz=_tz.utc).isoformat(timespec="seconds")
                except (ValueError, OSError):
                    pass
            out.append({
                "contact_id":   str(c.get("id") or ""),
                "name":         f"{c.get('firstname') or ''} {c.get('lastname') or ''}".strip(),
                "dlm":          dlm_iso,
                "dlm_raw":      dlm_raw,
                "pilates_spent": _to_float(c.get("f2725")),
                "reformer_spent":_to_float(c.get("f2726")),
                "pt_spent":      _to_float(c.get("f2334")),
                "pilates_start_raw": c.get("f2305") or "",
                "reformer_start_raw":c.get("f2595") or "",
                "pt_start_raw":  c.get("f2293") or "",
            })
    out.sort(key=lambda x: (x["dlm"] or ""), reverse=True)
    return out


def apply_tags() -> dict:
    """Set is_dropoff / is_deferral / is_grant flags on students from
    their ONtraport tags."""
    print("fetching tag dictionary …", flush=True)
    tag_names = fetch_tags()
    print(f"  {len(tag_names)} tags loaded", flush=True)

    with get_db() as c:
        contact_ids = [r["contact_id"] for r in c.execute(
            "SELECT DISTINCT contact_id FROM students WHERE contact_id != ''"
        ).fetchall()]
    print(f"fetching tags for {len(contact_ids)} contacts …", flush=True)
    contact_tags = fetch_contact_tag_map(contact_ids)

    from .db import extract_origin_period
    counts = {"dropoff": 0, "deferral": 0, "grant": 0}
    with get_db() as c:
        for cid, tag_ids in contact_tags.items():
            names = [tag_names.get(tid, "").lower() for tid in tag_ids]
            joined = " ".join(names)
            is_dropoff  = 1 if (DROP_OFF_TAG_ID in tag_ids) else 0
            is_deferral = 1 if any(p in joined for p in DEFERRAL_TAG_PATTERNS) else 0
            is_grant    = 1 if any(p in joined for p in GRANT_TAG_PATTERNS) else 0
            # For deferrals, look at every tag on the contact and pick the
            # first one containing a term marker (S25 / A25 / S26 …). That's
            # the term the sale was originally made in — where revenue must
            # stay counted, so the current term doesn't double-count them.
            origin_period = ""
            if is_deferral:
                for name in names:
                    if "deferral" in name:
                        origin_period = extract_origin_period(name)
                        if origin_period: break
            counts["dropoff"]  += is_dropoff
            counts["deferral"] += is_deferral
            counts["grant"]    += is_grant
            # Seeded historical rows (A25/S25 imports) carry the flags the
            # workbook defined for that term; ONtraport's tags describe the
            # contact's CURRENT state and must not overwrite them.
            c.execute("""
                UPDATE students
                SET is_dropoff = ?,
                    is_deferral = MAX(is_deferral, ?),
                    is_grant   = MAX(is_grant, ?)
                WHERE contact_id = ? AND COALESCE(is_seeded, 0) = 0
            """, (is_dropoff, is_deferral, is_grant, cid))
            # Anchor revenue_period to the origin term (where the sale was
            # actually made). Only when we know it — leave existing value
            # alone if the deferral tag has no term marker. On seeded rows
            # the only permitted write is filling a blank origin on a row
            # the seed already marked as a deferral.
            # Seeded rows: never — the workbook's origin is final. Live rows:
            # never INTO a workbook-owned term (that term's money is the
            # sheet's; such a row is held out as 'unlisted' instead).
            if is_deferral and origin_period:
                from .db import seeded_terms as _seeded_terms
                if origin_period not in _seeded_terms():
                    c.execute("""
                        UPDATE students SET revenue_period = ?
                        WHERE contact_id = ? AND revenue_period != ?
                          AND COALESCE(is_seeded, 0) = 0
                    """, (origin_period, cid, origin_period))
    print("tags applied:", counts, flush=True)
    return counts

def ingest_open_orders() -> dict:
    """Pull every ONtraport open order (a payment plan that is still
    billing) into open_orders. An order counts as live when its next
    payment date is no more than 45 days in the past. The table is replaced
    wholesale, but only after a complete pull, so a failed pull can never
    make every student look plan-less."""
    import json as _json, time as _time
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    since = int((_dt.now(_tz.utc) - _td(days=45)).timestamp())
    cond = _json.dumps([{"field": {"field": "payment_next_date"}, "op": ">=", "value": {"value": str(since)}}])
    rows, start = [], 0
    while True:
        for attempt in range(5):
            r = requests.get(f"{OP_BASE}/objects",
                             params={"objectID": 52, "range": PAGE, "start": start, "condition": cond,
                                     "listFields": "id,contact_id,name,payment_next_date,next_sub,transactions_remaining,currency"},
                             headers=HEADERS, timeout=30)
            if r.status_code == 429:
                _time.sleep(2 ** attempt); continue
            break
        r.raise_for_status()
        data = r.json().get("data", []) or []
        rows += data
        if len(data) < PAGE: break
        start += PAGE
        _time.sleep(0.3)
    with get_db() as c:
        c.execute("DELETE FROM open_orders")
        for x in rows:
            nd = x.get("payment_next_date")
            nd_iso = _dt.fromtimestamp(int(nd), tz=_tz.utc).date().isoformat() if nd and str(nd).isdigit() else ""
            name = x.get("name") or ""
            c.execute("INSERT OR REPLACE INTO open_orders VALUES (?,?,?,?,?,?,?,?)",
                      (str(x["id"]), str(x.get("contact_id") or ""), name, nd_iso,
                       _to_float(x.get("next_sub")), int(_to_float(x.get("transactions_remaining")) or 0),
                       (x.get("currency") or "EUR").upper(), 1 if "course" in name.lower() else 0))
    print(f"  open orders: {len(rows)} live payment plans", flush=True)
    return {"open_orders": len(rows)}


if __name__ == "__main__":
    import json, sys
    if "tags" in sys.argv:
        print(json.dumps(apply_tags(), indent=2))
    else:
        print(json.dumps(ingest_invoices(), indent=2))
