"""Import contacts you exported yourself (LinkedIn Sales Navigator, any CSV).
No LinkedIn scraping: this only reads a file you provide."""

import csv
import io

from core import db

REQUIRED = {"first_name", "last_name", "company"}


def _clean(v) -> str:
    v = (v or "").strip()
    return "" if v.lower() in ("nan", "none", "null") else v


def import_contacts_csv(text: str, campaign_id: int = 1) -> dict:
    """Match each contact to an existing lead by company name (else add a standalone lead),
    skipping contacts already stored. Returns counts."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    if not reader.fieldnames:
        raise ValueError("The file is empty")
    cols = {c.strip().lower().replace(" ", "_"): c for c in reader.fieldnames}
    missing = REQUIRED - set(cols)
    if missing:
        raise ValueError("CSV is missing columns: " + ", ".join(sorted(missing)) +
                         ". Expected: first_name, last_name, title, company, linkedin_url, email, phone")
    def get(row, k):
        return _clean(row.get(cols.get(k, ""), ""))

    out = {"rows": 0, "matched": 0, "new_leads": 0, "skipped_existing": 0, "skipped_blank": 0}
    db.init_db()
    for row in reader:
        company = get(row, "company")
        if not company:
            out["skipped_blank"] += 1
            continue
        out["rows"] += 1
        first, last = get(row, "first_name"), get(row, "last_name")
        email, phone, url = get(row, "email").lower(), get(row, "phone"), get(row, "linkedin_url")
        lead_id = db.find_lead_by_business_name(db._normalize(company))
        if lead_id is None:
            lead_id = db.upsert_lead({
                "place_id": f"linkedin:{company.lower()}:{first.lower()}:{last.lower()}",
                "business_name": company, "category": "", "locality": "", "address": "", "phone": phone,
                "website": "", "email": email, "rating": None, "reviews": None, "business_status": "",
                "maps_url": "", "lead_score": 0, "qualification": "Cold", "source": "linkedin_manual",
                "campaign_id": campaign_id})
            out["new_leads"] += 1
        else:
            out["matched"] += 1
        with db.connect() as conn:
            dup = conn.execute(
                "SELECT 1 FROM contacts WHERE lead_id=? AND (("
                "COALESCE(?,'')!='' AND linkedin_url=?) OR (COALESCE(?,'')!='' AND lower(email)=?) OR "
                "(lower(first_name)=lower(?) AND lower(last_name)=lower(?)))",
                (lead_id, url, url, email, email, first, last)).fetchone()
        if dup:
            out["skipped_existing"] += 1
            continue
        db.add_contact(lead_id, first, last, get(row, "title"), email, phone, url, "linkedin_manual")
    return out
