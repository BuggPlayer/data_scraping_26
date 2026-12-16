"""Cross-source dedup. A new row is matched to an existing lead by, in order:
canonical domain (non-social), E.164 phone, then fuzzy name within the same city.
Matches are merged (provenance kept in lead_sources) instead of inserting duplicates."""

import difflib

from core import db
from core.normalize import normalize_name

FUZZY_THRESHOLD = 0.92


def _sim(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, normalize_name(a), normalize_name(b)).ratio()


def _plausible(row, name: str, locality: str, strong: bool = False) -> bool:
    """A shared domain/phone only counts as the same business if it's the same place.
    Chains/branches share a website or call centre but are separate leads, so when both
    localities are known and differ we only merge on a *phone* match (strong=True) with
    a similar name. Biased toward leaving a duplicate over wrongly merging two branches."""
    row_loc = (row["locality"] or "").lower()
    if row_loc and locality and row_loc != locality.lower():
        return strong and _sim(row["business_name"], name) >= 0.8
    return (not row_loc or not locality or row_loc == locality.lower()) and \
        (bool(locality) and row_loc == locality.lower() or _sim(row["business_name"], name) >= 0.6)


def find_match(domain: str, phone_norm: str, name: str, locality: str, social_domains=()) -> int:
    """Return an existing lead id or 0."""
    return find_match_ex(domain, phone_norm, name, locality, social_domains)[0]


def find_match_ex(domain: str, phone_norm: str, name: str, locality: str, social_domains=()):
    """Return (existing lead id or 0, reason) where reason is 'same website', 'same phone' or 'similar name'."""
    with db.connect() as conn:
        if domain and domain not in social_domains:
            for r in conn.execute("SELECT id, business_name, locality FROM leads WHERE domain = ?", (domain,)):
                if _plausible(r, name, locality):
                    return r["id"], "same website"
        if phone_norm:
            for r in conn.execute("SELECT id, business_name, locality FROM leads WHERE phone_norm = ?", (phone_norm,)):
                if _plausible(r, name, locality, strong=True):
                    return r["id"], "same phone"
        norm = normalize_name(name)
        if not norm or not locality:
            return 0, ""
        cands = conn.execute(
            "SELECT id, business_name FROM leads WHERE lower(locality) = lower(?)", (locality,)).fetchall()
        best, best_id = 0.0, 0
        for c in cands:
            ratio = _sim(name, c["business_name"])
            if ratio > best:
                best, best_id = ratio, c["id"]
        return (best_id, "similar name") if best >= FUZZY_THRESHOLD else (0, "")


def record_source(lead_id: int, source: str, source_id: str, raw: str = ""):
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO lead_sources(lead_id, source, source_id, raw_json) VALUES (?,?,?,?) "
            "ON CONFLICT(source, source_id) DO UPDATE SET last_seen=CURRENT_TIMESTAMP, lead_id=excluded.lead_id",
            (lead_id, source, source_id, raw[:20000]))
