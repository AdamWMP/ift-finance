"""Read-side queries for the dashboard. Period-aware."""
from __future__ import annotations
import re
from collections import defaultdict
from datetime import date, timedelta
from .db import CATEGORY_STREAM, SALE_VALUE, SALES_TARGETS, get_db

# --- Money-in rule (Adam, 2 Oct 2026) ----------------------------------------
# One rule for every headline and breakdown, every term:
#   collected = everything that actually landed, drop-offs included
#   expected  = what can still be counted: active students' price, plus
#               whatever a drop-off paid before leaving (their unpaid
#               remainder will never arrive, so it is not "potential")
#   lost      = that unpaid remainder, surfaced beside the headline
# This is the workbook's G2 (= potential − lost). Before this the hero
# excluded drop-offs from both sides (silently dropping real money) while
# the Simon panel and the sales bar included them on both sides, so the
# two never reconciled.
EXPECTED_SQL  = "CASE WHEN COALESCE(is_dropoff,0)=1 THEN COALESCE(spent,0) ELSE COALESCE(price,0) END"
COLLECTED_SQL = "COALESCE(spent,0)"
LOST_SQL      = "CASE WHEN COALESCE(is_dropoff,0)=1 THEN MAX(COALESCE(price,0)-COALESCE(spent,0),0) ELSE 0 END"
ACTIVE_HEADCOUNT_SQL  = "COUNT(DISTINCT CASE WHEN COALESCE(is_dropoff,0)=0 THEN contact_id END)"
DROPOFF_HEADCOUNT_SQL = "COUNT(DISTINCT CASE WHEN COALESCE(is_dropoff,0)=1 THEN contact_id END)"


def shorten_plan(s: str | None) -> str:
    """Compress messy payment-plan strings into a short readable form.

    Examples handled:
      "300 + 10 x 205"             → "€300 + 10×€205"
      "500 dep + 262.50 x 8 months"→ "€500 + 8×€263"
      "Paid in Full — €1000"       → "Paid in full · €1,000"
      "€2000 deposit + €160.00/mo x 5 months (billed 30th)" → "€2,000 + 5×€160"
    """
    if not s: return ""
    raw = s.strip()
    if not raw: return ""
    # Paid in full
    if re.search(r"paid\s*in\s*full", raw, re.I):
        m = re.search(r"€?\s*([\d,]+(?:\.\d+)?)", raw)
        return f"Paid in full · €{int(float(m.group(1).replace(',',''))):,}" if m else "Paid in full"
    # Extract numeric tokens (deposit + instalments)
    # Patterns we look for: "N x €Y" / "€Y x N" / "N * Y" / "N x Y months"
    nums = re.findall(r"([\d,]+(?:\.\d+)?)", raw)
    if not nums: return raw[:30]
    try: deposit = int(float(nums[0].replace(",", "")))
    except (ValueError, IndexError): deposit = 0
    # try N × amount
    m = re.search(r"(\d+)\s*[x*×]\s*€?\s*([\d,.]+)", raw)
    if m:
        try:
            n = int(m.group(1)); amt = int(float(m.group(2).replace(",", "")))
            return f"€{deposit:,} + {n}×€{amt:,}"
        except ValueError: pass
    # try amount × N
    m = re.search(r"€?([\d,.]+)\s*[x*×]\s*(\d+)", raw)
    if m:
        try:
            n = int(m.group(2)); amt = int(float(m.group(1).replace(",", "")))
            return f"€{deposit:,} + {n}×€{amt:,}"
        except ValueError: pass
    # First-day style: "1500+1300(First Day)"
    if re.search(r"first\s*day", raw, re.I) and len(nums) >= 2:
        try:
            d = int(float(nums[0].replace(",", "")))
            f = int(float(nums[1].replace(",", "")))
            return f"€{d:,} + €{f:,} day 1"
        except ValueError: pass
    return raw[:32] + ("…" if len(raw) > 32 else "")


def deposit_from_plan(s: str | None) -> float:
    if not s: return 0.0
    m = re.search(r"([\d,]+(?:\.\d+)?)", s)
    if not m: return 0.0
    try: return float(m.group(1).replace(",", ""))
    except ValueError: return 0.0


def avg_deposit(period: str) -> dict:
    """Average deposit per S26 student with a payment plan."""
    with get_db() as c:
        rs = c.execute("""
            SELECT payment_plan, spent FROM students
            WHERE revenue_period=? AND is_dropoff=0 AND payment_plan != ''
        """, (period,)).fetchall()
    deposits = []
    for r in rs:
        d = deposit_from_plan(r["payment_plan"])
        if 0 < d <= (r["spent"] or 0) + 50:  # plausible: deposit must be ≤ what they paid
            deposits.append(d)
    if not deposits:
        return {"count": 0, "avg": 0, "min": 0, "max": 0}
    return {
        "count": len(deposits),
        "avg": sum(deposits) / len(deposits),
        "min": min(deposits),
        "max": max(deposits),
    }


def search(q: str, limit: int = 12) -> list[dict]:
    """Quick search across students, groups and invoices for the ⌘K palette."""
    needle = (q or "").strip().lower()
    if len(needle) < 2: return []
    like = f"%{needle}%"
    out = []
    with get_db() as c:
        for r in c.execute("""
            SELECT contact_id, first_name, last_name, email, stream, group_id
            FROM students
            WHERE LOWER(first_name||' '||last_name) LIKE ?
               OR LOWER(email) LIKE ?
               OR contact_id = ?
            GROUP BY contact_id LIMIT ?
        """, (like, like, needle, limit)).fetchall():
            name = f"{r['first_name']} {r['last_name']}".strip() or f"Contact {r['contact_id']}"
            out.append({"kind": "student", "label": name,
                        "sub": f"{r['stream']} · CID {r['contact_id']} · {r['email'] or ''}",
                        "url": f"/group?id={r['group_id']}#cid-{r['contact_id']}"})
        for r in c.execute("""
            SELECT DISTINCT group_id, stream, location, start_date, timetable
            FROM students WHERE LOWER(group_id) LIKE ? LIMIT ?
        """, (like, limit)).fetchall():
            out.append({"kind": "group", "label": friendly_group_label(r["stream"], r["location"], r["start_date"], r["timetable"]),
                        "sub": r["group_id"],
                        "url": f"/group?id={r['group_id']}"})
        if needle.isdigit():
            for r in c.execute("SELECT id, contact_id, total, status FROM invoices WHERE id=? LIMIT 1", (int(needle),)).fetchall():
                out.append({"kind": "invoice", "label": f"Invoice #{r['id']}",
                            "sub": f"€{r['total'] or 0:.0f} · {r['status']}",
                            "url": f"https://app.ontraport.com/#!/invoice/edit&id={r['id']}"})
    return out[:limit]


def today_panel(period: str | None = None) -> dict:
    """Activity windows: today, last 7 days. New sales = contacts whose
    very first invoice falls in the window.

    Period-scoped: every figure is filtered to contacts whose revenue_period
    matches `period`. This stops S26 invoice activity leaking onto the A25
    view (and vice-versa). When period is None, no scoping — useful for an
    "all activity" debug pull but not what the dashboard uses.
    """
    today_iso = date.today().isoformat()
    week_ago  = (date.today() - timedelta(days=7)).isoformat()

    # Build a reusable JOIN/WHERE fragment for period-scoping. Note we use
    # EXISTS rather than JOIN so an invoice without a student row (e.g. a
    # corporate B2B) is consistently excluded once period is set.
    if period:
        period_filter = (
            " AND EXISTS (SELECT 1 FROM students s "
            "             WHERE s.contact_id = invoices.contact_id "
            "               AND s.revenue_period = ?)"
        )
        period_args = (period,)
    else:
        period_filter = ""
        period_args = ()

    with get_db() as c:
        # Payments closed today + last 7d (period-scoped)
        paid_today = c.execute(f"""
            SELECT COUNT(*) AS n, COALESCE(SUM(total_paid),0) AS amt
            FROM invoices
            WHERE status_code=1
              AND COALESCE(closed_date, invoice_date, '') = ?
              {period_filter}
        """, (today_iso, *period_args)).fetchone()
        paid_week = c.execute(f"""
            SELECT COUNT(*) AS n, COALESCE(SUM(total_paid),0) AS amt
            FROM invoices
            WHERE status_code=1
              AND COALESCE(closed_date, invoice_date, '') >= ?
              {period_filter}
        """, (week_ago, *period_args)).fetchone()

        # New sales: contacts whose first ever invoice is within window AND
        # whose student row's revenue_period matches.
        new_sales_today = c.execute(f"""
            SELECT COUNT(DISTINCT first_inv.contact_id) AS n,
                   COALESCE(SUM(first_inv.total),0) AS amt
            FROM (
                SELECT contact_id, MIN(invoice_date) AS first_date, total
                FROM invoices GROUP BY contact_id
            ) first_inv
            WHERE first_inv.first_date = ?
              {('AND EXISTS (SELECT 1 FROM students s WHERE s.contact_id = first_inv.contact_id AND s.revenue_period = ?)') if period else ''}
        """, (today_iso, *period_args)).fetchone()
        new_sales_week = c.execute(f"""
            SELECT COUNT(DISTINCT first_inv.contact_id) AS n,
                   COALESCE(SUM(first_inv.total),0) AS amt
            FROM (
                SELECT contact_id, MIN(invoice_date) AS first_date, total
                FROM invoices GROUP BY contact_id
            ) first_inv
            WHERE first_inv.first_date >= ?
              {('AND EXISTS (SELECT 1 FROM students s WHERE s.contact_id = first_inv.contact_id AND s.revenue_period = ?)') if period else ''}
        """, (week_ago, *period_args)).fetchone()

        failures_week = c.execute(f"""
            SELECT COUNT(DISTINCT contact_id) AS n FROM invoices
            WHERE status_code IN (0, 5) AND last_recharge_date >= ?
              {period_filter}
        """, (week_ago, *period_args)).fetchone()

        certs_today = c.execute("""
            SELECT COUNT(*) AS n FROM students
            WHERE cert_issued=1 AND substr(cert_issued_at,1,10) = ?
              AND (? IS NULL OR revenue_period = ?)
        """, (today_iso, period, period)).fetchone()

        # 5 most recent new sales for the live feed (period-scoped via JOIN)
        recent = c.execute(f"""
            SELECT first_inv.contact_id, first_inv.first_date, first_inv.total,
                   s.first_name, s.last_name, s.stream, s.location, s.start_date
            FROM (
                SELECT contact_id, MIN(invoice_date) AS first_date, MAX(total) AS total
                FROM invoices GROUP BY contact_id
            ) first_inv
            {'INNER JOIN' if period else 'LEFT JOIN'} students s ON s.contact_id = first_inv.contact_id
            {'AND s.revenue_period = ?' if period else ''}
            WHERE first_inv.first_date >= ?
            ORDER BY first_inv.first_date DESC LIMIT 8
        """, ((period, week_ago) if period else (week_ago,))).fetchall()

    return {
        "today": {
            "new_payments":  paid_today["n"]  or 0,
            "new_payments_amt": paid_today["amt"] or 0,
            "new_sales":     new_sales_today["n"] or 0,
            "new_sales_amt": new_sales_today["amt"] or 0,
            "certs_issued":  certs_today["n"] or 0,
        },
        "week": {
            "new_payments":  paid_week["n"]  or 0,
            "new_payments_amt": paid_week["amt"] or 0,
            "new_sales":     new_sales_week["n"] or 0,
            "new_sales_amt": new_sales_week["amt"] or 0,
            "failures":      failures_week["n"] or 0,
        },
        "recent_sales": [
            {
                "contact_id": r["contact_id"],
                "name": (f"{r['first_name'] or ''} {r['last_name'] or ''}".strip() or f"Contact {r['contact_id']}"),
                "date": r["first_date"],
                "total": r["total"] or 0,
                "stream": r["stream"] or "—",
                "location": r["location"] or "—",
                "url": f"/group?id={(r['stream'] or '')} · {(r['location'] or '—')} · {(r['start_date'] or 'TBD')}",
            }
            for r in recent
        ],
    }


def cohort_forecast(group_id: str) -> dict | None:
    """Linear projection: at current daily collection rate, when does the
    cohort hit 100%?"""
    with get_db() as c:
        rs = c.execute("""
            SELECT MIN(start_date) AS start, SUM(price) AS expected, SUM(spent) AS collected
            FROM students WHERE group_id=?
        """, (group_id,)).fetchone()
    if not rs or not rs["expected"]: return None
    expected = rs["expected"] or 0
    collected = rs["collected"] or 0
    pct = (collected / expected * 100) if expected else 0
    try:
        start = date.fromisoformat((rs["start"] or "")[:10])
    except (ValueError, TypeError): return None
    days_running = max(1, (date.today() - start).days + 30)  # +30 so very-fresh cohorts don't divide by ~0
    daily_rate = collected / days_running if days_running else 0
    if daily_rate <= 0:
        return {"pct": pct, "summary": f"{pct:.0f}% collected · no payments yet, can't forecast"}
    days_remaining = (expected - collected) / daily_rate
    target_date = date.today() + timedelta(days=int(days_remaining))
    return {
        "pct": pct,
        "daily_rate": daily_rate,
        "target_date": target_date.isoformat(),
        "summary": f"At current rate (~€{daily_rate:.0f}/day) this cohort lands at 100% by {target_date.strftime('%-d %b %Y')}",
    }


def get_note(contact_id: str, stream: str = "") -> str:
    with get_db() as c:
        r = c.execute("SELECT body FROM notes WHERE contact_id=? AND stream=?",
                      (contact_id, stream)).fetchone()
    return (r["body"] if r else "") or ""


def set_note(contact_id: str, stream: str, body: str) -> None:
    with get_db() as c:
        c.execute("""
            INSERT INTO notes (contact_id, stream, body, updated_at)
            VALUES (?, ?, ?, datetime('now'))
            ON CONFLICT(contact_id, stream) DO UPDATE
              SET body=excluded.body, updated_at=datetime('now')
        """, (contact_id, stream, body or ""))


def all_notes_for_contacts(contact_ids: list[str]) -> dict[str, str]:
    if not contact_ids: return {}
    placeholders = ",".join("?" * len(contact_ids))
    with get_db() as c:
        rs = c.execute(
            f"SELECT contact_id, stream, body FROM notes WHERE contact_id IN ({placeholders})",
            contact_ids,
        ).fetchall()
    return {r["contact_id"]: r["body"] or "" for r in rs}


def record_snapshot(period: str, snapshot_date: str | None = None) -> dict:
    """Capture today's sales-equivalent + revenue for `period`.
    Same-day re-runs overwrite (date+period is the unique key), so the
    10-min sync loop keeps the trailing point fresh until the day rolls over."""
    s = sales_summary(period)
    d = snapshot_date or date.today().isoformat()
    with get_db() as c:
        c.execute("""
            INSERT INTO snapshots (snapshot_date, period, sales_count, revenue)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(snapshot_date, period) DO UPDATE SET
                sales_count = excluded.sales_count,
                revenue     = excluded.revenue,
                created_at  = datetime('now')
        """, (d, period, int(round(s["sales"])), float(s["collected"])))
    return {"date": d, "period": period, "sales": s["sales"], "revenue": s["collected"]}


# --- Wayback: full daily snapshots ------------------------------------------
# Every sync writes a full copy of the students table + the Sales Board
# categories into snapshot tables keyed on snapshot_date. That's enough to
# rebuild macro / by_stream / by_location / student list for any past day —
# powers /admin/wayback which lets Adam click through history like a
# Time Machine.

def capture_daily_snapshot(snapshot_date: str | None = None) -> dict:
    """Write today's full student + sales-board state into the snapshot
    tables. Idempotent (INSERT OR REPLACE) so re-runs on the same day just
    overwrite. Called from the end of the sync pipeline.
    """
    d = snapshot_date or date.today().isoformat()
    with get_db() as c:
        # Clear any prior write for this date (per-day snapshot = latest only)
        c.execute("DELETE FROM student_snapshot   WHERE snapshot_date=?", (d,))
        c.execute("DELETE FROM sales_board_snapshot WHERE snapshot_date=?", (d,))
        # Students
        n_students = c.execute("""
            INSERT INTO student_snapshot
              (snapshot_date, contact_id, stream, first_name, last_name,
               email, location, start_date, qualification,
               price, spent, class_period, revenue_period,
               is_dropoff, is_deferral, payment_status, payment_method)
            SELECT ?, contact_id, stream, first_name, last_name,
                   email, location, start_date, qualification,
                   COALESCE(price,0), COALESCE(spent,0),
                   class_period, revenue_period,
                   COALESCE(is_dropoff,0), COALESCE(is_deferral,0),
                   payment_status, payment_method
            FROM students
        """, (d,)).rowcount
        # Sales Board categories per period
        n_sb = c.execute("""
            INSERT INTO sales_board_snapshot (snapshot_date, period, category, amount)
            SELECT ?, period, category, SUM(amount)
              FROM transactions
             WHERE source='sales_board' AND direction='in'
             GROUP BY period, category
        """, (d,)).rowcount
    return {"date": d, "students": n_students, "sales_board_rows": n_sb}


def wayback_dates() -> list[str]:
    """Every distinct snapshot_date on file — most recent first."""
    with get_db() as c:
        rs = c.execute("""
            SELECT DISTINCT snapshot_date FROM student_snapshot
             UNION
            SELECT DISTINCT snapshot_date FROM sales_board_snapshot
             ORDER BY 1 DESC
        """).fetchall()
    return [r[0] for r in rs]


def _sb_snapshot_by_category(snapshot_date: str, period: str,
                              *, exclude_overlapping: bool = True) -> dict[str, float]:
    """Point-in-time analogue of _sales_board_by_category. Overlap detection
    uses student_snapshot for the same date so historical numbers reflect
    what the live dashboard would have shown that day."""
    with get_db() as c:
        rs = c.execute("""
            SELECT category, COALESCE(amount, 0) AS amt
            FROM sales_board_snapshot
            WHERE snapshot_date=? AND period=?
        """, (snapshot_date, period)).fetchall()
        live_streams = {r["stream"] for r in c.execute("""
            SELECT DISTINCT stream FROM student_snapshot
            WHERE snapshot_date=? AND revenue_period=? AND is_dropoff=0 AND COALESCE(spent,0) > 0
        """, (snapshot_date, period)).fetchall()}
    out = {r["category"]: r["amt"] for r in rs}
    if exclude_overlapping:
        skip = set(ALWAYS_OVERLAPPING_SB)
        for cat, stream in SB_CATEGORY_TO_STREAM.items():
            if stream in live_streams:
                skip.add(cat)
        out = {k: v for k, v in out.items() if k not in skip}
    return out


def macro_at(snapshot_date: str, period: str) -> dict:
    """Same shape as macro() but reads from student_snapshot on the given date."""
    with get_db() as c:
        r = c.execute(f"""
            SELECT
                {ACTIVE_HEADCOUNT_SQL}            AS students,
                {DROPOFF_HEADCOUNT_SQL}           AS dropoffs,
                COALESCE(SUM({EXPECTED_SQL}),0)   AS expected,
                COALESCE(SUM({COLLECTED_SQL}),0)  AS collected,
                COALESCE(SUM({LOST_SQL}),0)       AS lost
            FROM student_snapshot
            WHERE snapshot_date=? AND revenue_period=?
        """, (snapshot_date, period)).fetchone()
    sb_extra = sum(_sb_snapshot_by_category(snapshot_date, period).values())
    expected  = (r["expected"] or 0) + sb_extra
    collected = (r["collected"] or 0) + sb_extra
    return {
        "students":    r["students"] or 0,
        "dropoffs":    r["dropoffs"] or 0,
        "expected":    expected,
        "collected":   collected,
        "outstanding": expected - collected,
        "lost":        r["lost"] or 0,
        "rate_pct":    (collected / expected * 100) if expected else 0.0,
    }


def by_stream_at(snapshot_date: str, period: str) -> list[dict]:
    """Per-stream aggregation as of a given date."""
    out: dict[str, dict] = {}
    with get_db() as c:
        rs = c.execute(f"""
            SELECT stream, {ACTIVE_HEADCOUNT_SQL} AS students,
                   COALESCE(SUM({EXPECTED_SQL}),0)  AS expected,
                   COALESCE(SUM({COLLECTED_SQL}),0) AS collected
            FROM student_snapshot
            WHERE snapshot_date=? AND revenue_period=?
            GROUP BY stream
        """, (snapshot_date, period)).fetchall()
    for r in rs:
        out[r["stream"]] = {
            "stream": r["stream"], "students": r["students"],
            "expected": r["expected"] or 0, "collected": r["collected"] or 0,
        }
    for cat, amt in _sb_snapshot_by_category(snapshot_date, period).items():
        label = CATEGORY_STREAM.get(cat, cat.title())
        d = out.setdefault(label, {"stream": label, "students": 0, "expected": 0, "collected": 0})
        d["expected"] += amt
        d["collected"] += amt
    return sorted(out.values(), key=lambda x: -x["expected"])


def by_location_at(snapshot_date: str, period: str) -> list[dict]:
    """Per-location aggregation as of a given date."""
    with get_db() as c:
        rs = c.execute(f"""
            SELECT COALESCE(NULLIF(location,''),'—') AS location,
                   {ACTIVE_HEADCOUNT_SQL}           AS students,
                   COALESCE(SUM({EXPECTED_SQL}),0)  AS expected,
                   COALESCE(SUM({COLLECTED_SQL}),0) AS collected
            FROM student_snapshot
            WHERE snapshot_date=? AND revenue_period=?
            GROUP BY location
            ORDER BY expected DESC
        """, (snapshot_date, period)).fetchall()
    return [dict(r) for r in rs]


def students_at(snapshot_date: str, period: str | None = None) -> list[dict]:
    """All students as they existed on snapshot_date, optionally scoped
    to a period (matches either class_period or revenue_period)."""
    sql = "SELECT * FROM student_snapshot WHERE snapshot_date=?"
    args = [snapshot_date]
    if period:
        sql += " AND (class_period=? OR revenue_period=?)"
        args += [period, period]
    sql += " ORDER BY last_name, first_name, stream"
    with get_db() as c:
        rs = c.execute(sql, args).fetchall()
    out = []
    for r in rs:
        d = dict(r)
        d["name"] = f"{d.get('first_name') or ''} {d.get('last_name') or ''}".strip() \
                    or f"Contact {d['contact_id']}"
        d["outstanding"] = max((d["price"] or 0) - (d["spent"] or 0), 0)
        d["paid_pct"] = round((d["spent"] / d["price"] * 100) if d["price"] else 0, 1)
        d["ontraport_url"] = f"https://app.ontraport.com/#!/contact/edit&id={d['contact_id']}"
        out.append(d)
    return out


def wayback_diff(from_date: str, to_date: str, period: str) -> dict:
    """What changed between two snapshot dates for a given period.

    Returns arrays of contacts that were added / removed / had their spent
    change / had their revenue_period change. Powers the diff panel on the
    wayback UI.
    """
    with get_db() as c:
        # Drop-offs included so "became a drop-off" shows up as a change.
        old = {(r["contact_id"], r["stream"]): dict(r) for r in c.execute("""
            SELECT * FROM student_snapshot
            WHERE snapshot_date=? AND revenue_period=?
        """, (from_date, period)).fetchall()}
        new = {(r["contact_id"], r["stream"]): dict(r) for r in c.execute("""
            SELECT * FROM student_snapshot
            WHERE snapshot_date=? AND revenue_period=?
        """, (to_date, period)).fetchall()}
    added, removed, changed = [], [], []
    for key, r in new.items():
        if key not in old:
            added.append(r)
        else:
            o = old[key]
            deltas = {}
            for f in ("spent", "price", "revenue_period", "class_period",
                      "start_date", "is_deferral", "is_dropoff", "payment_status"):
                if (o.get(f) or "") != (r.get(f) or ""):
                    deltas[f] = {"from": o.get(f), "to": r.get(f)}
            if deltas:
                changed.append({**r, "deltas": deltas})
    for key, r in old.items():
        if key not in new:
            removed.append(r)
    return {
        "from_date": from_date, "to_date": to_date, "period": period,
        "added":   sorted(added,   key=lambda x: -(x.get("spent")   or 0)),
        "removed": sorted(removed, key=lambda x: -(x.get("spent")   or 0)),
        "changed": sorted(changed, key=lambda x: -abs((x.get("spent") or 0) - (x.get("deltas",{}).get("spent",{}).get("from") or 0))),
    }


def trend(period: str, days: int = 90) -> list[dict]:
    """Snapshot series for the last `days` days, ascending by date."""
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    with get_db() as c:
        rs = c.execute("""
            SELECT snapshot_date, sales_count, revenue
            FROM snapshots
            WHERE period=? AND snapshot_date >= ?
            ORDER BY snapshot_date ASC
        """, (period, cutoff)).fetchall()
    return [{"date": r["snapshot_date"], "sales": r["sales_count"] or 0,
             "revenue": r["revenue"] or 0.0} for r in rs]


def compare_periods(a: str, b: str) -> dict:
    """Side-by-side hero metrics for two periods."""
    return {"a": macro(a), "b": macro(b), "a_label": a, "b_label": b}


def manual_transactions(period: str | None = None) -> list[dict]:
    """Manually-entered transactions (cash drop-offs, corporate B2B, marketing
    spend, etc.) — anything not in ONtraport."""
    sql = """
        SELECT id, date, period, direction, category, subcategory, amount,
               contact_id, source, status, note, created_at
        FROM transactions
        WHERE source = 'manual'
    """
    args = []
    if period:
        sql += " AND period = ?"
        args.append(period)
    sql += " ORDER BY date DESC, id DESC"
    with get_db() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def manual_transactions_summary(period: str | None = None) -> dict:
    rows = manual_transactions(period)
    in_total  = sum(r["amount"] for r in rows if r["direction"] == "in")
    out_total = sum(r["amount"] for r in rows if r["direction"] == "out")
    by_cat = {}
    for r in rows:
        key = (r["direction"], r["category"])
        by_cat[key] = by_cat.get(key, 0) + r["amount"]
    return {"count": len(rows), "in": in_total, "out": out_total, "by_cat": by_cat}

# Sales Board categories whose revenue is *also* tracked in raw_students. If a
# stream has live student rows for the period in question, including the SB
# amount as well would double-count the same money. We exclude the SB side
# dynamically — see _overlapping_categories_for(period).
#
# Static "always overlap" set: Pilates Online sales hit students.spent for
# Online cohorts, and TESG / IFTG grants are bundled flows that always run
# through PT or Pilates already.
ALWAYS_OVERLAPPING_SB = {"online_pilates", "tesg_grants", "iftg_global"}

# Mapping from Sales Board category → the stream key it corresponds to in the
# students table. Used by _overlapping_categories_for to decide which SB
# categories should be excluded for a given period based on whether that stream
# has live student data.
SB_CATEGORY_TO_STREAM = {
    "reformer":       "Reformer",
    "sc_dublin":      "S&C",
    "sc_galway":      "S&C",
    "pre_post_natal": "PPN",
    "fba":            "FBA",
    "nutricert":      "AN",  # NutriCert was merged into AN per Adam's call
}

# Kept as a name purely for backwards compatibility with anything that imports
# it — but it's no longer the source of truth for overlap logic, which is now
# computed per-period.
OVERLAPPING_SB_CATEGORIES = ALWAYS_OVERLAPPING_SB


def _overlapping_categories_for(period: str) -> set[str]:
    """The set of Sales Board categories to exclude from totals for `period`.

    Static "always-overlapping" categories are always included. Stream-mapped
    categories are included only if the matching stream has *paid* student
    rows in this period (i.e. ONtraport rollups have actually populated the
    `spent` field). This way we automatically stop double-counting once the
    live data is reliable, and gracefully keep the SB total until then.
    """
    with get_db() as c:
        live = {r["stream"] for r in c.execute("""
            SELECT DISTINCT stream FROM students
            WHERE revenue_period=? AND is_dropoff=0 AND COALESCE(spent,0) > 0
        """, (period,)).fetchall()}
    out = set(ALWAYS_OVERLAPPING_SB)
    for cat, stream in SB_CATEGORY_TO_STREAM.items():
        if stream in live:
            out.add(cat)
    return out


def _sales_board_by_category(period: str, *, exclude_overlapping: bool = True) -> dict[str, float]:
    with get_db() as c:
        rs = c.execute("""
            SELECT category, COALESCE(SUM(amount),0) AS amt
            FROM transactions
            WHERE period=? AND direction='in' AND source='sales_board'
            GROUP BY category
        """, (period,)).fetchall()
    out = {r["category"]: r["amt"] or 0 for r in rs}
    if exclude_overlapping:
        skip = _overlapping_categories_for(period)
        out = {k: v for k, v in out.items() if k not in skip}
    return out

def macro(period: str) -> dict:
    """Term headline under the money-in rule (see EXPECTED_SQL)."""
    with get_db() as c:
        r = c.execute(f"""
            SELECT
                {ACTIVE_HEADCOUNT_SQL}            AS students,
                {DROPOFF_HEADCOUNT_SQL}           AS dropoffs,
                COALESCE(SUM({EXPECTED_SQL}),0)   AS expected,
                COALESCE(SUM({COLLECTED_SQL}),0)  AS collected,
                COALESCE(SUM({LOST_SQL}),0)       AS lost
            FROM students
            WHERE revenue_period = ?
        """, (period,)).fetchone()
    sb_extra = sum(_sales_board_by_category(period).values())
    expected  = (r["expected"] or 0) + sb_extra      # SB streams: collected == expected
    collected = (r["collected"] or 0) + sb_extra
    return {
        "students": r["students"] or 0,
        "dropoffs": r["dropoffs"] or 0,
        "expected": expected,
        "collected": collected,
        "outstanding": expected - collected,
        "lost": r["lost"] or 0,
        "rate_pct": (collected / expected * 100) if expected else 0.0,
    }

def by_stream(period: str) -> list[dict]:
    """PT/Pilates from raw_students; everything else (Reformer, S&C, NutriCert,
    PPN, FBA, etc.) from sales_board transactions, mapped via CATEGORY_STREAM."""
    out: dict[str, dict] = {}
    with get_db() as c:
        rs = c.execute(f"""
            SELECT stream,
                   {ACTIVE_HEADCOUNT_SQL}           AS students,
                   COALESCE(SUM({EXPECTED_SQL}),0)  AS expected,
                   COALESCE(SUM({COLLECTED_SQL}),0) AS collected
            FROM students
            WHERE revenue_period=?
            GROUP BY stream
        """, (period,)).fetchall()
    for r in rs:
        out[r["stream"]] = {
            "stream": r["stream"], "students": r["students"],
            "expected": r["expected"] or 0, "collected": r["collected"] or 0,
        }
    for cat, amt in _sales_board_by_category(period).items():
        label = CATEGORY_STREAM.get(cat, cat.title())
        d = out.setdefault(label, {"stream": label, "students": 0, "expected": 0, "collected": 0})
        d["expected"]  += amt   # treat collected as expected for sales-board streams
        d["collected"] += amt
    return [_row_with_pct(d) for d in sorted(out.values(), key=lambda x: -x["expected"])]

def by_location(period: str) -> list[dict]:
    with get_db() as c:
        rs = c.execute(f"""
            SELECT COALESCE(NULLIF(location,''),'—') AS location,
                   {ACTIVE_HEADCOUNT_SQL}           AS students,
                   COUNT(DISTINCT group_id)         AS groups,
                   COALESCE(SUM({EXPECTED_SQL}),0)  AS expected,
                   COALESCE(SUM({COLLECTED_SQL}),0) AS collected
            FROM students
            WHERE revenue_period = ?
            GROUP BY location ORDER BY expected DESC
        """, (period,)).fetchall()
    return [_row_with_pct(r) for r in rs]

def by_pathway(period: str) -> list[dict]:
    with get_db() as c:
        rs = c.execute(f"""
            SELECT pathway,
                   {ACTIVE_HEADCOUNT_SQL}           AS sales,
                   COALESCE(SUM({EXPECTED_SQL}),0)  AS expected,
                   COALESCE(SUM({COLLECTED_SQL}),0) AS collected
            FROM students
            WHERE revenue_period = ?
            GROUP BY pathway ORDER BY collected DESC
        """, (period,)).fetchall()
    return [_row_with_pct(r) for r in rs]

def pathway_detail(pathway: str, period: str) -> dict:
    with get_db() as c:
        rs = c.execute("""
            SELECT contact_id, first_name, last_name, email, phone,
                   stream, qualification, location, start_date, group_id,
                   price, spent, payment_plan, payment_status,
                   COALESCE(cert_issued,0) AS cert_issued, cert_issued_at,
                   ROUND(CASE WHEN price>0 THEN spent*100.0/price ELSE 0 END, 1) AS pct
            FROM students
            WHERE pathway=? AND revenue_period=? AND is_dropoff=0
            ORDER BY last_name, first_name
        """, (pathway, period)).fetchall()
    students = []
    for r in rs:
        d = dict(r)
        d["name"] = f"{d.get('first_name','') or ''} {d.get('last_name','') or ''}".strip() or f"Contact {d['contact_id']}"
        d["outstanding"] = (d["price"] or 0) - (d["spent"] or 0)
        d["ontraport_url"] = f"https://app.ontraport.com/#!/contact/edit&id={d['contact_id']}"
        d["group_label"] = friendly_group_label(d["stream"], d["location"], d["start_date"], None)
        if d["price"] and d["spent"] >= d["price"]: d["status"] = "paid"
        elif d["price"] and d["spent"] >= d["price"] * 0.5: d["status"] = "cert-ready"
        elif d["spent"] > 0: d["status"] = "in-progress"
        else: d["status"] = "unpaid"
        students.append(d)
    expected = sum(s["price"] or 0 for s in students)
    collected = sum(s["spent"] or 0 for s in students)
    return {
        "pathway": pathway, "period": period,
        "students": students, "n": len(students),
        "expected": expected, "collected": collected,
        "outstanding": expected - collected,
        "pct": (collected / expected * 100) if expected else 0,
        "counts": {
            "paid":       sum(1 for s in students if s["status"] == "paid"),
            "cert_ready": sum(1 for s in students if s["status"] == "cert-ready"),
            "in_progress":sum(1 for s in students if s["status"] == "in-progress"),
            "unpaid":     sum(1 for s in students if s["status"] == "unpaid"),
            "cert_issued":sum(1 for s in students if s["cert_issued"]),
        },
    }

def sales_summary(period: str) -> dict:
    """Sales-equivalent progress against the milestones.

    The targets (200, 250, 300, 350, 400) are *revenue-based sales*:
        1 sale = €{SALE_VALUE} of revenue collected.
    So the headline number on the bar is `sales_equivalent_collected` =
    (raw_students.spent + sales_board.amounts) / SALE_VALUE — the same value
    that gets pushed to the Sales Board's L18 cell.

    `actual_paying` (head-count of paying contacts) is also returned for
    reference but doesn't drive the bar.
    """
    with get_db() as c:
        # Active-only contact counts for `actual_paying` / `potential` head-count
        # (drop-offs aren't paying contacts any more).
        active = c.execute("""
            SELECT COUNT(DISTINCT contact_id) AS actual_paying,
                   COUNT(DISTINCT contact_id) FILTER (WHERE qualification != '') AS potential
            FROM students
            WHERE revenue_period = ? AND is_dropoff = 0
        """, (period,)).fetchone()
        # Money-in rule: collected includes what drop-offs paid; expected
        # caps a drop-off at what they paid (their unpaid remainder is
        # "lost", not potential). Same rule as macro() so the bar, the hero
        # and the L18 push all agree.
        all_sums = c.execute(f"""
            SELECT COALESCE(SUM({COLLECTED_SQL}),0) AS spent_all,
                   COALESCE(SUM({EXPECTED_SQL}),0)  AS price_all
            FROM students WHERE revenue_period = ?
        """, (period,)).fetchone()
    sb_extra = sum(_sales_board_by_category(period).values())
    collected = (all_sums["spent_all"] or 0) + sb_extra   # = fees_summary.total.paid
    expected  = (all_sums["price_all"] or 0) + sb_extra   # = fees_summary.total.due
    # Backwards-compat alias for downstream that still uses `r`-style keys
    r = {"actual_paying": active["actual_paying"], "potential": active["potential"],
         "rs_collected":  collected - sb_extra, "rs_expected": all_sums["price_all"]}
    sales = round(collected / SALE_VALUE, 1)
    expected_sales = round(expected / SALE_VALUE, 1)

    # Pick the next target above the live sales-equivalent count.
    next_target = next((t for t in SALES_TARGETS if t > sales), SALES_TARGETS[-1])
    next_idx    = SALES_TARGETS.index(next_target)
    floor       = SALES_TARGETS[next_idx - 1] if next_idx > 0 else 0
    progress_pct = ((sales - floor) / (next_target - floor) * 100) if next_target > floor else 100

    # Daily-collection-rate projection — based on the LAST 60 DAYS of paid
    # invoices, so older history doesn't drag the velocity to near-zero.
    daily_rate = _recent_daily_rate(60)
    daily_sales = daily_rate / SALE_VALUE if daily_rate > 0 else 0
    milestones = []
    for t in SALES_TARGETS:
        target_revenue = t * SALE_VALUE
        # Active (non-drop-off) potential — what we could realistically collect.
        unreachable = expected_sales < t
        if sales >= t:
            milestones.append({"target": t, "hit": True, "label": "Hit",
                               "revenue": target_revenue, "unreachable": False})
        elif unreachable:
            shortfall = target_revenue - expected
            milestones.append({"target": t, "hit": False, "unreachable": True,
                               "revenue": target_revenue,
                               "label": f"Need €{shortfall/1000:.0f}k more potential"})
        elif daily_sales <= 0:
            milestones.append({"target": t, "hit": False, "unreachable": False,
                               "revenue": target_revenue, "label": "—"})
        else:
            days_left = (t - sales) / daily_sales
            d = date.today() + timedelta(days=int(days_left))
            milestones.append({"target": t, "hit": False, "unreachable": False,
                               "revenue": target_revenue,
                               "label": d.strftime("%-d %b %Y"), "days": int(days_left)})

    return {
        "sales": sales,                          # ← bar uses this
        "expected_sales": expected_sales,
        "actual_paying": r["actual_paying"] or 0,
        "potential": r["potential"] or 0,
        "remaining_potential": max((r["potential"] or 0) - (r["actual_paying"] or 0), 0),
        "collected": collected,
        "expected": expected,
        "sale_value": SALE_VALUE,
        "targets": SALES_TARGETS,
        "next_target": next_target,
        "to_next_target": max(round(next_target - sales, 1), 0),
        "progress_pct": max(0, min(progress_pct, 100)),
        "daily_rate": daily_rate,
        "daily_sales": daily_sales,
        "milestones": milestones,
    }


def _recent_daily_rate(days: int = 60) -> float:
    """Average daily collected revenue over the last N days of paid invoices."""
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    with get_db() as c:
        r = c.execute(
            "SELECT COALESCE(SUM(total_paid),0) AS s FROM invoices "
            "WHERE status_code=1 AND COALESCE(closed_date, invoice_date, '') >= ?",
            (cutoff,)).fetchone()
    return (r["s"] or 0) / days


def students_filtered(period: str, *, payment_method: str | None = None,
                      location: str | None = None, pathway: str | None = None,
                      stream: str | None = None) -> dict:
    """Generic filter — used by drill-down pages for payment methods, locations,
    pathways, and streams alike."""
    sql = """
        SELECT contact_id, first_name, last_name, email, phone,
               stream, qualification, location, start_date, group_id,
               price, spent, payment_plan, payment_method, payment_status,
               COALESCE(cert_issued,0) AS cert_issued,
               ROUND(CASE WHEN price>0 THEN spent*100.0/price ELSE 0 END, 1) AS pct
        FROM students
        WHERE revenue_period=? AND is_dropoff=0
    """
    args: list = [period]
    if payment_method:
        sql += " AND COALESCE(NULLIF(payment_method,''),'Unspecified') = ?"
        args.append(payment_method)
    if location:
        sql += " AND COALESCE(NULLIF(location,''),'—') = ?"
        args.append(location)
    if pathway:
        sql += " AND pathway = ?"
        args.append(pathway)
    if stream:
        sql += " AND stream = ?"
        args.append(stream)
    sql += " ORDER BY last_name, first_name"
    with get_db() as c:
        rs = c.execute(sql, args).fetchall()
    students = []
    for r in rs:
        d = dict(r)
        d["name"] = f"{d.get('first_name','') or ''} {d.get('last_name','') or ''}".strip() or f"Contact {d['contact_id']}"
        d["outstanding"] = (d["price"] or 0) - (d["spent"] or 0)
        d["ontraport_url"] = f"https://app.ontraport.com/#!/contact/edit&id={d['contact_id']}"
        d["group_label"] = friendly_group_label(d["stream"], d["location"], d["start_date"], None)
        d["plan_short"] = shorten_plan(d.get("payment_plan"))
        if d["price"] and d["spent"] >= d["price"]: d["status"] = "paid"
        elif d["price"] and d["spent"] >= d["price"] * 0.5: d["status"] = "cert-ready"
        elif d["spent"] > 0: d["status"] = "in-progress"
        else: d["status"] = "unpaid"
        students.append(d)
    expected  = sum(s["price"]  or 0 for s in students)
    collected = sum(s["spent"]  or 0 for s in students)
    title_bits = [period]
    if payment_method: title_bits.append(f"Payment method: {payment_method}")
    if location:       title_bits.append(f"Location: {location}")
    if pathway:        title_bits.append(f"Pathway: {pathway}")
    if stream:         title_bits.append(f"Stream: {stream}")
    return {
        "students": students, "n": len(students),
        "expected": expected, "collected": collected,
        "outstanding": expected - collected,
        "pct": (collected / expected * 100) if expected else 0,
        "title": " · ".join(title_bits),
        "period": period,
        "filter_kind": ("method" if payment_method else "location" if location
                        else "pathway" if pathway else "stream" if stream else "all"),
        "filter_value": payment_method or location or pathway or stream or "",
        "counts": {
            "paid":       sum(1 for s in students if s["status"] == "paid"),
            "cert_ready": sum(1 for s in students if s["status"] == "cert-ready"),
            "in_progress":sum(1 for s in students if s["status"] == "in-progress"),
            "unpaid":     sum(1 for s in students if s["status"] == "unpaid"),
            "cert_issued":sum(1 for s in students if s["cert_issued"]),
        },
    }

def friendly_group_label(stream: str, location: str, start_date: str, timetable: str | None = None) -> str:
    """Turn 'PT · Dublin - Swords · 2026-04-27' into something humans read."""
    from datetime import date
    loc = (location or "").strip()
    if " - " in loc:
        loc = loc.split(" - ", 1)[1]
    elif loc.lower().startswith("dublin"):
        loc = "Dublin"
    if not loc: loc = "—"
    when = "TBD"
    try:
        d = date.fromisoformat((start_date or "")[:10])
        when = d.strftime("%-d %b %Y")
    except (ValueError, TypeError): pass
    bits = [f"{loc} {stream}", when]
    tt = (timetable or "").strip()
    if tt:
        # collapse the busiest descriptors to short forms
        short = tt.replace("Evening & Weekend - ", "").replace(" (8 Weeks)", "")
        if len(short) > 38: short = short[:35] + "…"
        bits.insert(1, short)
    return " · ".join(bits)

def group_detail(group_id: str) -> dict | None:
    with get_db() as c:
        students = c.execute("""
            SELECT contact_id, first_name, last_name, email, phone,
                   stream, qualification, location, start_date, timetable,
                   price, spent, payment_plan, payment_method,
                   pathway, class_period, revenue_period,
                   is_deferral, payment_status,
                   COALESCE(cert_issued, 0) AS cert_issued, cert_issued_at,
                   ROUND(CASE WHEN price>0 THEN spent*100.0/price ELSE 0 END, 1) AS pct
            FROM students
            WHERE group_id = ?
            ORDER BY last_name, first_name
        """, (group_id,)).fetchall()
        if not students: return None
        # Aggregate excludes deferrals from expected/collected — their money
        # lives in another term (revenue_period) so summing it here would
        # double-count. Deferrals still count in head-counts for status bars.
        agg = c.execute("""
            SELECT COUNT(*) AS n,
                   SUM(CASE WHEN is_deferral=1 THEN 1 ELSE 0 END) AS deferred_count,
                   COALESCE(SUM(CASE WHEN is_deferral=0 THEN price ELSE 0 END),0) AS expected,
                   COALESCE(SUM(CASE WHEN is_deferral=0 THEN spent ELSE 0 END),0) AS collected,
                   SUM(CASE WHEN is_deferral=0 AND price>0 AND spent>=price THEN 1 ELSE 0 END) AS paid_count,
                   SUM(CASE WHEN is_deferral=0 AND price>0 AND spent>=price*0.5 AND spent<price THEN 1 ELSE 0 END) AS cert_ready_count,
                   SUM(CASE WHEN is_deferral=0 AND spent>0 AND spent<price*0.5 THEN 1 ELSE 0 END) AS in_progress_count,
                   SUM(CASE WHEN is_deferral=0 AND spent=0 THEN 1 ELSE 0 END) AS unpaid_count
            FROM students WHERE group_id = ?
        """, (group_id,)).fetchone()
    expected = agg["expected"] or 0
    collected = agg["collected"] or 0
    students_out = []
    for r in students:
        d = dict(r)
        d["name"] = f"{d.get('first_name','') or ''} {d.get('last_name','') or ''}".strip() or f"Contact {d['contact_id']}"
        d["outstanding"] = (d["price"] or 0) - (d["spent"] or 0)
        d["ontraport_url"] = f"https://app.ontraport.com/#!/contact/edit&id={d['contact_id']}"
        if d.get("is_deferral"):
            # Deferrals carry a separate status so the UI can badge them.
            # deferred_from = revenue_period (origin), deferred_to = class_period (target)
            d["status"] = "deferred"
            d["deferred_from"] = d.get("revenue_period") or "?"
            d["deferred_to"]   = d.get("class_period")   or "?"
        elif d["price"] and d["spent"] >= d["price"]:
            d["status"] = "paid"
        elif d["price"] and d["spent"] >= d["price"] * 0.5:
            d["status"] = "cert-ready"
        elif d["spent"] > 0:
            d["status"] = "in-progress"
        else:
            d["status"] = "unpaid"
        students_out.append(d)
    for s in students_out:
        s["plan_short"] = shorten_plan(s.get("payment_plan"))
    cert_issued_count = sum(1 for s in students_out if s.get("cert_issued"))
    return {
        "group_id": group_id,
        "label": friendly_group_label(students[0]["stream"], students[0]["location"],
                                      students[0]["start_date"], students[0]["timetable"]),
        "stream": students[0]["stream"],
        "location": students[0]["location"],
        "start_date": students[0]["start_date"],
        "timetable": students[0]["timetable"],
        "period": students[0]["class_period"],
        "students": students_out,
        "n": agg["n"], "expected": expected, "collected": collected,
        "outstanding": expected - collected,
        "pct": (collected / expected * 100) if expected else 0,
        "counts": {
            "paid": agg["paid_count"] or 0,
            "cert_ready": agg["cert_ready_count"] or 0,
            "in_progress": agg["in_progress_count"] or 0,
            "unpaid": agg["unpaid_count"] or 0,
            "cert_issued": cert_issued_count,
            "deferred":   agg["deferred_count"] or 0,
        },
    }

# Manual transaction category → display method label
METHOD_FROM_CATEGORY = {
    "cash_dropoff":  "Cash",
    "bank_transfer": "Bank Transfer",
    "stripe":        "Stripe",
    "revolut":       "Revolut",
    "skillnet":      "SkillNet",
    "dsp":           "DSP",
    "grant":         "Grant",
}

def _manual_payments_per_contact(period: str) -> dict[str, dict[str, float]]:
    """{contact_id → {method_label → amount}} from the manual transactions log."""
    out: dict[str, dict[str, float]] = {}
    with get_db() as c:
        rs = c.execute("""
            SELECT contact_id, category, SUM(amount) AS amt
            FROM transactions
            WHERE source='manual' AND direction='in' AND period=?
                  AND contact_id IS NOT NULL AND contact_id != ''
            GROUP BY contact_id, category
        """, (period,)).fetchall()
    for r in rs:
        meth = METHOD_FROM_CATEGORY.get(r["category"], r["category"].title())
        out.setdefault(r["contact_id"], {})[meth] = (r["amt"] or 0)
    return out

def by_payment_method(period: str) -> list[dict]:
    """How money has come in. Combines:
      • students.payment_method × spent (default Stripe for empty)
      • Manual per-student transactions (Cash, Bank Transfer, etc.) which
        re-allocate that student's spent away from the auto-assigned method.
    """
    manual = _manual_payments_per_contact(period)
    with get_db() as c:
        # Drop-offs included: the money they paid is real and lands under
        # their method, so this reconciles with macro().collected.
        students = c.execute(f"""
            SELECT contact_id, COALESCE(NULLIF(payment_method,''),'Stripe') AS method,
                   COALESCE(SUM({COLLECTED_SQL}),0) AS spent
            FROM students
            WHERE revenue_period=?
            GROUP BY contact_id, method
        """, (period,)).fetchall()
    by_method: dict[str, float] = {}
    for r in students:
        cid = r["contact_id"]
        spent = r["spent"] or 0
        method = r["method"]
        # Pull off any manually-recorded amounts for this contact
        for m, amt in manual.get(cid, {}).items():
            by_method[m] = by_method.get(m, 0) + amt
            spent -= amt  # remainder stays under their default method
        spent = max(spent, 0)
        by_method[method] = by_method.get(method, 0) + spent
    # Sales Board categories (Reformer, NutriCert, PPN, FBA, S&C, etc.) are
    # collected revenue too — without this they're counted under Active Fees
    # Paid but never appear under "How money has come in", and the totals stop
    # reconciling. Surface them as a synthetic "Sales Board (other streams)"
    # bucket, drillable into the by-stream breakdown.
    sb_extra = sum(_sales_board_by_category(period).values())
    if sb_extra > 0:
        by_method["Sales Board (other streams)"] = (
            by_method.get("Sales Board (other streams)", 0) + sb_extra
        )
    total = sum(by_method.values()) or 1
    out = [{"method": m, "collected": v, "pct": v / total * 100}
           for m, v in by_method.items() if v > 0]
    out.sort(key=lambda x: -x["collected"])
    return out

def per_student_payment_split(contact_id: str, period: str) -> dict:
    """For a single contact: their default-method spent + any manual logged
    payments. Used by the per-student log-payment popover."""
    with get_db() as c:
        srs = c.execute("""
            SELECT COALESCE(NULLIF(payment_method,''),'Stripe') AS method,
                   COALESCE(SUM(spent),0) AS spent
            FROM students
            WHERE contact_id=? AND revenue_period=?
            GROUP BY method
        """, (contact_id, period)).fetchall()
        manuals = c.execute("""
            SELECT id, date, category, amount, note
            FROM transactions
            WHERE source='manual' AND direction='in' AND period=? AND contact_id=?
            ORDER BY date DESC, id DESC
        """, (period, contact_id)).fetchall()
    manual_total = sum(r["amount"] or 0 for r in manuals)
    auto_method = (srs[0]["method"] if srs else "Stripe")
    auto_remaining = max(sum(r["spent"] or 0 for r in srs) - manual_total, 0)
    return {
        "auto_method": auto_method,
        "auto_amount": auto_remaining,
        "manual": [dict(r) for r in manuals],
        "manual_total": manual_total,
    }

def drop_offs(period: str) -> dict:
    """Students tagged as dropped-off — fees lost (price minus what they actually paid)."""
    with get_db() as c:
        rs = c.execute("""
            SELECT contact_id, first_name, last_name, stream, qualification, location,
                   start_date, price, spent, group_id
            FROM students
            WHERE is_dropoff = 1 AND revenue_period = ?
            ORDER BY (COALESCE(price,0) - COALESCE(spent,0)) DESC
        """, (period,)).fetchall()
    rows = []
    for r in rs:
        d = dict(r)
        d["name"] = f"{d.get('first_name','') or ''} {d.get('last_name','') or ''}".strip() or f"Contact {d['contact_id']}"
        d["lost"] = max((d["price"] or 0) - (d["spent"] or 0), 0)
        d["ontraport_url"] = f"https://app.ontraport.com/#!/contact/edit&id={d['contact_id']}"
        rows.append(d)
    return {
        "rows": rows,
        "count": len(rows),
        "potential_total": sum((r["price"] or 0) for r in rs),
        "fees_spent_total": sum((r["spent"] or 0) for r in rs),
        "money_lost": sum(d["lost"] for d in rows),
    }

def fees_summary(period: str) -> dict:
    """Top-line FEES DUE / PAID / OWED in the same shape as Adam's old dashboard.
    Includes drop-off-adjusted figures."""
    with get_db() as c:
        # everything (incl. drop-offs)
        all_r = c.execute("""
            SELECT COALESCE(SUM(price),0) AS due, COALESCE(SUM(spent),0) AS paid
            FROM students WHERE revenue_period=?
        """, (period,)).fetchone()
        # headline under the money-in rule (drop-offs' paid money counts,
        # their unpaid remainder is "lost", not due)
        active = c.execute(f"""
            SELECT COALESCE(SUM({EXPECTED_SQL}),0) AS due, COALESCE(SUM({COLLECTED_SQL}),0) AS paid
            FROM students WHERE revenue_period=?
        """, (period,)).fetchone()
    sb_extra = sum(_sales_board_by_category(period).values())
    all_due  = (all_r["due"] or 0) + sb_extra
    all_paid = (all_r["paid"] or 0) + sb_extra
    act_due  = (active["due"] or 0) + sb_extra
    act_paid = (active["paid"] or 0) + sb_extra
    drop = drop_offs(period)
    return {
        "total":  {"due": all_due, "paid": all_paid, "owed": all_due - all_paid},
        "active": {"due": act_due, "paid": act_paid, "owed": act_due - act_paid},
        "drop":   drop,
    }

def fees_by_stream_named(period: str) -> list[dict]:
    """Stream rollups labelled with the user's preferred terminology
    (Combo / Pilates / Online-Belfast / etc.)."""
    label = {
        "PT": "Combo",
        "Pilates": "Pilates",
        "Reformer": "Reformer",
        "S&C": "S&C",
        "PPN": "PPN",
        "AN": "AN",
    }
    raw = by_stream(period)
    out = []
    for r in raw:
        nice = label.get(r["stream"], r["stream"])
        out.append({**r, "label": nice})
    return out

# Which streams have per-student data and are therefore eligible for cert
# ordering. Reformer / S&C / PPN / AN / FBA are tracked only as Sales Board
# aggregates right now — restore them here once per-student ingest comes back.
CERT_EXPORT_STREAMS = {"PT", "Pilates"}


def _split_quals(qualification: str | None) -> list[str]:
    """Split an ONtraport qualification name into individual cert quals.

    The qual name often packs multiple sub-quals in parentheses:
        "The Cert (Fitness Instructor, Group Instructor, Personal Trainer)"
            → ["Fitness Instructor", "Group Instructor", "Personal Trainer"]
        "(Launchpad Bundle) Fitness Instructor & Personal Trainer"
            → ["Fitness Instructor", "Personal Trainer"]
        "Strength & Conditioning Course"
            → ["Strength & Conditioning Course"]
        "Reformer Pilates Course (CPD)"
            → ["Reformer Pilates Course"]
    """
    q = (qualification or "").strip()
    if not q:
        return []
    # A parenthetical is a cert breakdown ONLY when the outer text names a known
    # bundle. Otherwise it could be a schedule ("Phase 1 (Fri, Sat, Sun)"),
    # accreditation metadata ("(Active IQ, RQF L4)"), or a level tag ("(CPD)").
    ACCRED_HINTS = ("active iq", "rqf", "qqi", "eqf", "cpd", "ofqual", "level ")
    BUNDLE_OUTER_RE = re.compile(
        r"^\s*(the\s+(cert|career|business|studio)|launchpad(\s+bundle)?|"
        r"high\s+performance\s+bundle|bundle:|combination\s+course|combo\s+course)",
        re.I,
    )
    m = re.search(r"\(([^)]+)\)", q)
    paren = m.group(1) if m else ""
    outer_for_check = re.sub(r"\([^)]*\)", "", q).strip()
    paren_is_breakdown = (
        bool(paren) and "," in paren
        and BUNDLE_OUTER_RE.search(outer_for_check) is not None
        and not any(h in paren.lower() for h in ACCRED_HINTS)
    )
    if paren_is_breakdown:
        parts = re.split(r"\s*,\s*", paren)
    else:
        # Strip any parentheticals (CPD / L4 / bundle name) from the outer label.
        outer = re.sub(r"\([^)]*\)", "", q).strip()
        # Split on "&" or "+" ONLY when a *bundle* parenthetical was present —
        # e.g. "(Launchpad Bundle) Fitness Instructor & Personal Trainer" → 2 quals.
        # Accreditation parentheticals like "(Active IQ, RQF L4)" don't count, so
        # "Level 4 Strength & Conditioning (Active IQ, RQF L4)" stays whole.
        paren_is_bundle = bool(paren) and not any(
            h in paren.lower() for h in ACCRED_HINTS
        )
        if paren_is_bundle:
            parts = re.split(r"\s*(?:&|\+)\s*", outer)
        else:
            parts = [outer]
    out = []
    for p in parts:
        s = p.strip(" -·")
        if s and s.lower() not in {"course", "cpd", "l4", "level 4"}:
            out.append(s)
    # de-duplicate while preserving order
    seen = set()
    dedup = []
    for s in out:
        if s.lower() not in seen:
            seen.add(s.lower())
            dedup.append(s)
    return dedup


# --- Deferral diagnostic view ----------------------------------------------
# Full per-student visibility into every deferral and every recent refund:
# who moved where, when the sale actually happened (first paid invoice),
# and whether they have any refund activity that reduced their spent.
# Answers "who dropped out of the S26 headline figure and why?".

def deferrals_diagnostic() -> dict:
    """Return every currently-deferred student with the full trail: original
    term (revenue_period), current class term (class_period), first paid
    invoice date + amount (the anchor), and any refund activity on file.

    Also surfaces recent refunded invoices across ALL students (not just
    deferrals) so a €X drop caused by a refund is one click away.
    """
    from datetime import date as _date
    from .db import get_db as _get_db, period_for as _period_for
    out = {"deferrals": [], "recent_refunds": [], "unmoved_deferrals": 0}
    with _get_db() as c:
        # Every is_deferral row + invoice-derived origin + refund summary
        drs = c.execute("""
            SELECT s.contact_id, s.first_name, s.last_name, s.email, s.stream,
                   s.location, s.start_date,
                   s.class_period, s.revenue_period,
                   COALESCE(s.price, 0)  AS price,
                   COALESCE(s.spent, 0)  AS spent,
                   s.payment_status,
                   (SELECT MIN(COALESCE(closed_date, invoice_date, ''))
                      FROM invoices
                     WHERE contact_id = s.contact_id
                       AND status_code = 1
                       AND COALESCE(total_paid, 0) >= 50) AS first_paid_date,
                   (SELECT COUNT(*) FROM invoices
                     WHERE contact_id = s.contact_id
                       AND status_code IN (2, 3)) AS refund_count,
                   (SELECT COALESCE(SUM(total_paid), 0) FROM invoices
                     WHERE contact_id = s.contact_id
                       AND status_code IN (2, 3)) AS refund_amount
              FROM students s
             WHERE s.is_deferral = 1
             ORDER BY s.spent DESC
        """).fetchall()
    for r in drs:
        d = dict(r)
        d["name"] = (f"{r['first_name'] or ''} {r['last_name'] or ''}".strip()
                     or f"Contact {r['contact_id']}")
        # Derive the invoice-based origin so we can compare it to what's stored
        derived_origin = ""
        if d["first_paid_date"]:
            try:
                derived_origin = _period_for(_date.fromisoformat(d["first_paid_date"][:10]))
            except (ValueError, TypeError):
                derived_origin = ""
        d["derived_origin_period"] = derived_origin
        d["moved"] = bool(d["revenue_period"] and d["class_period"]
                          and d["revenue_period"] != d["class_period"])
        d["ontraport_url"] = f"https://app.ontraport.com/#!/contact/edit&id={r['contact_id']}"
        out["deferrals"].append(d)
        if not d["moved"]:
            out["unmoved_deferrals"] += 1

    # Rollup: total money currently anchored OUT of the current term because
    # of deferrals — this is exactly the "€X vanished from S26" figure.
    from datetime import date as _d
    now_period = _period_for(_d.today())
    out["moved_out_of_current"] = {
        "period": now_period,
        "count":  sum(1 for d in out["deferrals"] if d["revenue_period"] != now_period),
        "spent":  sum(d["spent"] for d in out["deferrals"] if d["revenue_period"] != now_period),
    }

    # Recent refund activity — invoices ≤90 days old with a Refund status.
    # These are the second common cause of "money disappeared from the tab".
    with _get_db() as c:
        cutoff = (_d.today() - timedelta(days=90)).isoformat()
        rfs = c.execute("""
            SELECT i.id AS invoice_id, i.contact_id, i.status, i.total,
                   i.total_paid, i.balance,
                   COALESCE(i.closed_date, i.invoice_date) AS d,
                   s.first_name, s.last_name, s.stream, s.revenue_period
              FROM invoices i
         LEFT JOIN students s ON s.contact_id = i.contact_id
             WHERE i.status_code IN (2, 3)
               AND COALESCE(i.closed_date, i.invoice_date, '') >= ?
             ORDER BY d DESC LIMIT 100
        """, (cutoff,)).fetchall()
    for r in rfs:
        d = dict(r)
        d["name"] = (f"{r['first_name'] or ''} {r['last_name'] or ''}".strip()
                     or f"Contact {r['contact_id']}")
        d["ontraport_invoice_url"] = f"https://app.ontraport.com/#!/invoice/edit&id={r['invoice_id']}"
        d["ontraport_contact_url"] = f"https://app.ontraport.com/#!/contact/edit&id={r['contact_id']}"
        out["recent_refunds"].append(d)
    return out


# --- Term-migration audit ---------------------------------------------------
# "Who moved between terms and why?" — beyond just deferrals. Any student
# whose invoice history points to a term that DIFFERS from where they're
# currently anchored is a candidate for scrutiny. This surfaces cases where
# a start_date was edited (moving class_period AND revenue_period) but the
# student is really an S26 sale who's just attending an A26 cohort.

def moved_out_of_period(origin_period: str) -> dict:
    """Every student whose FIRST paid invoice landed in `origin_period` but
    whose current revenue_period is somewhere else. These are the contacts
    that used to be counted in `origin_period`'s headline figures but have
    since been shifted away (usually via a start_date edit in ONtraport).

    Answers 'who left S26 and where did they go?'.
    """
    from datetime import date as _date
    from .db import get_db as _get_db, period_for as _period_for
    with _get_db() as c:
        rows = c.execute("""
            SELECT s.contact_id, s.first_name, s.last_name, s.email, s.stream,
                   s.location, s.start_date, s.class_period, s.revenue_period,
                   s.is_deferral,
                   COALESCE(s.price, 0) AS price,
                   COALESCE(s.spent, 0) AS spent,
                   (SELECT MIN(COALESCE(closed_date, invoice_date, ''))
                      FROM invoices
                     WHERE contact_id = s.contact_id
                       AND status_code = 1
                       AND COALESCE(total_paid, 0) >= 50) AS first_paid_date
              FROM students s
        """).fetchall()
    suspects = []
    for r in rows:
        d = dict(r)
        if not d["first_paid_date"]:
            continue
        try:
            fp = _date.fromisoformat(d["first_paid_date"][:10])
        except (ValueError, TypeError):
            continue
        derived_origin = _period_for(fp)
        if derived_origin != origin_period:
            continue  # first invoice wasn't in origin_period
        if d["revenue_period"] == origin_period:
            continue  # still anchored correctly
        d["name"] = (f"{r['first_name'] or ''} {r['last_name'] or ''}".strip()
                     or f"Contact {r['contact_id']}")
        d["moved_to"] = d["revenue_period"] or "(unassigned)"
        d["ontraport_url"] = f"https://app.ontraport.com/#!/contact/edit&id={r['contact_id']}"
        suspects.append(d)
    suspects.sort(key=lambda x: -x["spent"])
    return {
        "origin_period": origin_period,
        "count": len(suspects),
        "total_paid_removed": sum(x["spent"] for x in suspects),
        "rows": suspects,
    }


def term_migration_audit(target_period: str) -> dict:
    """Every student currently anchored to `target_period` (revenue_period)
    whose first paid invoice date lands in a DIFFERENT term. These are the
    contacts most likely to explain a headline drop in another term.

    Returns {rows: [...], total_paid, count} sorted by paid amount desc.
    """
    from datetime import date as _date
    from .db import get_db as _get_db, period_for as _period_for
    with _get_db() as c:
        rows = c.execute("""
            SELECT s.contact_id, s.first_name, s.last_name, s.email, s.stream,
                   s.location, s.start_date, s.class_period, s.revenue_period,
                   s.is_deferral,
                   COALESCE(s.price, 0) AS price,
                   COALESCE(s.spent, 0) AS spent,
                   (SELECT MIN(COALESCE(closed_date, invoice_date, ''))
                      FROM invoices
                     WHERE contact_id = s.contact_id
                       AND status_code = 1
                       AND COALESCE(total_paid, 0) >= 50) AS first_paid_date,
                   (SELECT COUNT(*) FROM invoices
                     WHERE contact_id = s.contact_id
                       AND status_code IN (2, 3)) AS refund_count
              FROM students s
             WHERE s.revenue_period = ?
        """, (target_period,)).fetchall()
    suspects = []
    for r in rows:
        d = dict(r)
        d["name"] = (f"{r['first_name'] or ''} {r['last_name'] or ''}".strip()
                     or f"Contact {r['contact_id']}")
        if not d["first_paid_date"]:
            continue
        try:
            fp = _date.fromisoformat(d["first_paid_date"][:10])
        except (ValueError, TypeError):
            continue
        derived = _period_for(fp)
        if derived and derived != target_period:
            d["derived_origin"] = derived
            d["ontraport_url"] = f"https://app.ontraport.com/#!/contact/edit&id={r['contact_id']}"
            suspects.append(d)
    suspects.sort(key=lambda x: -x["spent"])
    return {
        "target_period": target_period,
        "count": len(suspects),
        "total_paid": sum(x["spent"] for x in suspects),
        "rows": suspects,
    }


# --- Deferral revenue-period backfill ---------------------------------------
# Adam's model: the deferral tag on ONtraport names the DESTINATION term (the
# cohort she's moving into — "A26 Pilates Course Deferral"). The code needs
# to figure out the ORIGIN term (where her money was actually collected) so
# revenue stays anchored there. Invoice history is the source of truth — her
# first paid invoice tells us which term the sale was made in.
#
# Runs after ingest_invoices in the sync so the invoices table is populated.

MIN_DEFERRAL_INVOICE = 50.0  # ignore trial/test charges below this

def backfill_deferral_periods() -> dict:
    """For every deferred student, override revenue_period from the earliest
    paid invoice ≥ €{MIN_DEFERRAL_INVOICE}. If no invoice history exists we
    leave revenue_period untouched (falls through to whatever apply_tags or
    ingest set from tag-term extraction — the previous fallback logic).

    Returns {updated, unchanged, no_invoice}.
    """
    from .db import get_db, period_for
    from datetime import date as _date
    stats = {"updated": 0, "unchanged": 0, "no_invoice": 0}
    with get_db() as c:
        # Live rows only: a seeded row's origin is whatever the workbook
        # said (or blank = not counted); invoice dates are a heuristic and
        # a late payer would otherwise be "resolved" into the wrong term
        # (Kevin Furey → S26, 2 Oct 2026).
        rows = c.execute("""
            SELECT contact_id, stream, class_period, revenue_period
            FROM students
            WHERE is_deferral = 1 AND COALESCE(is_seeded, 0) = 0
        """).fetchall()
    from .db import seeded_terms as _seeded_terms
    protected = _seeded_terms()
    for r in rows:
        with get_db() as c:
            # Earliest PLAUSIBLE paid invoice. ONtraport leaves closed_date at
            # the Unix epoch on some records; without the floor MIN() picks
            # 1970-01-01 and period_for() hands back "A69" (seen on contact
            # 35623, 2 Oct 2026).
            inv = c.execute("""
                SELECT MIN(COALESCE(closed_date, invoice_date, '')) AS d
                FROM invoices
                WHERE contact_id=? AND status_code=1
                  AND COALESCE(total_paid,0) >= ?
                  AND COALESCE(closed_date, invoice_date, '') >= '2015-01-01'
            """, (r["contact_id"], MIN_DEFERRAL_INVOICE)).fetchone()
        if not inv or not inv["d"]:
            stats["no_invoice"] += 1
            continue
        try:
            d = _date.fromisoformat(inv["d"][:10])
        except (ValueError, TypeError):
            stats["no_invoice"] += 1
            continue
        if d.year < 2015:
            stats["no_invoice"] += 1
            continue
        origin = period_for(d)
        if not origin:
            stats["no_invoice"] += 1
            continue
        if origin in protected:
            # Workbook-owned term: its money is the sheet's. Hold the live
            # row out (blank) rather than count it there by invoice date.
            if r["revenue_period"]:
                with get_db() as c:
                    c.execute("""UPDATE students SET revenue_period = ''
                                 WHERE contact_id=? AND stream=? AND COALESCE(is_seeded,0)=0""",
                              (r["contact_id"], r["stream"]))
            stats["held_out"] = stats.get("held_out", 0) + 1
            continue
        if origin != r["revenue_period"]:
            with get_db() as c:
                c.execute("""UPDATE students SET revenue_period = ?
                             WHERE contact_id=? AND stream=? AND COALESCE(is_seeded,0)=0""",
                          (origin, r["contact_id"], r["stream"]))
            stats["updated"] += 1
        else:
            stats["unchanged"] += 1
    return stats


# --- Follow-on stream period backfill ---------------------------------------
# Cohort streams (PT/Pilates/Reformer) derive `revenue_period` from start_date.
# Follow-on streams (S&C/PPN/AN/FBA) are rolling — Adam's rule is "the term the
# money was paid in." This pass fills in `revenue_period` for those rows from
# the contact's invoice activity.
#
# Heuristic (v1): the contact's most recent paid invoice ≥ €50 is the proxy
# for "when their follow-on payment came in." For students with `spent == 0`
# (potential sales), we use today's period so they appear in the current
# dashboard as outstanding potential. Edge case: a contact who paid for both
# a main course and a follow-on across different terms can have their
# follow-on misattributed by one term — fixable later by ingesting purchase
# line-items (ONtraport object 17) so we can match invoices to products.

MIN_INVOICE_FOR_PERIOD = 50.0  # ignore €0–€49 transactions when picking the proxy

def backfill_followon_periods() -> dict:
    """Set `revenue_period` for every follow-on-stream student row.

    Returns {assigned, fallback_today, still_blank}.
    """
    from .db import period_for
    from .ingest import FOLLOWON_STREAMS  # local import to avoid module-cycle risk
    from datetime import date
    stats = {"assigned": 0, "fallback_today": 0, "still_blank": 0}
    with get_db() as c:
        rows = c.execute(f"""
            SELECT s.contact_id, s.stream, s.spent, s.price,
                   COALESCE(s.start_date,'') AS start_date
            FROM students s
            WHERE s.stream IN ({",".join("?"*len(FOLLOWON_STREAMS))})
              AND (s.revenue_period IS NULL OR s.revenue_period = '')
              AND s.is_dropoff = 0
        """, tuple(FOLLOWON_STREAMS)).fetchall()
        today_period = period_for(date.today())
        for r in rows:
            cid    = r["contact_id"]
            spent  = float(r["spent"] or 0)
            start_d= r["start_date"] or ""
            # Prefer the stream's start_date if ONtraport has one (S&C / FBA).
            if start_d:
                p = period_for(date.fromisoformat(start_d[:10])) if start_d[:10] else ""
                if p:
                    c.execute("UPDATE students SET revenue_period=?, class_period=? "
                              "WHERE contact_id=? AND stream=? AND COALESCE(is_seeded,0)=0",
                              (p, p, cid, r["stream"]))
                    stats["assigned"] += 1
                    continue
            # Otherwise: most recent paid invoice ≥ MIN_INVOICE_FOR_PERIOD
            if spent > 0:
                inv = c.execute("""
                    SELECT COALESCE(closed_date, invoice_date) AS d
                    FROM invoices
                    WHERE contact_id=? AND status_code=1
                      AND COALESCE(total_paid,0) >= ?
                    ORDER BY COALESCE(closed_date, invoice_date) DESC LIMIT 1
                """, (cid, MIN_INVOICE_FOR_PERIOD)).fetchone()
                if inv and inv["d"]:
                    try:
                        p = period_for(date.fromisoformat(inv["d"][:10]))
                    except (ValueError, TypeError):
                        p = ""
                    if p:
                        c.execute("UPDATE students SET revenue_period=?, class_period=COALESCE(NULLIF(class_period,''),?) "
                                  "WHERE contact_id=? AND stream=? AND COALESCE(is_seeded,0)=0",
                                  (p, p, cid, r["stream"]))
                        stats["assigned"] += 1
                        continue
            # Fallback: potential sale → current term
            if today_period:
                c.execute("UPDATE students SET revenue_period=?, class_period=COALESCE(NULLIF(class_period,''),?) "
                          "WHERE contact_id=? AND stream=? AND COALESCE(is_seeded,0)=0",
                          (today_period, today_period, cid, r["stream"]))
                stats["fallback_today"] += 1
            else:
                stats["still_blank"] += 1
    return stats


# --- "Board snapshot for Simon" panel ---------------------------------------
# Reproduces the layout of Adam's previous A25 Dashboard tab so the board can
# see total + COMBO + PILATES + ONLINE/DERRY broken down at a glance.

def _prev_period(period: str) -> str:
    """Previous term. Two-term years to 2026 (S26 → A25, A25 → S25); three
    terms from 2027 (W27 → A26, S27 → W27, A27 → S27, W28 → A27)."""
    if len(period) != 3:
        return ""
    season, yy = period[0].upper(), int(period[1:])
    if yy >= 27:
        return {"W": f"A{yy-1:02d}", "S": f"W{yy:02d}", "A": f"S{yy:02d}"}.get(season, "")
    if season == "S":
        return f"A{yy-1:02d}"
    if season == "A":
        return f"S{yy:02d}"
    return ""

def _segment_fees(period: str, where_sql: str, params: tuple) -> dict:
    """Per-segment Due/Paid/Owed + sales-equivalent. `where_sql` is appended to
    a WHERE that already filters revenue_period. Drop-offs ARE included —
    they paid real money and that money counts in Total Fees Paid, so the
    segment view must include it too or the figures won't reconcile with
    the hero card."""
    with get_db() as c:
        r = c.execute(f"""
            SELECT {ACTIVE_HEADCOUNT_SQL}           AS contacts,
                   COALESCE(SUM({EXPECTED_SQL}),0)  AS due,
                   COALESCE(SUM({COLLECTED_SQL}),0) AS paid
            FROM students
            WHERE revenue_period=? {where_sql}
        """, (period, *params)).fetchone()
    due, paid = r["due"] or 0, r["paid"] or 0
    potential_sales = round(due / SALE_VALUE, 1)
    actual_sales    = round(paid / SALE_VALUE, 1)
    return {
        "contacts": r["contacts"] or 0,
        "due": due, "paid": paid, "owed": max(due - paid, 0),
        "potential_sales": potential_sales,
        "actual_sales": actual_sales,
        "remaining_sales": max(potential_sales - actual_sales, 0),
    }


def simon_panel(period: str) -> dict:
    """One-screen board-level snapshot: per-segment fees and sales, plus a
    'what & when has money come in' history pulled from the snapshots table.

    Segments (per Adam's definitions — these are highlight buckets, not a
    partition; a contact can count in more than one):
      • TOTAL  — everything in the current revenue_period (incl. sales board)
      • COMBO  — anything PT-related (every contact with a PT row)
      • PILATES — anything Pilates-related (Pilates + Reformer rows)
      • ONLINE/DERRY — Online location, Derry (renamed Belfast), or an
                         Online pathway
    """
    # TOTAL: pull straight from fees_summary so the snapshot panel matches
    # the hero card "Total Fees Paid" exactly (was using macro() which
    # excludes drop-offs — drop-off paid amounts were ~€3k missing from
    # the snapshot panel and people noticed the mismatch).
    fees = fees_summary(period)
    t_due  = fees["total"]["due"]
    t_paid = fees["total"]["paid"]
    t_owed = max(fees["total"]["owed"], 0)
    total = {
        "contacts": macro(period)["students"],
        "due": t_due, "paid": t_paid, "owed": t_owed,
        "potential_sales": round(t_due  / SALE_VALUE, 1),
        "actual_sales":    round(t_paid / SALE_VALUE, 1),
        "remaining_sales": max(round((t_due - t_paid) / SALE_VALUE, 1), 0),
    }

    # COMBO = anything PT-related (every contact with a PT stream row).
    combo = _segment_fees(period, "AND stream='PT'", ())

    # PILATES = anything Pilates-related — Pilates + Reformer (reformer is a
    # Pilates variant from a business-grouping point of view).
    pilates = _segment_fees(period,
        "AND stream IN ('Pilates','Reformer')", ())

    # ONLINE/DERRY: Online location, Derry (renamed from Belfast), or anything
    # whose pathway has "Online" in it (covers Online combo pathways).
    online = _segment_fees(period,
        "AND (location IN ('Online','Derry') OR pathway LIKE '%Online%')", ())

    # Money-in summary — top rows + everything else into "Other"
    money_in_rows = by_payment_method(period)

    # Snapshot history (4 most recent month-ends if we have them, else last 4 points)
    with get_db() as c:
        rs = c.execute("""
            SELECT snapshot_date, sales_count, revenue
            FROM snapshots WHERE period=?
            ORDER BY snapshot_date DESC LIMIT 12
        """, (period,)).fetchall()
    history = [{"date": r["snapshot_date"], "sales": r["sales_count"] or 0,
                "revenue": r["revenue"] or 0.0} for r in rs]
    # keep one per calendar month, most recent kept
    seen_months, monthly = set(), []
    for h in history:
        ym = h["date"][:7]
        if ym in seen_months:
            continue
        seen_months.add(ym)
        monthly.append(h)
    monthly = list(reversed(monthly[:4]))  # ascending, max 4

    # % change vs previous term — use the SAME source (fees_summary.total) so
    # the delta is consistent with the figures we display (both include
    # drop-offs).
    prev = _prev_period(period)
    if prev:
        prev_fees = fees_summary(prev)
        prev_paid = prev_fees["total"]["paid"]
        prev_due  = prev_fees["total"]["due"]
    else:
        prev_paid = prev_due = 0
    def _delta(curr, prior):
        if not prior: return None
        return (curr - prior) / prior * 100.0

    deltas = {
        "total_paid": _delta(total["paid"], prev_paid),
        "total_due":  _delta(total["due"],  prev_due),
        # segment-level deltas would require segmenting the previous period the
        # same way — backfill task. Show — for now.
    }

    return {
        "period": period,
        "prev_period": prev,
        "segments": {
            "TOTAL":          total,
            "COMBO":          combo,
            "PILATES":        pilates,
            "ONLINE/DERRY": online,
        },
        "money_in": money_in_rows,
        "history": monthly,
        "deltas": deltas,
    }


# --- Marketing: ad-spend rollups -------------------------------------------
# Feeds the Marketing tab. Data lives in ad_spend (see app/marketing.py).
# All money is stored per-day per-campaign; these queries roll it up by
# month or week and by topic (classifier bucket).

def marketing_summary(months_back: int = 12) -> dict:
    """Monthly matrix of ad spend + leads + CPL by topic.

    Returns:
      {
        "months":  ["2025-07", "2025-08", ..., "2026-06"],
        "topics":  ["Pilates", "Personal Training", "Derry Pilates", ...],
        "matrix":  { (topic, month): {spend, leads, cpl, clicks, impressions} },
        "totals":  per-month totals across all topics,
        "grand":   {spend, leads, cpl} across everything,
      }
    """
    from calendar import monthrange
    end   = date.today().replace(day=1)
    months: list[str] = []
    d = end
    for _ in range(months_back):
        months.append(d.strftime("%Y-%m"))
        # step back one month
        if d.month == 1: d = d.replace(year=d.year - 1, month=12)
        else:            d = d.replace(month=d.month - 1)
    months = list(reversed(months))
    since = f"{months[0]}-01"
    with get_db() as c:
        rs = c.execute("""
            SELECT substr(date,1,7)                AS ym,
                   COALESCE(topic,'Other')         AS topic,
                   COALESCE(SUM(spend),0)          AS spend,
                   COALESCE(SUM(leads),0)          AS leads,
                   COALESCE(SUM(clicks),0)         AS clicks,
                   COALESCE(SUM(impressions),0)    AS impressions
            FROM ad_spend
            WHERE date >= ?
            GROUP BY ym, topic
            ORDER BY ym, topic
        """, (since,)).fetchall()
    topics: set[str] = set()
    matrix: dict[tuple[str, str], dict] = {}
    for r in rs:
        topics.add(r["topic"])
        matrix[(r["topic"], r["ym"])] = {
            "spend":   r["spend"] or 0,
            "leads":   r["leads"] or 0,
            "clicks":  r["clicks"] or 0,
            "impressions": r["impressions"] or 0,
            "cpl":     (r["spend"] / r["leads"]) if r["leads"] else None,
        }
    # Sort topics by total spend (desc), Other last
    def _topic_key(t: str) -> tuple[int, float]:
        total = sum((matrix.get((t, m), {}).get("spend") or 0) for m in months)
        return (1 if t == "Other" else 0, -total)
    topic_list = sorted(topics, key=_topic_key)

    per_month = {m: {"spend": 0.0, "leads": 0, "clicks": 0, "impressions": 0}
                 for m in months}
    for (t, m), v in matrix.items():
        if m in per_month:
            per_month[m]["spend"] += v["spend"]
            per_month[m]["leads"] += v["leads"]
            per_month[m]["clicks"] += v["clicks"]
            per_month[m]["impressions"] += v["impressions"]
    grand_spend = sum(v["spend"] for v in per_month.values())
    grand_leads = sum(v["leads"] for v in per_month.values())
    return {
        "months": months,
        "topics": topic_list,
        "matrix": matrix,
        "totals": per_month,
        "grand": {
            "spend": grand_spend,
            "leads": grand_leads,
            "cpl":   (grand_spend / grand_leads) if grand_leads else None,
        },
    }


def marketing_weekly(weeks_back: int = 12) -> dict:
    """Weekly rollup by topic — same shape as marketing_summary but grained
    by ISO week (Monday-anchored)."""
    from datetime import timedelta as _td
    today = date.today()
    monday = today - _td(days=today.weekday())
    weeks: list[str] = []
    for i in range(weeks_back):
        m = monday - _td(days=7 * i)
        weeks.append(m.isoformat())
    weeks = list(reversed(weeks))
    since = weeks[0]
    with get_db() as c:
        rs = c.execute("""
            SELECT date, COALESCE(topic,'Other') AS topic,
                   COALESCE(SUM(spend),0)  AS spend,
                   COALESCE(SUM(leads),0)  AS leads
            FROM ad_spend
            WHERE date >= ?
            GROUP BY date, topic
        """, (since,)).fetchall()
    # Bucket into weeks
    def _week_start(iso: str) -> str:
        try:
            d = date.fromisoformat(iso)
        except (TypeError, ValueError):
            return ""
        return (d - _td(days=d.weekday())).isoformat()
    week_matrix: dict[tuple[str, str], dict] = {}
    topics: set[str] = set()
    for r in rs:
        w = _week_start(r["date"])
        if not w: continue
        topics.add(r["topic"])
        key = (r["topic"], w)
        cell = week_matrix.setdefault(key, {"spend": 0, "leads": 0})
        cell["spend"] += r["spend"] or 0
        cell["leads"] += r["leads"] or 0
    for k, v in week_matrix.items():
        v["cpl"] = (v["spend"] / v["leads"]) if v["leads"] else None
    def _topic_key(t: str) -> tuple[int, float]:
        total = sum((week_matrix.get((t, w), {}).get("spend") or 0) for w in weeks)
        return (1 if t == "Other" else 0, -total)
    topic_list = sorted(topics, key=_topic_key)
    per_week = {w: {"spend": 0.0, "leads": 0} for w in weeks}
    for (t, w), v in week_matrix.items():
        if w in per_week:
            per_week[w]["spend"] += v["spend"]
            per_week[w]["leads"] += v["leads"]
    return {"weeks": weeks, "topics": topic_list, "matrix": week_matrix, "totals": per_week}


def marketing_by_account(months_back: int = 12) -> list[dict]:
    """Per-account spend + leads over the window — for the account panel."""
    from calendar import monthrange
    end = date.today()
    since = (end.replace(day=1) - timedelta(days=1)).replace(day=1) - timedelta(days=1)
    since = (end.replace(day=1) - timedelta(days=months_back * 31)).replace(day=1).isoformat()
    with get_db() as c:
        rs = c.execute("""
            SELECT platform, COALESCE(ad_account_label, ad_account_id) AS label,
                   ad_account_id,
                   COALESCE(SUM(spend),0) AS spend,
                   COALESCE(SUM(leads),0) AS leads,
                   COUNT(DISTINCT date)   AS days,
                   MIN(date)              AS first_date,
                   MAX(date)              AS last_date
            FROM ad_spend
            WHERE date >= ?
            GROUP BY platform, label
            ORDER BY spend DESC
        """, (since,)).fetchall()
    return [dict(r) for r in rs]


def marketing_unclassified(months_back: int = 3, limit: int = 20) -> list[dict]:
    """Recent campaigns that fell through the classifier to 'Other' — surfaced
    so Adam can spot pattern gaps and update TOPIC_RULES."""
    since = (date.today().replace(day=1) - timedelta(days=months_back * 31)).isoformat()
    with get_db() as c:
        rs = c.execute("""
            SELECT campaign_name, platform,
                   COALESCE(SUM(spend),0) AS spend,
                   MAX(date) AS last_seen
            FROM ad_spend
            WHERE COALESCE(topic,'Other') = 'Other' AND date >= ?
            GROUP BY campaign_name, platform
            ORDER BY spend DESC LIMIT ?
        """, (since, limit)).fetchall()
    return [dict(r) for r in rs]


# --- Invoice-level payment-method tags --------------------------------------
# When a payment lands in ONtraport it's tagged as one method (Stripe by
# default). Adam sometimes needs to record that it was actually Cash / Bank
# Transfer / DSP, or that it was split across multiple methods. We store each
# tag as a `transactions` row (source='manual', direction='in') linked to the
# original invoice via invoice_id. The existing by_payment_method() logic
# already reallocates a contact's spent from its default method to any manual
# entries — invoice tags plug into that automatically.

# The methods offered in the UI. Extend here to add more.
PAYMENT_TAG_METHODS = [
    "Stripe", "Cash", "Card", "Bank Transfer", "Revolut", "DSP", "SkillNet", "Other",
]


def invoice_payment_tags(invoice_id: int) -> list[dict]:
    """Every payment tag currently applied to a given ONtraport invoice."""
    with get_db() as c:
        rs = c.execute("""
            SELECT id, date, subcategory AS method, amount, contact_id, note, created_at
            FROM transactions
            WHERE source='manual' AND direction='in' AND invoice_id=?
            ORDER BY id DESC
        """, (invoice_id,)).fetchall()
    return [dict(r) for r in rs]


def invoice_payment_tags_bulk(invoice_ids: list[int]) -> dict[int, list[dict]]:
    """Batch lookup — {invoice_id → [tag rows]}. Empty list for invoices with
    no tags. Used to hydrate the Activity feed in one query."""
    out: dict[int, list[dict]] = {i: [] for i in invoice_ids}
    if not invoice_ids:
        return out
    qmarks = ",".join("?" for _ in invoice_ids)
    with get_db() as c:
        rs = c.execute(f"""
            SELECT id, date, subcategory AS method, amount, invoice_id, contact_id, note
            FROM transactions
            WHERE source='manual' AND direction='in' AND invoice_id IN ({qmarks})
            ORDER BY id DESC
        """, tuple(invoice_ids)).fetchall()
    for r in rs:
        out.setdefault(r["invoice_id"], []).append(dict(r))
    return out


def set_invoice_payment_tags(invoice_id: int, contact_id: str,
                              entries: list[dict], *,
                              period: str | None = None,
                              tag_date: str | None = None) -> int:
    """Replace ALL tags on an invoice with the given entries.

    `entries` is a list of {method, amount, note}. Empty list clears tags.
    Returns the number of rows inserted.
    """
    from datetime import date as _date
    d = tag_date or _date.today().isoformat()
    with get_db() as c:
        # Wipe previous tags for this invoice first
        c.execute("""DELETE FROM transactions
                     WHERE source='manual' AND direction='in' AND invoice_id=?""",
                  (invoice_id,))
        # Fall back to inferring the period from the contact's student rows if
        # the caller didn't supply one, so the row lands in the right term.
        if period is None:
            r = c.execute("""SELECT revenue_period FROM students
                             WHERE contact_id=? AND revenue_period != ''
                             ORDER BY revenue_period DESC LIMIT 1""",
                          (contact_id,)).fetchone()
            period = r["revenue_period"] if r else ""
        n = 0
        for e in entries:
            method = (e.get("method") or "").strip()
            try:
                amount = float(e.get("amount") or 0)
            except (TypeError, ValueError):
                amount = 0.0
            if not method or amount <= 0:
                continue
            note = (e.get("note") or "").strip() or f"Invoice #{invoice_id} tag"
            c.execute("""
                INSERT INTO transactions
                    (date, period, direction, category, subcategory, amount,
                     contact_id, source, status, note, invoice_id)
                VALUES (?, ?, 'in', 'course_sale', ?, ?, ?, 'manual', 'paid', ?, ?)
            """, (d, period, method, amount, contact_id, note, invoice_id))
            n += 1
    return n


def delete_invoice_payment_tags(invoice_id: int) -> int:
    """Clear all payment tags on an invoice. Returns rowcount."""
    with get_db() as c:
        cur = c.execute("""DELETE FROM transactions
                           WHERE source='manual' AND direction='in' AND invoice_id=?""",
                        (invoice_id,))
        return cur.rowcount


# --- Audit / double-count check ---------------------------------------------
# Show every source of revenue for a period and how they combine into the
# headline figures. Cross-checks: macro.collected should equal student-sum +
# SB-non-overlapping. by_payment_method total should also equal that.

def revenue_audit(period: str) -> dict:
    """Return a full breakdown of where the headline 'collected' for `period`
    comes from, including which Sales Board categories were excluded and why.
    Use the /admin/audit page to inspect."""
    with get_db() as c:
        per_stream = c.execute(f"""
            SELECT stream,
                   {ACTIVE_HEADCOUNT_SQL}           AS contacts,
                   COALESCE(SUM({EXPECTED_SQL}),0)  AS expected,
                   COALESCE(SUM({COLLECTED_SQL}),0) AS collected,
                   COALESCE(SUM({LOST_SQL}),0)      AS lost
            FROM students
            WHERE revenue_period=?
            GROUP BY stream ORDER BY collected DESC
        """, (period,)).fetchall()
        all_sb = c.execute("""
            SELECT category, COALESCE(SUM(amount),0) AS amt
            FROM transactions
            WHERE period=? AND direction='in' AND source='sales_board'
            GROUP BY category ORDER BY amt DESC
        """, (period,)).fetchall()
        manual_in = c.execute("""
            SELECT COALESCE(SUM(amount),0) AS amt
            FROM transactions
            WHERE period=? AND direction='in' AND source='manual'
        """, (period,)).fetchone()
    overlap = _overlapping_categories_for(period)
    stream_rows = [dict(r) for r in per_stream]
    sb_rows = [{"category": r["category"], "amount": r["amt"] or 0,
                "excluded": r["category"] in overlap,
                "reason": ("static overlap" if r["category"] in ALWAYS_OVERLAPPING_SB
                           else (f"overlaps with {SB_CATEGORY_TO_STREAM[r['category']]} student rows"
                                 if r["category"] in overlap else "—"))}
               for r in all_sb]

    student_collected = sum(r["collected"] for r in stream_rows)
    student_expected  = sum(r["expected"]  for r in stream_rows)
    sb_collected_all  = sum(r["amount"] for r in sb_rows)
    sb_collected_kept = sum(r["amount"] for r in sb_rows if not r["excluded"])
    sb_collected_skip = sum(r["amount"] for r in sb_rows if r["excluded"])

    m = macro(period)
    by_meth = by_payment_method(period)
    payment_method_total = sum(r["collected"] for r in by_meth)

    return {
        "period": period,
        "streams":      stream_rows,
        "sales_board":  sb_rows,
        "manual_in":    manual_in["amt"] or 0,
        "totals": {
            "student_expected":      student_expected,
            "student_collected":     student_collected,
            "sb_collected_all":      sb_collected_all,
            "sb_collected_kept":     sb_collected_kept,
            "sb_collected_excluded": sb_collected_skip,
            "headline_collected":    m["collected"],
            "headline_expected":     m["expected"],
            "payment_method_total":  payment_method_total,
        },
        "checks": {
            # macro.collected == students.spent + non-overlapping SB
            "macro_matches_components":
                round(m["collected"], 2) == round(student_collected + sb_collected_kept, 2),
            "by_payment_method_matches_macro":
                round(payment_method_total, 2) == round(m["collected"], 2),
        },
        "overlap_set": sorted(overlap),
        "always_overlap": sorted(ALWAYS_OVERLAPPING_SB),
    }


# --- Recent transactions / invoice activity feed ----------------------------
# A searchable list of invoice-level money events: closed, declined, in
# collections, etc. Used as the "what just happened" feed when board members
# ask "show me where this €X came from".

def recent_transactions(*, q: str = "", days: int = 30, status: str = "",
                         stream: str = "", limit: int = 500) -> dict:
    """List invoices joined to student bio, filtered by free-text query +
    optional date window / status / stream.

    `q` matches against name (case-insensitive substring), email, contact_id,
    and invoice id. Returns the most recent matches first.
    """
    args: list = []
    where_parts = ["1=1"]
    # Date window — keyed on closed_date when present, else invoice_date.
    if days and days > 0:
        cutoff = (date.today() - timedelta(days=days)).isoformat()
        where_parts.append(
            "(COALESCE(i.closed_date, i.invoice_date, '') >= ?)"
        )
        args.append(cutoff)
    if status:
        # Accept either a status name ("Closed", "Declined") or a status_code int
        try:
            code = int(status)
            where_parts.append("i.status_code = ?")
            args.append(code)
        except ValueError:
            where_parts.append("i.status = ?")
            args.append(status)
    if stream:
        where_parts.append("s.stream = ?")
        args.append(stream)
    if q:
        like = f"%{q.strip()}%"
        where_parts.append("""(
            COALESCE(s.first_name,'') LIKE ? OR
            COALESCE(s.last_name,'')  LIKE ? OR
            COALESCE(s.email,'')      LIKE ? OR
            i.contact_id              LIKE ? OR
            CAST(i.id AS TEXT)        LIKE ?
        )""")
        args.extend([like, like, like, like, like])
    where_sql = " AND ".join(where_parts)
    sql = f"""
        SELECT i.id          AS invoice_id,
               i.contact_id,
               i.status_code, i.status,
               i.total, i.total_paid, i.balance,
               i.invoice_date, i.closed_date, i.due_date,
               i.last_recharge_date, i.recharge_attempts,
               s.first_name, s.last_name, s.email, s.phone,
               s.stream, s.location, s.start_date, s.group_id,
               s.revenue_period
        FROM invoices i
        LEFT JOIN students s ON s.contact_id = i.contact_id
        WHERE {where_sql}
        ORDER BY COALESCE(i.closed_date, i.invoice_date) DESC, i.id DESC
        LIMIT ?
    """
    args.append(limit)
    with get_db() as c:
        rows = c.execute(sql, args).fetchall()
    # Batch-hydrate payment tags for every invoice in the result set
    tag_map = invoice_payment_tags_bulk([r["invoice_id"] for r in rows])
    out = []
    for r in rows:
        d = dict(r)
        d["name"] = f"{d.get('first_name') or ''} {d.get('last_name') or ''}".strip() \
                    or f"Contact {d['contact_id']}"
        d["display_date"] = d["closed_date"] or d["invoice_date"] or ""
        d["ontraport_invoice_url"] = f"https://app.ontraport.com/#!/invoice/edit&id={d['invoice_id']}"
        d["ontraport_contact_url"] = f"https://app.ontraport.com/#!/contact/edit&id={d['contact_id']}"
        d["payment_tags"] = tag_map.get(d["invoice_id"], [])
        d["tag_total"] = sum(t["amount"] or 0 for t in d["payment_tags"])
        out.append(d)
    # Summary roll-up of what's in the result set
    summary = {
        "count": len(out),
        "total_paid":   sum((r["total_paid"] or 0) for r in out),
        "total_value":  sum((r["total"] or 0)      for r in out),
        "balance_open": sum((r["balance"] or 0)    for r in out),
        "by_status":    {},
    }
    for r in out:
        st = r["status"] or "—"
        summary["by_status"][st] = summary["by_status"].get(st, 0) + 1
    return {
        "rows": out,
        "summary": summary,
        "filters": {"q": q, "days": days, "status": status, "stream": stream, "limit": limit},
    }


# --- Attendance export ------------------------------------------------------
# Tutors get a downloadable attendance sheet per cohort, with one row per
# student and one column per session date. Plus theory + practical exam +
# notes columns at the right. Session dates are generated from the cohort's
# timetable string — see _generate_session_dates for the parsing rules.

_WEEKDAY_TOKENS = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}


def _weekdays_in_text(text: str) -> list[int]:
    """Return weekday indices (0=Mon..6=Sun) appearing in the text, in order
    they first appear. Matches whole-word tokens so 'Sunday' doesn't double-
    match 'sun'."""
    t = (text or "").lower()
    found: list[int] = []
    for tok, idx in _WEEKDAY_TOKENS.items():
        # word boundary check
        if re.search(rf"\b{tok}\b", t) and idx not in found:
            found.append(idx)
    return found


def _generate_session_dates(stream: str, timetable: str, qualification: str,
                            start_date: str) -> list[date]:
    """Best-effort: turn (stream, timetable, qualification, start_date) into
    a list of class session dates.

    Patterns we recognise:
      • "(N Weeks)"            → N-week course span (default 16 for PT cohort
                                 streams, 8 for shorter blocks)
      • "Bi-Weekly" / "Bi Weekly" / "Fortnight" → every 2 weeks
      • "Intensive" / "5 Days" / "3 Weekend Intensive"
                               → consecutive-day or weekend-block layouts
      • S&C "Phase 1 (Fri, Sat, Sun)" → 3 consecutive days
      • S&C "Phase 2 (Sat, Sun)"      → 2 consecutive days
      • S&C "Phase 1 & 2 (5 Days)"    → 5 consecutive days

    Falls back to weekly sessions on the start-date's weekday for 16 weeks
    if nothing parses. Returns a sorted list of distinct dates.
    """
    if not start_date:
        return []
    try:
        d0 = date.fromisoformat(start_date[:10])
    except ValueError:
        return []

    tt = (timetable or "").lower()
    qual = (qualification or "").lower()
    combined = f"{tt} {qual}"

    # Multi-day intensive blocks
    if "phase 1 & 2" in qual or "phase 1 and 2" in qual or "5 day" in tt or "5 days" in tt:
        return [d0 + timedelta(days=i) for i in range(5)]
    if "phase 1" in qual and "phase 2" not in qual:
        # Fri/Sat/Sun
        return [d0 + timedelta(days=i) for i in range(3)]
    if "phase 2" in qual:
        # Sat/Sun
        return [d0 + timedelta(days=i) for i in range(2)]

    # "3 Weekend Intensive (Sat & Sun)" — three Sat+Sun pairs, two weeks apart
    if "weekend intensive" in tt or "3 weekend" in tt:
        out = []
        cur = d0
        for _ in range(3):
            out.append(cur)
            out.append(cur + timedelta(days=1))
            cur += timedelta(days=14)
        return sorted(set(out))

    # Extract week count
    m_weeks = re.search(r"(\d+)\s*week", tt)
    weeks = int(m_weeks.group(1)) if m_weeks else None

    is_biweekly = bool(re.search(r"bi[- ]?weekly|fortnight", tt))

    # Weekday tokens — what days do sessions fall on?
    days = _weekdays_in_text(combined)
    if not days:
        days = [d0.weekday()]
    days.sort()

    # Default duration
    if weeks is None:
        if is_biweekly:
            weeks = 16          # standard Pilates/Reformer cert span
        elif stream in {"PT", "Pilates", "Reformer"}:
            weeks = 16
        else:
            weeks = 8

    step_days = 14 if is_biweekly else 7
    horizon = d0 + timedelta(weeks=weeks)

    sessions: list[date] = []
    for dow in days:
        # First occurrence of this weekday on/after the start date
        first = d0 + timedelta(days=(dow - d0.weekday()) % 7)
        cur = first
        while cur < horizon:
            sessions.append(cur)
            cur += timedelta(days=step_days)

    return sorted(set(sessions))


def attendance_export(group_id: str) -> dict:
    """Build the attendance-sheet payload for a class group.

    Returns:
      {
        label, stream, location, timetable, start_date,
        session_dates: [date,...],
        students: [{contact_id, name, email, phone, payment_status, status, ...}],
      }
    Returns None if the group doesn't exist.
    """
    g = group_detail(group_id)
    if not g:
        return None
    sessions = _generate_session_dates(
        g["stream"], g.get("timetable"), g["students"][0].get("qualification", ""),
        g["start_date"]
    )
    return {
        "group_id": group_id,
        "label": g["label"],
        "stream": g["stream"],
        "location": g["location"],
        "timetable": g.get("timetable") or "",
        "qualification": g["students"][0].get("qualification", "") if g["students"] else "",
        "start_date": g["start_date"],
        "session_dates": sessions,
        "students": [
            {
                "contact_id":     s["contact_id"],
                "name":           s["name"],
                "email":          s.get("email") or "",
                "phone":          s.get("phone") or "",
                "payment_status": s.get("payment_status") or "",
                "status":         s.get("status") or "",
            }
            for s in g["students"]
        ],
    }


# --- Unified all-streams student browser -----------------------------------
# A single flat list of every student across every stream (PT + Pilates +
# Reformer + S&C + PPN + AN + FBA + …). Supports filtering by period, stream,
# location, paid-percentage bucket, and a free-text search. Feeds
# /admin/students + a configurable CSV export.

ALL_STUDENT_FIELDS = [
    # (key, label)
    ("contact_id",     "Contact ID"),
    ("name",           "Name"),
    ("first_name",     "First name"),
    ("last_name",      "Last name"),
    ("email",          "Email"),
    ("phone",          "Phone"),
    ("stream",         "Stream"),
    ("qualification",  "Course / qualification"),
    ("pathway",        "Pathway"),
    ("location",       "Location"),
    ("timetable",      "Timetable"),
    ("start_date",     "Start date"),
    ("class_period",   "Class term"),
    ("revenue_period", "Revenue term"),
    ("price",          "Price (€)"),
    ("spent",          "Paid (€)"),
    ("outstanding",    "Outstanding (€)"),
    ("paid_pct",       "% paid"),
    ("payment_plan",   "Payment plan"),
    ("payment_method", "Payment method"),
    ("payment_status", "Payment status"),
    ("is_deferral",    "Deferral?"),
    ("is_dropoff",     "Drop-off?"),
    ("cert_issued",    "Cert issued?"),
]

DEFAULT_EXPORT_FIELDS = [
    "name", "qualification", "start_date", "location", "timetable",
]


def all_students(*, period: str | None = None,
                  stream: str | None = None,
                  location: str | None = None,
                  paid_bucket: str | None = None,   # 'above_50' | 'below_50' | 'paid' | 'unpaid'
                  include_dropoffs: bool = True,
                  start_dates: list[str] | None = None,  # empty/None = all
                  q: str | None = None,
                  limit: int = 5000) -> dict:
    """Every student row across every stream, filtered.

    Returns {rows, counts, filters}. Each row has computed convenience
    fields: name, outstanding, paid_pct, ontraport_url.
    """
    sql_parts = ["1=1"]
    args: list = []
    if period:
        # Match either class_period or revenue_period — most user-natural
        sql_parts.append("(class_period = ? OR revenue_period = ?)")
        args += [period, period]
    if stream:
        sql_parts.append("stream = ?")
        args.append(stream)
    if location:
        sql_parts.append("COALESCE(NULLIF(location,''),'—') = ?")
        args.append(location)
    if not include_dropoffs:
        sql_parts.append("is_dropoff = 0")
    if start_dates:
        qmarks = ",".join("?" for _ in start_dates)
        sql_parts.append(f"COALESCE(start_date,'') IN ({qmarks})")
        args.extend(start_dates)
    if q:
        like = f"%{q.strip().lower()}%"
        sql_parts.append("""(
            LOWER(COALESCE(first_name,'')||' '||COALESCE(last_name,'')) LIKE ?
            OR LOWER(COALESCE(email,''))         LIKE ?
            OR LOWER(COALESCE(qualification,'')) LIKE ?
            OR LOWER(COALESCE(location,''))      LIKE ?
            OR contact_id = ?
        )""")
        args.extend([like, like, like, like, q.strip()])
    where_sql = " AND ".join(sql_parts)
    with get_db() as c:
        rs = c.execute(f"""
            SELECT contact_id, first_name, last_name, email, phone,
                   stream, qualification, pathway, location, timetable,
                   start_date, class_period, revenue_period,
                   COALESCE(price,0) AS price, COALESCE(spent,0) AS spent,
                   payment_plan, payment_method, payment_status,
                   COALESCE(is_deferral,0) AS is_deferral,
                   COALESCE(is_dropoff,0)  AS is_dropoff,
                   COALESCE(cert_issued,0) AS cert_issued
            FROM students
            WHERE {where_sql}
            ORDER BY last_name, first_name, stream
            LIMIT ?
        """, (*args, limit)).fetchall()
    rows = []
    for r in rs:
        d = dict(r)
        name = f"{d.get('first_name') or ''} {d.get('last_name') or ''}".strip()
        d["name"] = name or f"Contact {d['contact_id']}"
        d["outstanding"] = max((d["price"] or 0) - (d["spent"] or 0), 0)
        d["paid_pct"] = round((d["spent"] / d["price"] * 100) if d["price"] else 0, 1)
        d["ontraport_url"] = f"https://app.ontraport.com/#!/contact/edit&id={d['contact_id']}"
        rows.append(d)
    # Apply paid-bucket filter in Python (needs computed paid_pct)
    if paid_bucket == "above_50":
        rows = [r for r in rows if r["paid_pct"] > 50]
    elif paid_bucket == "below_50":
        rows = [r for r in rows if r["paid_pct"] <= 50]
    elif paid_bucket == "paid":
        rows = [r for r in rows if r["paid_pct"] >= 100]
    elif paid_bucket == "unpaid":
        rows = [r for r in rows if r["paid_pct"] == 0]
    counts = {
        "total":     len(rows),
        "above_50":  sum(1 for r in rows if r["paid_pct"] > 50),
        "below_50":  sum(1 for r in rows if r["paid_pct"] <= 50),
        "fully_paid":sum(1 for r in rows if r["paid_pct"] >= 100),
        "unpaid":    sum(1 for r in rows if r["paid_pct"] == 0),
        "deferrals": sum(1 for r in rows if r["is_deferral"]),
        "dropoffs":  sum(1 for r in rows if r["is_dropoff"]),
        "total_price":       sum(r["price"] for r in rows),
        "total_paid":        sum(r["spent"] for r in rows),
        "total_outstanding": sum(r["outstanding"] for r in rows),
    }
    return {
        "rows":   rows,
        "counts": counts,
        "filters": {
            "period": period, "stream": stream, "location": location,
            "paid_bucket": paid_bucket, "q": q,
            "include_dropoffs": include_dropoffs,
        },
    }


def cert_export_groups(period: str) -> list[dict]:
    """All cohorts eligible for cert export, grouped by stream for the UI picker."""
    with get_db() as c:
        rs = c.execute("""
            SELECT group_id, stream, location, start_date, timetable,
                   COUNT(*) AS students,
                   SUM(CASE WHEN cert_issued=1 THEN 1 ELSE 0 END) AS already_issued
            FROM students
            WHERE class_period = ? AND is_dropoff = 0
            GROUP BY group_id ORDER BY start_date, stream, location
        """, (period,)).fetchall()
    out = []
    for r in rs:
        if r["stream"] not in CERT_EXPORT_STREAMS:
            continue
        d = dict(r)
        d["label"] = friendly_group_label(r["stream"], r["location"],
                                          r["start_date"], r["timetable"])
        out.append(d)
    return out


def cert_export_rows(group_ids: list[str]) -> tuple[list[dict], int]:
    """Per-student rows for a list of group_ids.

    Returns (rows, max_quals) — max_quals is the widest qual count across all rows,
    so the CSV writer can pad columns uniformly.
    """
    if not group_ids:
        return [], 0
    qmarks = ",".join("?" for _ in group_ids)
    with get_db() as c:
        rs = c.execute(f"""
            SELECT contact_id, first_name, last_name, email, phone,
                   stream, qualification, location, timetable, start_date, group_id
            FROM students
            WHERE group_id IN ({qmarks}) AND is_dropoff = 0
            ORDER BY stream, location, start_date, last_name, first_name
        """, group_ids).fetchall()
    rows: list[dict] = []
    max_quals = 0
    for r in rs:
        d = dict(r)
        d["name"] = f"{d.get('first_name') or ''} {d.get('last_name') or ''}".strip()
        d["quals"] = _split_quals(d["qualification"])
        if len(d["quals"]) > max_quals:
            max_quals = len(d["quals"])
        rows.append(d)
    return rows, max(max_quals, 1)


def class_groups(period: str) -> list[dict]:
    """Cohorts scheduled to run in `period` (matched on class_period).

    A student deferred INTO this term still shows up in the head-count
    (they're physically in the room) but their fees are excluded from the
    group's expected/collected totals — that money was counted in their
    ORIGINAL term (revenue_period), and summing it into this term's group
    aggregate would double-count against the finance report. Deferrals
    are surfaced separately via `deferred_in` so the group page can render
    a badge.
    """
    with get_db() as c:
        # Money-in rule per cohort: drop-offs' paid money counts, their
        # unpaid remainder doesn't; deferred-in students are head-counted
        # but their money stays in the origin term.
        # Head-count is by class; money only where this is also the revenue
        # term — so a student sold in A25 sitting in an S26 class (or a live
        # row held out of a seeded term, revenue_period='') is counted as a
        # body in the room but never as this term's money.
        rs = c.execute(f"""
            SELECT group_id, stream, location, start_date, timetable,
                   {ACTIVE_HEADCOUNT_SQL} AS students,
                   SUM(CASE WHEN COALESCE(revenue_period,'') != ? AND COALESCE(revenue_period,'') != '' THEN 1 ELSE 0 END) AS deferred_in,
                   SUM(CASE WHEN COALESCE(revenue_period,'') = '' THEN 1 ELSE 0 END) AS unlisted,
                   COALESCE(SUM(CASE WHEN revenue_period = ? THEN {EXPECTED_SQL}  ELSE 0 END),0) AS expected,
                   COALESCE(SUM(CASE WHEN revenue_period = ? THEN {COLLECTED_SQL} ELSE 0 END),0) AS collected,
                   COALESCE(SUM(CASE WHEN revenue_period = ? THEN {LOST_SQL}      ELSE 0 END),0) AS lost
            FROM students
            WHERE class_period = ?
            GROUP BY group_id ORDER BY start_date, stream, location
        """, (period, period, period, period, period)).fetchall()
    out = []
    for r in rs:
        d = _row_with_pct(r)
        d["label"] = friendly_group_label(r["stream"], r["location"], r["start_date"], r["timetable"])
        d["deferred_in"] = r["deferred_in"] or 0
        d["unlisted"]    = r["unlisted"] or 0     # live rows held out of a seeded term
        out.append(d)
    return out

def chase_list(period: str | None = None) -> list[dict]:
    """Outstanding-balance invoices, deduped to one row per contact.
    Multiple failed-retry attempts on the same student show as a single row
    with summed balance and max attempts. Most recent invoice id is kept so
    the 'Open in ONtraport' link points at the latest."""
    sql = """
        SELECT i.contact_id,
               COUNT(*)               AS invoice_count,
               SUM(i.balance)         AS balance,
               MAX(i.recharge_attempts) AS recharge_attempts,
               MAX(i.last_recharge_date) AS last_recharge_date,
               MAX(i.id)              AS invoice_id,
               -- if any invoice is in collections, show that; else declined
               MIN(i.status_code)     AS status_code,
               s.first_name, s.last_name, s.email, s.phone,
               s.stream, s.location, s.start_date, s.group_id,
               s.revenue_period, s.payment_plan
        FROM invoices i
        LEFT JOIN students s ON s.contact_id = i.contact_id
        WHERE i.status_code IN (0, 5) AND i.balance > 0
    """
    args = []
    if period:
        sql += " AND (s.revenue_period = ? OR s.revenue_period IS NULL)"
        args.append(period)
    sql += " GROUP BY i.contact_id ORDER BY MAX(i.last_recharge_date) DESC, SUM(i.balance) DESC"
    with get_db() as c:
        rs = c.execute(sql, args).fetchall()
    out = []
    for r in rs:
        d = dict(r)
        d["status"] = "Collections" if d["status_code"] == 0 else "Declined"
        d["name"] = f"{d.get('first_name','') or ''} {d.get('last_name','') or ''}".strip() or f"Contact {d['contact_id']}"
        d["ontraport_invoice_url"]  = f"https://app.ontraport.com/#!/invoice/edit&id={d['invoice_id']}"
        d["ontraport_contact_url"]  = f"https://app.ontraport.com/#!/contact/edit&id={d['contact_id']}"
        digits = "".join(c for c in (d.get("phone") or "") if c.isdigit())
        first = (d.get("first_name") or "").strip() or "there"
        msg = (
            f"Hi {first}, this is Adam from Image Fitness Training. "
            f"Quick note — there's an outstanding payment of €{d['balance']:.0f} on your course "
            f"({d['invoice_count']} attempt{'s' if d['invoice_count']!=1 else ''} not gone through). "
            f"You can settle it here: [paste invoice link]. Let me know if any issues. — Adam"
        )
        d["whatsapp_url"] = f"https://wa.me/{digits}?text=" + _urlencode(msg) if digits else ""
        d["note"] = ""
        out.append(d)

    # Workbook-owned (finished) terms: add everyone still owing who has no
    # failed card payment, so the whole balance of the term is chaseable
    # from one page. See db.COLLECTIONS_EXCLUDE / COLLECTIONS_NOTES.
    from .db import seeded_terms, COLLECTIONS_EXCLUDE, COLLECTIONS_NOTES
    if period and period in seeded_terms():
        with get_db() as c:
            owing = c.execute("""
                SELECT contact_id, first_name, last_name, email, phone, stream, location,
                       start_date, group_id, revenue_period, payment_plan,
                       COALESCE(price,0) AS price, COALESCE(spent,0) AS spent
                FROM students
                WHERE revenue_period = ? AND COALESCE(is_dropoff,0) = 0
                  AND COALESCE(price,0) - COALESCE(spent,0) > 0.5
            """, (period,)).fetchall()
        course_owed = {}
        for s in owing:
            course_owed[s["contact_id"]] = course_owed.get(s["contact_id"], 0) + (s["price"] - s["spent"])
        for d in out:
            d["course_owed"] = course_owed.get(d["contact_id"])
            d["note"] = COLLECTIONS_NOTES.get(str(d["contact_id"]), "")
        have = {str(d["contact_id"]) for d in out}
        for s in owing:
            cid = str(s["contact_id"])
            if cid in have or cid in COLLECTIONS_EXCLUDE:
                continue
            d = dict(s)
            d.update(invoice_count=0, balance=s["price"] - s["spent"], course_owed=s["price"] - s["spent"],
                     recharge_attempts=0, last_recharge_date=None, invoice_id=None,
                     status_code=9, status="Owing",
                     note=COLLECTIONS_NOTES.get(cid, ""))
            d["name"] = f"{d.get('first_name') or ''} {d.get('last_name') or ''}".strip() or f"Contact {cid}"
            d["ontraport_contact_url"] = f"https://app.ontraport.com/#!/contact/edit&id={cid}"
            d["ontraport_invoice_url"] = d["ontraport_contact_url"]
            digits = "".join(ch for ch in (d.get("phone") or "") if ch.isdigit())
            first = (d.get("first_name") or "").strip() or "there"
            msg = (f"Hi {first}, this is Adam from Image Fitness Training. "
                   f"Quick note — there's a remaining balance of €{d['balance']:.0f} on your course fees. "
                   f"You can settle it here: [paste payment link]. Let me know if any issues. — Adam")
            # No one-tap message where the money is owed by a funder, not the student.
            d["whatsapp_url"] = (f"https://wa.me/{digits}?text=" + _urlencode(msg)) if digits and not d["note"] else ""
            have.add(cid)
            out.append(d)
        out.sort(key=lambda d: (d["status_code"], -(d["balance"] or 0)))

    # Payment-plan detector (Adam, 3 Dec 2026): an active student who still
    # owes money but has no live ONtraport open order never fails a payment,
    # so never reaches Collections on their own. Surface them here as
    # "Set up plan". Skipped until the open-orders pull has run at least once.
    if period:
        import re as _re
        with get_db() as c:
            have_orders = c.execute("SELECT COUNT(*) FROM open_orders").fetchone()[0]
            planned = {r[0] for r in c.execute("SELECT DISTINCT contact_id FROM open_orders WHERE is_course=1")} if have_orders else set()
            owing2 = c.execute("""
                SELECT contact_id, first_name, last_name, email, phone, stream, location,
                       start_date, group_id, revenue_period, payment_plan, payment_method,
                       COALESCE(price,0) AS price, COALESCE(spent,0) AS spent
                FROM students
                WHERE revenue_period = ? AND COALESCE(is_dropoff,0) = 0
                  AND COALESCE(price,0) - COALESCE(spent,0) > 1
            """, (period,)).fetchall() if have_orders else []
        from .db import COLLECTIONS_EXCLUDE as _EXC, COLLECTIONS_NOTES as _NOTES
        funded = _re.compile(r"skillnet|dsp|grant|life|k67|tesg|cash|bank|transfer|revolut|\bref\b", _re.I)
        by_cid = {str(d["contact_id"]): d for d in out}
        added = False
        for s in owing2:
            cid = str(s["contact_id"])
            if cid in planned or cid in _EXC:
                continue
            hint = funded.search(f"{s['payment_plan'] or ''} {s['payment_method'] or ''}")
            extra = "No payment plan set up" + (f" (plan text: {s['payment_plan']} - may be funded or paying another way)" if hint else "")
            if cid in by_cid:                      # already listed (failed payment / owing)
                d = by_cid[cid]
                if "No payment plan" not in (d.get("note") or ""):
                    d["note"] = "; ".join(x for x in (d.get("note"), extra) if x)
                continue
            d = dict(s)
            owes = s["price"] - s["spent"]
            d.update(invoice_count=0, balance=owes, course_owed=owes, recharge_attempts=0,
                     last_recharge_date=None, invoice_id=None, status_code=8, status="No plan",
                     note="; ".join(x for x in (_NOTES.get(cid, ""),
                                    (f"Plan text: {s['payment_plan']} - may be funded or paying another way" if hint else "")) if x))
            d["name"] = f"{d.get('first_name') or ''} {d.get('last_name') or ''}".strip() or f"Contact {cid}"
            d["ontraport_contact_url"] = f"https://app.ontraport.com/#!/contact/edit&id={cid}"
            d["ontraport_invoice_url"] = d["ontraport_contact_url"]
            digits = "".join(ch for ch in (d.get("phone") or "") if ch.isdigit())
            first = (d.get("first_name") or "").strip() or "there"
            msg = (f"Hi {first}, this is Adam from Image Fitness Training. "
                   f"We don't have a payment plan set up yet for the remaining €{owes:.0f} on your course. "
                   f"Can I get that set up with you? — Adam")
            d["whatsapp_url"] = (f"https://wa.me/{digits}?text=" + _urlencode(msg)) if digits and not hint else ""
            by_cid[cid] = d
            out.append(d); added = True
        if added:
            out.sort(key=lambda d: (d["status_code"], -(d["balance"] or 0)))
    return out

def admin_work(period: str | None = None) -> list[dict]:
    """Surface students with missing/broken data so they can be tidied up
    in ONtraport. One row per (contact × stream × issue type)."""
    sql = """
        SELECT contact_id, first_name, last_name, email, phone,
               stream, qualification, location, start_date, timetable,
               price, spent, payment_plan, group_id, revenue_period
        FROM students
        WHERE is_dropoff = 0
    """
    args = []
    if period:
        sql += " AND (revenue_period = ? OR revenue_period IS NULL OR revenue_period = '')"
        args.append(period)
    with get_db() as c:
        rs = c.execute(sql, args).fetchall()

    issues = []
    for r in rs:
        d = dict(r)
        name = f"{d.get('first_name','') or ''} {d.get('last_name','') or ''}".strip() or f"Contact {d['contact_id']}"
        url = f"https://app.ontraport.com/#!/contact/edit&id={d['contact_id']}"
        ctx = {"contact_id": d["contact_id"], "name": name,
               "stream": d["stream"], "url": url, "group_id": d["group_id"],
               "spent": d["spent"] or 0, "price": d["price"] or 0}

        # price = 0 but spent / qual set → real student missing price
        if (d["spent"] or 0) > 0 and (d["price"] or 0) == 0:
            issues.append({**ctx, "task": "Set course price",
                "detail": f"Paid €{d['spent']:.0f} but price field is empty"})
        elif (d["qualification"] or "").strip() and (d["price"] or 0) == 0:
            issues.append({**ctx, "task": "Set course price",
                "detail": f"Qualification '{d['qualification']}' but no price"})

        # missing payment plan with non-zero balance
        if (d["price"] or 0) > (d["spent"] or 0) + 0.01 and not (d["payment_plan"] or "").strip():
            issues.append({**ctx, "task": "Set up payment plan",
                "detail": f"Outstanding €{(d['price'] or 0) - (d['spent'] or 0):.0f}, no plan recorded"})

        # missing qualification (= course name)
        if not (d["qualification"] or "").strip():
            issues.append({**ctx, "task": "Set course / qualification",
                "detail": f"{d['stream']} student without a qualification value"})

        # missing start date
        if not (d["start_date"] or "").strip() and d["stream"] in ("PT", "Pilates"):
            issues.append({**ctx, "task": "Set start date",
                "detail": f"{d['stream']} enrolment without a start date"})

        # missing email
        if not (d["email"] or "").strip():
            issues.append({**ctx, "task": "Add email address",
                "detail": "No email on file — can't send invoice / reminders"})

        # missing phone
        if not (d["phone"] or "").strip():
            issues.append({**ctx, "task": "Add phone number",
                "detail": "No phone on file — WhatsApp follow-ups blocked"})

    # Dedup identical (contact, task) pairs (PT + Pilates dual enrol students
    # often share the same missing field).
    seen = set()
    deduped = []
    for it in issues:
        key = (it["contact_id"], it["task"])
        if key in seen: continue
        seen.add(key)
        deduped.append(it)

    # Apply dismissals — hide items dismissed > 30 seconds ago, keep recent ones
    # so the row can show its undo button.
    from datetime import datetime, timedelta
    with get_db() as c:
        rows = c.execute("SELECT contact_id, task, dismissed_at FROM admin_dismissals").fetchall()
    dismissals = {(r["contact_id"], r["task"]): r["dismissed_at"] for r in rows}
    now = datetime.now()
    out = []
    for it in deduped:
        d = dismissals.get((it["contact_id"], it["task"]))
        it["dismissed_at"] = d
        if d:
            try:
                age = (now - datetime.fromisoformat(d)).total_seconds()
            except ValueError: age = 99
            if age <= 30:
                it["undo_seconds_left"] = max(0, int(30 - age))
                it["dismissed"] = True
                out.append(it)
            # else: hide permanently
        else:
            it["dismissed"] = False
            out.append(it)
    out.sort(key=lambda x: (x["dismissed"], x["task"], x["name"]))
    return out

def admin_work_summary(period: str | None = None) -> dict:
    rows = admin_work(period)
    by_task = {}
    for r in rows:
        by_task[r["task"]] = by_task.get(r["task"], 0) + 1
    return {"count": len(rows), "by_task": by_task}

def chase_for_group(group_id: str) -> list[dict]:
    """Chase items for a class group, deduped to one row per contact."""
    sql = """
        SELECT i.contact_id,
               COUNT(*)               AS invoice_count,
               SUM(i.balance)         AS balance,
               MAX(i.recharge_attempts) AS recharge_attempts,
               MAX(i.last_recharge_date) AS last_recharge_date,
               MAX(i.id)              AS invoice_id,
               MIN(i.status_code)     AS status_code,
               s.first_name, s.last_name, s.phone, s.stream, s.location
        FROM invoices i
        JOIN students s ON s.contact_id = i.contact_id
        WHERE s.group_id = ? AND i.status_code IN (0, 5) AND i.balance > 0
        GROUP BY i.contact_id
        ORDER BY MAX(i.last_recharge_date) DESC, SUM(i.balance) DESC
    """
    with get_db() as c:
        rs = c.execute(sql, (group_id,)).fetchall()
    out = []
    for r in rs:
        d = dict(r)
        d["status"] = "Collections" if d["status_code"] == 0 else "Declined"
        d["name"] = f"{d.get('first_name','') or ''} {d.get('last_name','') or ''}".strip() or f"Contact {d['contact_id']}"
        d["ontraport_invoice_url"] = f"https://app.ontraport.com/#!/invoice/edit&id={d['invoice_id']}"
        d["ontraport_contact_url"] = f"https://app.ontraport.com/#!/contact/edit&id={d['contact_id']}"
        digits = "".join(ch for ch in (d.get("phone") or "") if ch.isdigit())
        d["whatsapp_url"] = f"https://wa.me/{digits}" if digits else ""
        out.append(d)
    return out

def chase_summary(period: str | None = None) -> dict:
    rows = chase_list(period)
    return {
        "count": len(rows),
        "total_balance": sum(r["balance"] for r in rows),
        "by_status": {
            "Collections": sum(1 for r in rows if r["status_code"] == 0),
            "Declined":    sum(1 for r in rows if r["status_code"] == 5),
            "Owing":       sum(1 for r in rows if r["status_code"] == 9),
            "NoPlan":      sum(1 for r in rows if r["status_code"] == 8),
        },
    }

def _urlencode(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")

def periods_with_data() -> list[str]:
    with get_db() as c:
        rs = c.execute("""
            SELECT DISTINCT revenue_period AS p FROM students
            WHERE revenue_period <> ''
            ORDER BY substr(p,2),
                     CASE substr(p,1,1) WHEN 'W' THEN 1 WHEN 'S' THEN 2 WHEN 'A' THEN 3 ELSE 9 END
        """).fetchall()
    return [r["p"] for r in rs]


# --- Accounts: where the money actually lands (€ / £) -----------------------
# Adam, 19 Oct 2026: Derry / Harlow / Braintree students pay in £ into the
# GBP Stripe account; everyone else in € (Stripe EUR, cash, bank transfer,
# Revolut, Skillnet). ONtraport stores every amount in € (converted at its
# own rate), so the headline stays €; this view splits it by account and
# shows the £ side at GBP_RATE (env, default 0.86 £ per €) for the toggle.

GBP_RATE = float(__import__("os").environ.get("GBP_RATE", "0.86"))

def accounts_summary(period: str) -> dict:
    """Collected money by receiving account, plus the £-paying students."""
    manual = _manual_payments_per_contact(period)
    with get_db() as c:
        rows = c.execute(f"""
            SELECT contact_id, first_name||' '||last_name AS name, stream, location,
                   COALESCE(NULLIF(payment_method,''),'Stripe') AS method,
                   COALESCE(NULLIF(currency,''),'EUR') AS currency,
                   COALESCE(price,0) AS price, {COLLECTED_SQL} AS spent, is_dropoff
            FROM students WHERE revenue_period=?
        """, (period,)).fetchall()
    accounts: dict[str, float] = {}
    gbp_rows = []
    for r in rows:
        spent = r["spent"] or 0
        for m, amt in manual.get(r["contact_id"], {}).items():
            accounts[m] = accounts.get(m, 0) + amt
            spent -= amt
        spent = max(spent, 0)
        acct = r["method"]
        if acct == "Stripe":
            acct = "Stripe GBP" if r["currency"] == "GBP" else "Stripe EUR"
        accounts[acct] = accounts.get(acct, 0) + spent
        if r["currency"] == "GBP":
            gbp_rows.append({**dict(r), "spent_eur": spent, "spent_gbp": spent * GBP_RATE,
                             "price_gbp": (r["price"] or 0) * GBP_RATE})
    sb = sum(_sales_board_by_category(period).values())
    if sb > 0:
        accounts["Sales Board (other streams)"] = sb
    total = sum(accounts.values()) or 1
    out = sorted(({"account": k, "eur": v, "gbp": v * GBP_RATE, "pct": v / total * 100}
                  for k, v in accounts.items() if v > 0), key=lambda x: -x["eur"])
    gbp_rows.sort(key=lambda x: (x["location"] or "", x["name"] or ""))
    return {"accounts": out, "total_eur": total, "rate": GBP_RATE,
            "gbp_students": gbp_rows,
            "gbp_total_eur": sum(x["spent_eur"] for x in gbp_rows),
            "gbp_total_gbp": sum(x["spent_gbp"] for x in gbp_rows),
            "gbp_due_eur": sum((x["price"] or 0) for x in gbp_rows if not x["is_dropoff"])}


def stripe_fees_summary(period: str) -> dict:
    """Actual Stripe fees (balance transactions pulled by app.stripe_fees)
    over the term's date window, by month and currency, plus the resulting
    'money to bank' for the term: non-Stripe money in full + Stripe money
    net of the effective fee rate seen in the window."""
    from .db import period_window
    lo, hi = period_window(period)
    with get_db() as c:
        have = c.execute("SELECT COUNT(*) FROM stripe_balance_tx").fetchone()[0]
        months = c.execute("""
            SELECT substr(created,1,7) AS month, currency,
                   COUNT(*) AS n, SUM(amount) AS gross, SUM(fee) AS fees, SUM(net) AS net
            FROM stripe_balance_tx
            WHERE type IN ('charge','payment') AND created >= ? AND created <= ?
            GROUP BY month, currency ORDER BY month, currency
        """, (lo, hi + "T23:59:59")).fetchall() if lo else []
        tot = c.execute("""
            SELECT SUM(amount) AS gross, SUM(fee) AS fees, SUM(net) AS net, COUNT(*) AS n
            FROM stripe_balance_tx
            WHERE type IN ('charge','payment') AND created >= ? AND created <= ?
        """, (lo, hi + "T23:59:59")).fetchone() if lo else None
        alltime = c.execute("""
            SELECT SUM(amount) AS gross, SUM(fee) AS fees FROM stripe_balance_tx
            WHERE type IN ('charge','payment')
        """).fetchone()
    gross = (tot["gross"] if tot else 0) or 0
    fees  = (tot["fees"]  if tot else 0) or 0
    eff   = (fees / gross) if gross else ((alltime["fees"] or 0) / (alltime["gross"] or 1) if alltime and alltime["gross"] else 0.0)
    acc = accounts_summary(period)
    stripe_eur = sum(a["eur"] for a in acc["accounts"] if a["account"].startswith("Stripe"))
    other_eur  = acc["total_eur"] - stripe_eur
    est_fees   = stripe_eur * eff
    return {
        "configured": have > 0,
        "window": (lo, hi),
        "months": [dict(m) for m in months],
        "window_gross": gross, "window_fees": fees, "window_net": (tot["net"] if tot else 0) or 0,
        "window_n": (tot["n"] if tot else 0) or 0,
        "effective_rate": eff,
        "stripe_collected_eur": stripe_eur, "other_collected_eur": other_eur,
        "estimated_fees_eur": est_fees,
        "money_to_bank_eur": acc["total_eur"] - est_fees,
    }

def _row_with_pct(r) -> dict:
    d = dict(r)
    expected = d.get("expected") or 0
    collected = d.get("collected") or 0
    d["outstanding"] = expected - collected
    d["pct"] = (collected / expected * 100) if expected else 0.0
    return d
