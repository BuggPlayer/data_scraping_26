"""Single entry point every source uses to persist a lead:
validate -> normalise -> verify -> cross-source dedup/merge -> provenance."""

import json
import logging
import os

from core import config, db, dedup
from core.normalize import canonical_domain, clean_email, normalize_phone
from core.schema import validate_lead
from core.verify import site_alive, verify_email

log = logging.getLogger(__name__)
VERIFY_SITES = os.environ.get("VERIFY_SITES", "0") == "1"
VERIFY_EMAIL_DNS = os.environ.get("VERIFY_EMAIL_DNS", "1") == "1"


def ingest_lead(row: dict, raw: dict = None, enrich_failed: bool = False):
    """Returns (lead_id, action) where action in inserted|updated|merged|rejected."""
    lead, err = validate_lead(row)
    if lead is None:
        log.warning("rejected %r: %s", row.get("business_name"), err)
        return 0, "rejected"
    d = lead.model_dump()
    d["email"] = clean_email(d["email"])
    domain = canonical_domain(d["website"])
    phone_norm = normalize_phone(d["phone"], d["country"])
    social = tuple(config.SOCIAL_MEDIA_DOMAINS)

    existing = db.get_lead_by_place_id(d["place_id"])
    if existing:
        lead_id, action = db.upsert_lead(d), "updated"
    else:
        match = dedup.find_match(domain, phone_norm, d["business_name"], d["locality"], social)
        if match:
            db.merge_lead(match, d)
            lead_id, action = match, "merged"
        else:
            lead_id, action = db.upsert_lead(d), "inserted"

    ev = verify_email(d["email"], VERIFY_EMAIL_DNS) if d["email"] else None
    alive = None
    if VERIFY_SITES and d["website"]:
        a = site_alive(d["website"])
        alive = None if a is None else int(a)
    db.set_derived(lead_id, domain, phone_norm, ev or None, alive,
                   "failed" if enrich_failed else "ok")
    dedup.record_source(lead_id, d["source"], d["place_id"], json.dumps(raw, default=str) if raw else "")
    return lead_id, action
