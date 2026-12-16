"""
Merge a manually-exported LinkedIn/Sales Navigator CSV into leads.db.

We do NOT automate LinkedIn scraping (violates their ToS, risk of account
ban/legal action - see hiQ v. LinkedIn and LinkedIn's active enforcement).
Instead: export your Sales Navigator search results manually (or via
LinkedIn's own data export), then run this to attach decision-maker
contacts to businesses already found by the Google Maps scraper.

Expected CSV columns (case-insensitive, extra columns ignored):
    first_name, last_name, title, company, linkedin_url, email, phone

Usage (run from the project root):
    python3 tools/linkedin_import.py contacts.csv
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.contacts_import import import_contacts_csv


def main(csv_path: str):
    with open(csv_path, encoding="utf-8-sig") as f:
        r = import_contacts_csv(f.read())
    print(f"Imported {r['rows']} contacts: {r['matched']} matched to existing leads, "
          f"{r['new_leads']} added as new standalone leads, {r['skipped_existing']} already stored.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python3 tools/linkedin_import.py <path_to_exported_contacts.csv>")
    main(sys.argv[1])
