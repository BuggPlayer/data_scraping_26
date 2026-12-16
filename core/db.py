"""
SQLite-backed lead store. Gives the scraper persistence across runs so the
same business is never re-scraped/re-contacted twice, and gives cold
email/calling a place to track outcomes and opt-outs.
"""

import os
import re
import sqlite3
from contextlib import contextmanager


DATA_DIR = os.environ.get("LEADGEN_DATA_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "leads.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    place_id TEXT UNIQUE,
    business_name TEXT,
    category TEXT,
    locality TEXT,
    region TEXT,
    country TEXT,
    address TEXT,
    phone TEXT,
    website TEXT,
    email TEXT,
    rating REAL,
    reviews INTEGER,
    business_status TEXT,
    maps_url TEXT,
    lead_score INTEGER,
    qualification TEXT,
    source TEXT DEFAULT 'google_maps',
    do_not_contact INTEGER DEFAULT 0,
    do_not_contact_reason TEXT,
    call_status TEXT DEFAULT 'not_called',
    call_notes TEXT,
    last_called_at TEXT,
    email_status TEXT DEFAULT 'not_sent',
    last_emailed_at TEXT,
    ai_pitch TEXT,
    batch_id TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    label TEXT,
    sources TEXT,
    categories_summary TEXT,
    locations_summary TEXT,
    lead_count INTEGER DEFAULT 0,
    output_dir TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    params TEXT,
    status TEXT NOT NULL DEFAULT 'queued',   -- queued|running|done|error|cancelled|interrupted
    progress INTEGER DEFAULT 0,
    message TEXT,
    error TEXT,
    checkpoint TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER REFERENCES leads(id),
    first_name TEXT,
    last_name TEXT,
    title TEXT,
    email TEXT,
    phone TEXT,
    linkedin_url TEXT,
    source TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
"""


@contextmanager
def connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def _add_missing_columns(conn):
    existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(leads)")}
    for column, ddl_type in (
        ("region", "TEXT"), ("country", "TEXT"), ("ai_pitch", "TEXT"), ("batch_id", "TEXT"),
        ("domain", "TEXT"), ("phone_norm", "TEXT"), ("enrich_status", "TEXT"),
        ("email_verified", "TEXT"), ("site_alive", "INTEGER"), ("verified_at", "TEXT"),
    ):
        if column not in existing_cols:
            conn.execute(f"ALTER TABLE leads ADD COLUMN {column} {ddl_type}")


def _m2_indexes(conn):
    for name, col in (("country", "country"), ("batch", "batch_id"), ("dnc", "do_not_contact"),
                      ("domain", "domain"), ("phone_norm", "phone_norm"), ("score", "lead_score")):
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_leads_{name} ON leads({col})")


def _m3_provenance(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS lead_sources (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lead_id INTEGER REFERENCES leads(id),
        source TEXT, source_id TEXT, raw_json TEXT,
        first_seen TEXT DEFAULT CURRENT_TIMESTAMP, last_seen TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(source, source_id)
    );
    CREATE TABLE IF NOT EXISTS rejects (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT, reason TEXT, payload TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)


def _m4_backfill(conn):
    """Fill domain/phone_norm for existing rows and seed provenance from place_id."""
    from core.normalize import canonical_domain, normalize_phone
    for r in conn.execute("SELECT id, website, phone, country, place_id, source FROM leads").fetchall():
        conn.execute("UPDATE leads SET domain=?, phone_norm=? WHERE id=?",
                     (canonical_domain(r["website"] or ""), normalize_phone(r["phone"] or "", r["country"] or ""), r["id"]))
        if r["place_id"]:
            conn.execute("INSERT OR IGNORE INTO lead_sources(lead_id, source, source_id) VALUES (?,?,?)",
                         (r["id"], r["source"] or "google_maps", r["place_id"]))


def _m5_ops(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS suppression (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL CHECK(kind IN ('email','domain','phone')),
        value TEXT NOT NULL, reason TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(kind, value)
    );
    CREATE TABLE IF NOT EXISTS exports_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lead_id INTEGER, target TEXT, external_id TEXT, status TEXT, detail TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(lead_id, target)
    );
    CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        action TEXT, detail TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS schedules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT, job_type TEXT NOT NULL, params TEXT NOT NULL,
        interval_hours REAL NOT NULL, enabled INTEGER DEFAULT 1,
        last_run TEXT, next_run TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)


def _add_cols(conn, table, cols):
    existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    for column, ddl in cols:
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _m6_campaigns(conn):
    """Campaigns (projects), per-campaign search memory, run stats, duplicate events."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS campaigns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        slug TEXT,
        template TEXT DEFAULT 'custom',
        goal TEXT DEFAULT '',
        tags TEXT DEFAULT '',
        scoring_json TEXT DEFAULT '',
        opener_prompt TEXT DEFAULT '',
        notes TEXT DEFAULT '',
        archived INTEGER DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS search_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id INTEGER, run_id TEXT,
        source TEXT, keyword TEXT, location TEXT, fingerprint TEXT,
        found INTEGER DEFAULT 0, new_count INTEGER DEFAULT 0,
        searched_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_search_fp ON search_log(campaign_id, fingerprint);
    CREATE TABLE IF NOT EXISTS dup_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT, campaign_id INTEGER,
        incoming_name TEXT, incoming_source TEXT,
        matched_lead_id INTEGER, reason TEXT, action TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_dup_run ON dup_events(run_id);
    """)
    _add_cols(conn, "leads", [("campaign_id", "INTEGER")])
    _add_cols(conn, "batches", [
        ("campaign_id", "INTEGER"), ("tags", "TEXT DEFAULT ''"),
        ("found_count", "INTEGER DEFAULT 0"), ("new_count", "INTEGER DEFAULT 0"),
        ("dup_count", "INTEGER DEFAULT 0"), ("reject_count", "INTEGER DEFAULT 0"),
        ("searches_total", "INTEGER DEFAULT 0"), ("searches_skipped", "INTEGER DEFAULT 0"),
        ("status", "TEXT DEFAULT 'done'"), ("finished_at", "TEXT"),
    ])
    conn.execute("INSERT OR IGNORE INTO campaigns(id, name, slug, template, goal) "
                 "VALUES (1, 'Legacy (before campaigns)', 'legacy', 'custom', 'Everything scraped before campaigns existed')")
    conn.execute("UPDATE leads SET campaign_id = 1 WHERE campaign_id IS NULL")
    conn.execute("UPDATE batches SET campaign_id = 1 WHERE campaign_id IS NULL")
    conn.execute("UPDATE batches SET finished_at = created_at WHERE finished_at IS NULL")
    conn.execute("UPDATE batches SET found_count = lead_count, new_count = lead_count WHERE found_count = 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_campaign ON leads(campaign_id)")


def _m7_industry(conn):
    _add_cols(conn, "campaigns", [("industry", "TEXT DEFAULT ''")])
    _add_cols(conn, "leads", [("industry", "TEXT DEFAULT ''")])
    conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_industry ON leads(industry)")
    from core.industries import classify
    for r in conn.execute("SELECT id, category, business_name FROM leads WHERE COALESCE(industry,'')=''").fetchall():
        conn.execute("UPDATE leads SET industry=? WHERE id=?",
                     (classify(f"{r['category']} {r['business_name']}"), r["id"]))


def _m8_users(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL UNIQUE,
        name TEXT DEFAULT '',
        role TEXT NOT NULL DEFAULT 'member' CHECK(role IN ('admin','member','viewer')),
        password_hash TEXT NOT NULL,
        active INTEGER DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        last_login TEXT
    );
    """)
    _add_cols(conn, "audit_log", [("actor", "TEXT DEFAULT ''")])


def _m9_ai(conn):
    _add_cols(conn, "leads", [("ai_fit", "INTEGER"), ("ai_reason", "TEXT"), ("ai_reviewed_at", "TEXT")])


MIGRATIONS = {2: _m2_indexes, 3: _m3_provenance, 4: _m4_backfill, 5: _m5_ops, 6: _m6_campaigns, 7: _m7_industry,
              8: _m8_users, 9: _m9_ai}


def _migrate(conn):
    """Ad-hoc column adds (legacy DBs) then versioned migrations."""
    _add_missing_columns(conn)
    done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
    for version in sorted(MIGRATIONS):
        if version not in done:
            MIGRATIONS[version](conn)
            conn.execute("INSERT INTO schema_migrations(version) VALUES (?)", (version,))


def upsert_lead(row: dict) -> int:
    """Insert a new lead or update an existing one (matched by place_id),
    preserving call/email status and do-not-contact flags on repeat scrapes.
    Returns the lead's row id."""
    with connect() as conn:
        existing = conn.execute(
            "SELECT id FROM leads WHERE place_id = ?", (row["place_id"],)
        ).fetchone()

        if existing:
            conn.execute(
                """
                UPDATE leads SET
                    business_name = ?, category = ?, locality = ?, region = ?, country = ?,
                    address = ?,
                    phone = COALESCE(NULLIF(?, ''), phone),
                    website = COALESCE(NULLIF(?, ''), website),
                    email = COALESCE(NULLIF(email, ''), ?),
                    rating = COALESCE(?, rating), reviews = COALESCE(?, reviews),
                    business_status = ?, maps_url = ?,
                    lead_score = ?, qualification = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    row["business_name"], row["category"], row["locality"],
                    row.get("region", ""), row.get("country", ""), row["address"],
                    row["phone"], row["website"], row.get("email", ""),
                    row["rating"], row["reviews"], row["business_status"], row["maps_url"],
                    row["lead_score"], row["qualification"],
                    existing["id"],
                ),
            )
            return existing["id"]

        cur = conn.execute(
            """
            INSERT INTO leads (
                place_id, business_name, category, locality, region, country, address,
                phone, website, email, rating, reviews, business_status,
                maps_url, lead_score, qualification, source, batch_id, campaign_id, industry
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["place_id"], row["business_name"], row["category"], row["locality"],
                row.get("region", ""), row.get("country", ""),
                row["address"], row["phone"], row["website"], row.get("email", ""),
                row["rating"], row["reviews"], row["business_status"], row["maps_url"],
                row["lead_score"], row["qualification"], row.get("source", "google_maps"),
                row.get("batch_id", ""), row.get("campaign_id") or 1, row.get("industry", ""),
            ),
        )
        return cur.lastrowid


def get_lead_by_place_id(place_id: str):
    with connect() as conn:
        return conn.execute("SELECT * FROM leads WHERE place_id = ?", (place_id,)).fetchone()


def set_ai_review(lead_id: int, fit: int, reason: str, score: int, qualification: str, industry: str = None):
    """Store the AI's fit rating; `score`/`qualification` are the final values including the fit bonus."""
    with connect() as conn:
        conn.execute(
            "UPDATE leads SET ai_fit=?, ai_reason=?, ai_reviewed_at=CURRENT_TIMESTAMP, lead_score=?, qualification=?, "
            "industry=COALESCE(?, industry), updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (fit, reason, score, qualification, industry, lead_id))


def get_lead_by_id(lead_id: int):
    with connect() as conn:
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        return dict(row) if row else None


def set_ai_pitch(lead_id: int, pitch: str):
    with connect() as conn:
        conn.execute(
            "UPDATE leads SET ai_pitch = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (pitch, lead_id),
        )


def set_email(lead_id: int, email: str):
    with connect() as conn:
        conn.execute(
            "UPDATE leads SET email = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (email, lead_id),
        )


def set_do_not_contact(lead_id: int, reason: str = ""):
    with connect() as conn:
        conn.execute(
            "UPDATE leads SET do_not_contact = 1, do_not_contact_reason = ?, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (reason, lead_id),
        )


CALL_STATUSES = {"not_called", "called", "no_answer", "interested", "not_interested",
                 "callback", "converted", "wrong_number"}
EMAIL_STATUSES = {"not_sent", "sent", "replied", "bounced", "unsubscribed"}


def clear_do_not_contact(lead_id: int):
    with connect() as conn:
        conn.execute(
            "UPDATE leads SET do_not_contact = 0, do_not_contact_reason = NULL, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ?", (lead_id,))


def set_call_status(lead_id: int, status: str, notes: str = None):
    if status not in CALL_STATUSES:
        raise ValueError(f"invalid call_status {status!r}")
    with connect() as conn:
        conn.execute(
            "UPDATE leads SET call_status = ?, call_notes = COALESCE(?, call_notes), "
            "last_called_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (status, notes, lead_id),
        )


def set_email_status(lead_id: int, status: str):
    if status not in EMAIL_STATUSES:
        raise ValueError(f"invalid email_status {status!r}")
    with connect() as conn:
        conn.execute(
            "UPDATE leads SET email_status = ?, last_emailed_at = CURRENT_TIMESTAMP, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (status, lead_id),
        )


def find_lead_by_business_name(name_normalized: str):
    """Best-effort match for merging manual LinkedIn exports onto scraped leads."""
    with connect() as conn:
        first = name_normalized.split(" ")[0] if name_normalized else ""
        rows = conn.execute(
            "SELECT id, business_name FROM leads WHERE lower(business_name) LIKE ?",
            (f"%{first}%",)).fetchall()
        for r in rows:
            if _normalize(r["business_name"]) == name_normalized:
                return r["id"]
        return None


_JUNK_RE = re.compile(r"\b(pvt|ltd|llc|inc|limited|private|co)\b\.?", re.I)


def _normalize(name: str) -> str:
    if not name:
        return ""
    n = _JUNK_RE.sub(" ", name.lower())
    n = re.sub(r"[^\w\s]", " ", n)
    return " ".join(n.split())


def create_batch(batch_id: str, label: str, sources: str, categories_summary: str,
                  locations_summary: str, output_dir: str):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO batches (batch_id, label, sources, categories_summary, locations_summary, output_dir)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (batch_id, label, sources, categories_summary, locations_summary, output_dir),
        )


def set_batch_lead_count(batch_id: str, count: int):
    with connect() as conn:
        conn.execute("UPDATE batches SET lead_count = ? WHERE batch_id = ?", (count, batch_id))


def get_batches():
    """Most recent run first."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM batches ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]


def add_contact(lead_id, first_name, last_name, title, email, phone, linkedin_url, source):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO contacts (lead_id, first_name, last_name, title, email, phone, linkedin_url, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (lead_id, first_name, last_name, title, email, phone, linkedin_url, source),
        )


def export_rows(callable_only: bool = False, emailable_only: bool = False,
                 include_do_not_contact: bool = False, country: str = None, batch_ids: list = None,
                 campaign_id: int = None):
    """Return leads. Excludes do_not_contact unless include_do_not_contact=True
    (the dashboard wants to see everyone including opt-outs; file exports for
    actually calling/emailing should never include them). Filter by country
    since cold-calling/emailing compliance rules differ (see README).
    Filter by batch_ids (a list) to merge specific runs together on export -
    omit for "every run combined", which is the historical default behavior."""
    query = "SELECT * FROM leads"
    conditions = []
    params = []
    if not include_do_not_contact:
        conditions.append("do_not_contact = 0")
        conditions.append(
            "NOT (lower(COALESCE(email,'')) IN (SELECT value FROM suppression WHERE kind='email') "
            "OR COALESCE(domain,'') IN (SELECT value FROM suppression WHERE kind='domain') "
            "OR COALESCE(phone_norm,'') IN (SELECT value FROM suppression WHERE kind='phone'))")
    if callable_only:
        conditions.append("phone IS NOT NULL AND phone != ''")
    if emailable_only:
        conditions.append("email IS NOT NULL AND email != ''")
    if country:
        conditions.append("country = ?")
        params.append(country)
    if batch_ids:
        conditions.append(f"batch_id IN ({','.join('?' * len(batch_ids))})")
        params.extend(batch_ids)
    if campaign_id:
        conditions.append("campaign_id = ?")
        params.append(campaign_id)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY lead_score DESC"
    with connect() as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


def merge_lead(lead_id: int, row: dict):
    """Cross-source merge: only fill fields the existing lead is missing."""
    with connect() as conn:
        conn.execute(
            """
            UPDATE leads SET
                phone = COALESCE(NULLIF(phone, ''), NULLIF(?, '')),
                website = COALESCE(NULLIF(website, ''), NULLIF(?, '')),
                email = COALESCE(NULLIF(email, ''), NULLIF(?, '')),
                address = COALESCE(NULLIF(address, ''), NULLIF(?, '')),
                rating = COALESCE(rating, ?), reviews = COALESCE(reviews, ?),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (row.get("phone", ""), row.get("website", ""), row.get("email", ""), row.get("address", ""),
             row.get("rating"), row.get("reviews"), lead_id))


def set_derived(lead_id: int, domain: str, phone_norm: str, email_verified: str = None,
                site_alive: int = None, enrich_status: str = None):
    with connect() as conn:
        conn.execute(
            "UPDATE leads SET domain=?, phone_norm=?, "
            "email_verified=COALESCE(?, email_verified), site_alive=COALESCE(?, site_alive), "
            "enrich_status=COALESCE(?, enrich_status), verified_at=CURRENT_TIMESTAMP WHERE id=?",
            (domain, phone_norm, email_verified, site_alive, enrich_status, lead_id))


SORTABLE = {"ai_fit", "industry", "lead_score", "business_name", "category", "locality", "created_at", "rating",
            "reviews", "source", "call_status", "updated_at"}


def query_leads(page: int = 1, limit: int = 50, q: str = "", source: str = "", qualification: str = "",
                min_score: int = None, country: str = "", include_do_not_contact: bool = True,
                campaign_id: int = None, batch_id: str = "", call_status: str = "",
                sort: str = "lead_score", direction: str = "desc", has_email: bool = False,
                has_phone: bool = False, industry: str = ""):
    """Paginated/filterable lead listing -> (rows, total)."""
    cond, params = [], []
    if q:
        cond.append("(business_name LIKE ? OR email LIKE ? OR domain LIKE ? OR phone LIKE ?)")
        params += [f"%{q}%"] * 4
    if source:
        cond.append("source = ?"); params.append(source)
    if qualification:
        cond.append("qualification = ?"); params.append(qualification)
    if min_score is not None:
        cond.append("lead_score >= ?"); params.append(min_score)
    if country:
        cond.append("country = ?"); params.append(country)
    if not include_do_not_contact:
        cond.append("do_not_contact = 0")
    if campaign_id:
        cond.append("campaign_id = ?"); params.append(campaign_id)
    if batch_id:
        cond.append("batch_id = ?"); params.append(batch_id)
    if call_status:
        cond.append("call_status = ?"); params.append(call_status)
    if industry:
        cond.append("industry = ?"); params.append(industry)
    if has_email:
        cond.append("COALESCE(email,'') != ''")
    if has_phone:
        cond.append("COALESCE(phone,'') != ''")
    where = (" WHERE " + " AND ".join(cond)) if cond else ""
    sort_col = sort if sort in SORTABLE else "lead_score"
    order = f"{sort_col} {'ASC' if str(direction).lower() == 'asc' else 'DESC'}, id"
    limit = max(1, min(int(limit), 500))
    offset = (max(1, int(page)) - 1) * limit
    with connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) c FROM leads{where}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM leads{where} ORDER BY {order} LIMIT ? OFFSET ?",
            params + [limit, offset]).fetchall()
    return [dict(r) for r in rows], total


# --- suppression / GDPR ---
def add_suppression(kind: str, value: str, reason: str = "") -> bool:
    value = (value or "").strip().lower()
    if not value:
        return False
    with connect() as conn:
        cur = conn.execute("INSERT OR IGNORE INTO suppression(kind,value,reason) VALUES (?,?,?)",
                           (kind, value, reason))
        return cur.rowcount > 0


def audit(action: str, detail: str = "", actor: str = None):
    """Append to the audit trail. The signed-in user is picked up automatically inside a request."""
    if actor is None:
        try:
            from flask import g, has_request_context
            actor = (g.get("user") or {}).get("email", "") if has_request_context() else ""
        except Exception:
            actor = ""
    with connect() as conn:
        conn.execute("INSERT INTO audit_log(action, detail, actor) VALUES (?,?,?)", (action, detail, actor or ""))


def gdpr_delete(email: str = "", domain: str = "") -> int:
    """Erase all stored data for an email and/or domain, keep a suppression entry (so it isn't re-scraped)."""
    email, domain = (email or "").strip().lower(), (domain or "").strip().lower()
    with connect() as conn:
        ids = []
        if email:
            ids += [r["id"] for r in conn.execute("SELECT id FROM leads WHERE lower(email)=?", (email,))]
            ids += [r["lead_id"] for r in conn.execute("SELECT lead_id FROM contacts WHERE lower(email)=?", (email,))]
        if domain:
            ids += [r["id"] for r in conn.execute("SELECT id FROM leads WHERE domain=?", (domain,))]
        ids = sorted({i for i in ids if i})
        for i in ids:
            for t in ("contacts", "lead_sources", "exports_log"):
                conn.execute(f"DELETE FROM {t} WHERE lead_id=?", (i,))
            conn.execute("DELETE FROM leads WHERE id=?", (i,))
    if email:
        add_suppression("email", email, "gdpr_erasure")
    if domain:
        add_suppression("domain", domain, "gdpr_erasure")
    audit("gdpr_delete", f"email={'set' if email else ''} domain={domain} leads_deleted={len(ids)}")
    return len(ids)
