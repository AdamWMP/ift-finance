"""SQLite schema + period derivation. Single source of truth for the dashboard."""
from __future__ import annotations
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

# DATA_DIR is set in production (Docker / Render) to a mounted volume so the
# DB survives restarts. Locally it falls back to next to the code.
DATA_DIR = Path(os.environ.get("DATA_DIR", str(Path(__file__).resolve().parent)))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "ift_finance.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS students (
    id INTEGER PRIMARY KEY,
    contact_id TEXT NOT NULL,
    first_name TEXT, last_name TEXT, email TEXT, phone TEXT,
    stream TEXT NOT NULL,                 -- PT | Pilates | Reformer | S&C | PPN | AN | Combo
    qualification TEXT,
    location TEXT,
    start_date TEXT,                      -- ISO yyyy-mm-dd
    timetable TEXT,
    price REAL DEFAULT 0,
    spent REAL DEFAULT 0,
    payment_plan TEXT,
    payment_method TEXT,                  -- Stripe | Cash | Bank | Revolut | SkillNet | DSP
    pathway TEXT,                         -- The Cert | The Career | The Business | The Studio | Reformer | Other
    group_id TEXT,                        -- "{stream} · {location} · {start_date}"
    class_period TEXT,                    -- where they sit (S26, A26, …)
    revenue_period TEXT,                  -- where their money is counted (deferrals differ)
    is_deferral INTEGER DEFAULT 0,
    is_dropoff INTEGER DEFAULT 0,
    is_grant INTEGER DEFAULT 0,
    payment_status TEXT,                  -- paid | partial | collections | declined | unpaid
    cert_issued INTEGER DEFAULT 0,        -- manual tick: physical cert handed over
    cert_issued_at TEXT,
    currency TEXT DEFAULT '',             -- ONtraport last_currency_used: EUR | GBP (Derry / Harlow / Braintree payers)
    is_seeded INTEGER DEFAULT 0,          -- row came from a historical-term seed (A25/S25):
                                          -- the live sync may refresh `spent` only, never
                                          -- location / start / price / period
    UNIQUE(contact_id, stream)
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    period TEXT,
    direction TEXT NOT NULL,              -- in | out
    category TEXT NOT NULL,               -- course_sale | grant | corporate | marketing | refund | …
    subcategory TEXT,
    amount REAL NOT NULL,
    contact_id TEXT,
    source TEXT,                          -- ontraport | stripe | manual
    status TEXT,                          -- paid | pending | collections | declined
    note TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);

-- Point-in-time snapshots — every daily sync writes one row per
-- (date, contact_id, stream) so the /admin/wayback view can render the
-- dashboard as it looked on any past day. Sales-board snapshot mirrors the
-- same idea for the SB categories that flow into macro.collected.
CREATE TABLE IF NOT EXISTS student_snapshot (
    snapshot_date TEXT NOT NULL,          -- YYYY-MM-DD
    contact_id TEXT NOT NULL,
    stream TEXT NOT NULL,
    first_name TEXT, last_name TEXT,
    email TEXT,
    location TEXT,
    start_date TEXT,
    qualification TEXT,
    price REAL DEFAULT 0,
    spent REAL DEFAULT 0,
    class_period TEXT,
    revenue_period TEXT,
    is_dropoff INTEGER DEFAULT 0,
    is_deferral INTEGER DEFAULT 0,
    payment_status TEXT,
    payment_method TEXT,
    PRIMARY KEY (snapshot_date, contact_id, stream)
);
CREATE INDEX IF NOT EXISTS ix_ss_date   ON student_snapshot(snapshot_date);
CREATE INDEX IF NOT EXISTS ix_ss_period ON student_snapshot(snapshot_date, revenue_period);

CREATE TABLE IF NOT EXISTS sales_board_snapshot (
    snapshot_date TEXT NOT NULL,
    period TEXT NOT NULL,
    category TEXT NOT NULL,
    amount REAL,
    PRIMARY KEY (snapshot_date, period, category)
);
CREATE INDEX IF NOT EXISTS ix_sbs_date ON sales_board_snapshot(snapshot_date);

CREATE TABLE IF NOT EXISTS ad_spend (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,                   -- ISO yyyy-mm-dd (day of spend)
    platform TEXT NOT NULL,               -- meta | google
    ad_account_id TEXT NOT NULL,
    ad_account_label TEXT,                -- 'IFT' | 'Studio' — display shorthand
    campaign_id TEXT,
    campaign_name TEXT NOT NULL,
    spend REAL NOT NULL DEFAULT 0,        -- € spent (currency-normalised at ingest)
    impressions INTEGER,
    clicks INTEGER,
    leads INTEGER,                        -- lead-form results / conversions
    topic TEXT,                           -- classified at ingest: Pilates | PT | Derry Pilates | Swords Studio | ...
    fetched_at TEXT DEFAULT (datetime('now')),
    UNIQUE(date, platform, campaign_id)
);
CREATE INDEX IF NOT EXISTS ix_ad_spend_date ON ad_spend(date);
CREATE INDEX IF NOT EXISTS ix_ad_spend_topic ON ad_spend(topic);
CREATE INDEX IF NOT EXISTS ix_ad_spend_platform ON ad_spend(platform);

CREATE TABLE IF NOT EXISTS ad_accounts (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL,               -- meta | google
    account_id TEXT NOT NULL,             -- e.g. act_1234567890 or 123-456-7890
    label TEXT NOT NULL,                  -- 'IFT' | 'Studio' — display
    enabled INTEGER DEFAULT 1,
    UNIQUE(platform, account_id)
);

CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY,
    snapshot_date TEXT NOT NULL,
    period TEXT NOT NULL,
    sales_count INTEGER,
    revenue REAL,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE(snapshot_date, period)
);

CREATE TABLE IF NOT EXISTS issues (
    id INTEGER PRIMARY KEY,
    contact_id TEXT,
    name TEXT,
    stream TEXT,
    issue TEXT,
    detected_at TEXT DEFAULT (datetime('now')),
    acked_at TEXT
);

CREATE TABLE IF NOT EXISTS notes (
    contact_id TEXT NOT NULL,
    stream TEXT NOT NULL DEFAULT '',
    body TEXT,
    updated_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (contact_id, stream)
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS admin_dismissals (
    contact_id TEXT NOT NULL,
    task TEXT NOT NULL,
    dismissed_at TEXT NOT NULL,
    PRIMARY KEY (contact_id, task)
);

CREATE TABLE IF NOT EXISTS unmatched_payments (
    id INTEGER PRIMARY KEY,
    stripe_charge_id TEXT UNIQUE,
    date TEXT,
    amount REAL,
    last4 TEXT,
    name TEXT,
    email TEXT,
    student_id_hint TEXT,
    resolved_contact_id TEXT,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY,            -- ONtraport invoice id
    contact_id TEXT NOT NULL,
    status_code INTEGER,               -- 0..9 per ONtraport
    status TEXT,                       -- decoded label
    total REAL,
    total_paid REAL,
    balance REAL,
    invoice_date TEXT,
    closed_date TEXT,
    due_date TEXT,
    last_recharge_date TEXT,
    recharge_attempts INTEGER,
    fetched_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_invoices_contact ON invoices(contact_id);
CREATE INDEX IF NOT EXISTS ix_invoices_status ON invoices(status_code);

CREATE INDEX IF NOT EXISTS ix_students_period ON students(class_period, revenue_period);
CREATE INDEX IF NOT EXISTS ix_students_loc ON students(location);
CREATE INDEX IF NOT EXISTS ix_students_pathway ON students(pathway);
CREATE INDEX IF NOT EXISTS ix_tx_period ON transactions(period, direction, category);
"""

# ---- Targets and constants -------------------------------------------------
SALE_VALUE = 2100.0  # €1 of revenue ÷ this = "sales-equivalent"
SALES_TARGETS = [200, 250, 300, 350, 400]

# Pathway = the qualification name as it lives in ONtraport, suffixed with the
# stream when the same qual exists across PT and Pilates (e.g. The Cert (PT)
# vs The Cert (Pilates)). No hardcoded taxonomy — clean up labels in ONtraport
# and the dashboard reflects.
DUAL_NAMED_QUALS = {"The Cert", "The Career", "The Launchpad", "Launchpad Bundle"}

# Pilates: the Qualifications dropdown (f2302) was rebuilt in ONtraport and
# only sign-ups since then carry a value, so most Pilates rows would land in
# "Unspecified". ONtraport still says which package it is: the Reformer
# price / spent fields are populated for The Career (Matwork + Reformer) and
# zero for The Cert (Mat only). Labels match the live f2302 options exactly
# so derived and explicit rows group together (Adam, 19 Oct 2026).
PILATES_CERT   = "The Cert (Mat Pilates Instructor EQF Level 4)"
PILATES_CAREER = "The Career (Matwork + Reformer)"

def pilates_pathway(qual: str, reformer_price: float = 0.0, reformer_spent: float = 0.0) -> str:
    q = (qual or "").strip()
    if q: return q
    return PILATES_CAREER if (reformer_price or 0) > 0 or (reformer_spent or 0) > 0 else PILATES_CERT

def pathway_for(qual: str, stream: str, *, reformer_price: float = 0.0, reformer_spent: float = 0.0) -> str:
    q = (qual or "").strip()
    if stream == "Pilates":
        return pilates_pathway(q, reformer_price, reformer_spent)
    if not q: return "Unspecified"
    if q in DUAL_NAMED_QUALS:
        return f"{q} ({stream})"
    return q

# Location normalization. Belfast → Derry per business decision.
LOCATION_RENAMES = {"Belfast": "Derry", "Dublin - Belfast": "Derry"}
KNOWN_LOCATIONS = [
    "Dublin - Swords", "Dublin - Tallaght", "Cork", "Galway", "Limerick",
    "Wexford", "Derry", "Clare", "Kerry", "Manchester", "Online",
]

# Sales-board transaction category → display label on the dashboard.
# Reformer/S&C/etc. don't have raw_students rows; their revenue comes
# entirely from the Sales Board.
CATEGORY_STREAM = {
    "reformer":              "Reformer",
    "fba":                   "FBA",
    "nutricert":             "NutriCert",
    "pre_post_natal":        "PPN",
    "sc_dublin":             "S&C",
    "sc_galway":             "S&C",
    "iftg_global":           "IFTG Online",
    "ai_coaches":            "AI for Coaches",
    "brand_launch":          "Brand Launch",
    "advanced_programming":  "Advanced Programming",
    "online_pilates":        "Online Pilates",
    "tesg_grants":           "Grants (TESG)",
    "sponsored":             "Sponsored",     # employer / gym-paid places (LIFE, K67 Pillo) — A25 import
}

def normalize_location(loc: str) -> str:
    if not loc: return ""
    loc = loc.strip()
    return LOCATION_RENAMES.get(loc, loc)

INVOICE_STATUS = {
    0: "Collections", 1: "Closed", 2: "Refunded", 3: "Partially Refunded",
    4: "Voided", 5: "Declined", 6: "Write Off", 7: "Pending",
    8: "Draft", 9: "Open",
}

def aggregate_payment_status(invoices: list[dict]) -> str:
    """Per-contact rollup. Priority order: Collections > Declined > Paid >
    Partial > Open > Unpaid."""
    if not invoices: return "unpaid"
    codes = {int(i.get("status_code") or 0) for i in invoices}
    if 0 in codes: return "collections"
    if 5 in codes and any(float(i.get("balance") or 0) > 0 for i in invoices if int(i.get("status_code") or -1) == 5):
        return "declined"
    closed = [i for i in invoices if int(i.get("status_code") or -1) == 1]
    if closed and all(float(i.get("balance") or 0) == 0 for i in invoices):
        return "paid"
    if closed: return "partial"
    if any(c in codes for c in (7, 9)): return "open"
    return "unpaid"

@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()

def init_db():
    with get_db() as c:
        c.executescript(SCHEMA)
        # idempotent column adds for existing DBs
        existing = {r["name"] for r in c.execute("PRAGMA table_info(students)").fetchall()}
        for col, ddl in [("cert_issued", "INTEGER DEFAULT 0"),
                         ("cert_issued_at", "TEXT")]:
            if col not in existing:
                c.execute(f"ALTER TABLE students ADD COLUMN {col} {ddl}")
        # invoice_id on transactions — used to trace an invoice-level payment
        # method tag back to the underlying ONtraport invoice. Nullable so
        # existing manual (non-invoice-linked) transactions keep working.
        existing_tx = {r["name"] for r in c.execute("PRAGMA table_info(transactions)").fetchall()}
        if "invoice_id" not in existing_tx:
            c.execute("ALTER TABLE transactions ADD COLUMN invoice_id INTEGER")
            c.execute("CREATE INDEX IF NOT EXISTS ix_tx_invoice ON transactions(invoice_id)")
        existing_st = {r["name"] for r in c.execute("PRAGMA table_info(students)").fetchall()}
        if "is_seeded" not in existing_st:
            c.execute("ALTER TABLE students ADD COLUMN is_seeded INTEGER DEFAULT 0")
        if "currency" not in existing_st:
            c.execute("ALTER TABLE students ADD COLUMN currency TEXT DEFAULT ''")
        c.execute("""CREATE TABLE IF NOT EXISTS stripe_balance_tx (
            id TEXT PRIMARY KEY, created TEXT, type TEXT, currency TEXT,
            amount REAL, fee REAL, net REAL, description TEXT, source_id TEXT)""")
        c.execute("CREATE INDEX IF NOT EXISTS ix_sbt_created ON stripe_balance_tx(created)")
        # ONtraport open orders (payment plans still billing) — refreshed
        # every sync; drives the "no payment plan set up" detector.
        c.execute("""CREATE TABLE IF NOT EXISTS open_orders (
            id TEXT PRIMARY KEY, contact_id TEXT, name TEXT, next_date TEXT,
            next_amount REAL, remaining INTEGER, currency TEXT, is_course INTEGER DEFAULT 0)""")
        c.execute("CREATE INDEX IF NOT EXISTS ix_oo_contact ON open_orders(contact_id)")

def extract_origin_period(text: str | None) -> str:
    """Pull a term marker (S25 / A25 / S26 / A26 …) out of any string.

    Used to figure out where a deferred student's original SALE was made,
    so their money stays counted in the correct term even when their class
    start date moves. Deferral tags in ONtraport are typically named like
    "S26 Pilates Course Deferral" or "A25 Combo Deferral" — we anchor on
    that S## / A## token. Returns '' when nothing matches.
    """
    import re as _re
    if not text: return ""
    m = _re.search(r"\b([SAW]\d{2})\b", text, _re.I)
    return m.group(1).upper() if m else ""


def period_for(d: date | None) -> str:
    """Term for a course start date.

    Up to 2026 (two terms):  Feb–Jul → S{yy}, Aug–Dec → A{yy}, Jan → A{yy-1}.
    From 2027 (three terms, Adam 2 Oct 2026):
        Jan–Apr → W{yy}  (Winter)
        May–Aug → S{yy}  (Summer)
        Sep–Dec → A{yy}  (Autumn)
    So Jan-2026 starts stay A25 but Jan-2027 starts are W27, not A26.
    """
    if not d: return ""
    y, m = d.year, d.month
    yy = y % 100
    if y >= 2027:
        if m <= 4:  return f"W{yy:02d}"
        if m <= 8:  return f"S{yy:02d}"
        return f"A{yy:02d}"
    if 2 <= m <= 7:  return f"S{yy:02d}"
    if 8 <= m <= 12: return f"A{yy:02d}"
    return f"A{(y - 1) % 100:02d}"  # January

def period_window(period: str) -> tuple[str, str]:
    """Inclusive ISO date window a term's course starts fall in. Used to
    scope date-based pulls (Stripe balance transactions) to a term."""
    if not period or len(period) != 3: return ("", "")
    s, yy = period[0].upper(), 2000 + int(period[1:])
    if yy >= 2027:
        return {"W": (f"{yy}-01-01", f"{yy}-04-30"), "S": (f"{yy}-05-01", f"{yy}-08-31"),
                "A": (f"{yy}-09-01", f"{yy}-12-31")}.get(s, ("", ""))
    return {"S": (f"{yy}-02-01", f"{yy}-07-31"), "A": (f"{yy}-08-01", f"{yy+1}-01-31")}.get(s, ("", ""))

def set_meta(key: str, value: str) -> None:
    with get_db() as c:
        c.execute("""
            INSERT INTO meta (key, value, updated_at) VALUES (?, ?, datetime('now'))
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')
        """, (key, value))

def get_meta(key: str) -> tuple[str | None, str | None]:
    with get_db() as c:
        r = c.execute("SELECT value, updated_at FROM meta WHERE key=?", (key,)).fetchone()
    return (r["value"], r["updated_at"]) if r else (None, None)

# --- Adam's explicit term rulings --------------------------------------------
# (contact_id, stream) -> revenue term. These win over the date rule, the
# tag/invoice origin writers AND the "workbook is the whole term" hold-out,
# because Adam ruled on each one by name (3 Dec 2026). '' = count nowhere.
#   • Four students tagged "A25 … Sale" in ONtraport but started Feb/Mar
#     2026 and are not on the A25 workbook: "if they're tagged A25 they
#     must be A25". Their class stays S26; their money is A25.
#   • 54610: one person, one sale — only the A25 workbook row counts; the
#     second (PT) row ONtraport carries for the same person must not add a
#     second sale to S26.
PERIOD_OVERRIDES: dict[tuple[str, str], str] = {
    ("104053", "PT"):      "A25",
    ("104307", "PT"):      "A25",
    ("50591",  "PT"):      "A25",
    ("104614", "Pilates"): "A25",
    ("54610",  "PT"):      "",
}

# Per-student corrections Adam made while going through the A25 owing list
# (3 Dec 2026). A25 rows are seeded from the workbook, so ONtraport edits
# alone would never reach the dashboard; these are the dashboard's record.
#   price    -> agreed fee is this figure (overrides sheet / ONtraport)
#   settled  -> nothing further is owed by the student: fee due is capped at
#               what the rollup shows as paid, because the balance was met
#               elsewhere and is already counted there (a sponsor payment in
#               the other-streams line, or credit moved from another student)
#   dropoff  -> treat as a drop-off (unpaid remainder is "lost", not due)
STUDENT_OVERRIDES: dict[tuple[str, str], dict] = {
    ("103807", "Pilates"): {"price": 2100.0},   # total agreed at 2,100
    ("37906",  "PT"):      {"price": 2600.0},   # total agreed at 2,600
    ("46727",  "PT"):      {"price": 2400.0},   # total agreed at 2,400
    ("54063",  "PT"):      {"settled": True},   # paid via LIFE (sponsored line)
    ("41232",  "Pilates"): {"settled": True},   # 1,500 credited from contact 54233
    ("55028",  "PT"):      {"dropoff": True},
}

# Debt Collection View, workbook-owned terms (Adam, 3 Dec 2026): once a term
# is finished, everyone still owing belongs on the chase list, not only
# those with a failed card payment. ONtraport's own Collections screen can
# only show failed transactions, so the dashboard adds the rest.
#   COLLECTIONS_EXCLUDE - contacts Adam said to leave out
#   COLLECTIONS_NOTES   - who to chase when it is not the student
COLLECTIONS_EXCLUDE: set[str] = {"66174"}
COLLECTIONS_NOTES: dict[str, str] = {
    "103623": "Chase the DSP grant (about 2,000 pending), not the student",
    "39732":  "Balance is a 1,000 DSP grant - chase the grant, not the student",
}

def apply_period_overrides() -> dict:
    """Stamp PERIOD_OVERRIDES and STUDENT_OVERRIDES onto the students table.
    Called at the end of ingest and seed import, after the tag writer, and
    as the last period-writing step of the sync so no heuristic gets the
    final word over an explicit ruling."""
    n = 0
    with get_db() as c:
        for (cid, stream), term in PERIOD_OVERRIDES.items():
            n += c.execute(
                "UPDATE students SET revenue_period=? "
                "WHERE contact_id=? AND stream=? AND COALESCE(revenue_period,'') != ?",
                (term, cid, stream, term)).rowcount
        for (cid, stream), o in STUDENT_OVERRIDES.items():
            if "price" in o:
                n += c.execute("UPDATE students SET price=? WHERE contact_id=? AND stream=? AND price != ?",
                               (o["price"], cid, stream, o["price"])).rowcount
            if o.get("settled"):
                n += c.execute("UPDATE students SET price=COALESCE(spent,0), payment_status='paid' "
                               "WHERE contact_id=? AND stream=? AND (price != COALESCE(spent,0) OR payment_status != 'paid')",
                               (cid, stream)).rowcount
            if o.get("dropoff"):
                n += c.execute("UPDATE students SET is_dropoff=1 WHERE contact_id=? AND stream=? AND COALESCE(is_dropoff,0)=0",
                               (cid, stream)).rowcount
            # keep the derived status honest after a price change
            c.execute("""UPDATE students SET payment_status = CASE
                             WHEN price > 0 AND COALESCE(spent,0) >= price THEN 'paid'
                             ELSE payment_status END
                         WHERE contact_id=? AND stream=?""", (cid, stream))
    return {"overrides": len(PERIOD_OVERRIDES) + len(STUDENT_OVERRIDES), "rows_changed": n}


def seeded_terms() -> set[str]:
    """Terms imported from a Finance Report workbook (A25, later S25 …).
    For these the workbook IS the term: no live ONtraport row may be
    assigned revenue there by date, tag, or invoice — it is held out
    (revenue_period='') and surfaced as 'unlisted' instead."""
    # Derived from the seeded rows' REVENUE term (non-deferrals only): that
    # is the term the workbook was for. Not class_period — a student sold
    # in A25 for a Feb-2026 intake has an S26 class, and S26 is not
    # workbook-owned. Not deferrals — their revenue term is wherever they
    # came from (S25, A23 …), which may not be imported at all.
    with get_db() as c:
        return {r[0] for r in c.execute(
            "SELECT DISTINCT revenue_period FROM students "
            "WHERE COALESCE(is_seeded,0)=1 AND COALESCE(is_deferral,0)=0 "
            "  AND COALESCE(revenue_period,'') != ''"
        ).fetchall()}

def parse_date(s: str | None) -> date | None:
    if not s: return None
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y"):
        try: return datetime.strptime(s, fmt).date()
        except ValueError: continue
    return None
