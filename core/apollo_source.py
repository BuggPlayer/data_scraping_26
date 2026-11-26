"""Apollo.io decision-maker enrichment -> contacts table.

NOTE: written against Apollo's public REST docs (people api_search + X-Api-Key header) and
covered by mocked tests only; verify field names against your Apollo plan before relying on it.
Credits are tracked in data/api_usage.json (apollo_calls) so runs can be capped.
"""

import logging
import os

import requests

from core import db, usage_tracker

log = logging.getLogger(__name__)
SEARCH_URL = "https://api.apollo.io/api/v1/mixed_people/api_search"
DEFAULT_TITLES = ["owner", "founder", "ceo", "managing director", "director", "partner"]
MAX_CALLS_PER_RUN = int(os.environ.get("APOLLO_MAX_CALLS_PER_RUN", "50"))


def search_people(domain: str, titles=None, key: str = None, per_page: int = 3) -> list:
    key = key or os.environ.get("APOLLO_API_KEY", "")
    if not key:
        raise ValueError("APOLLO_API_KEY not configured")
    r = requests.post(SEARCH_URL, headers={"X-Api-Key": key, "Content-Type": "application/json"},
                      json={"q_organization_domains_list": [domain], "person_titles": titles or DEFAULT_TITLES,
                            "per_page": per_page}, timeout=20)
    usage_tracker.record_custom("apollo_calls", 1)
    if r.status_code == 429:
        raise RuntimeError("Apollo rate limit / credits exhausted")
    r.raise_for_status()
    return r.json().get("people", [])


def enrich_leads(limit: int = None, on_progress=None, check_cancel=None) -> int:
    """Add decision-maker contacts for leads that have a domain but no contacts yet."""
    limit = min(limit or MAX_CALLS_PER_RUN, MAX_CALLS_PER_RUN)
    with db.connect() as conn:
        leads = conn.execute(
            "SELECT id, domain FROM leads WHERE COALESCE(domain,'')!='' AND do_not_contact=0 "
            "AND id NOT IN (SELECT lead_id FROM contacts WHERE source='apollo') "
            "AND domain NOT IN (SELECT value FROM suppression WHERE kind='domain') "
            "ORDER BY lead_score DESC LIMIT ?", (limit,)).fetchall()
    added = 0
    for n, l in enumerate(leads):
        if check_cancel:
            check_cancel()
        try:
            people = search_people(l["domain"])
        except (requests.RequestException, RuntimeError) as e:
            log.warning("apollo failed for %s: %s", l["domain"], e)
            if isinstance(e, RuntimeError):
                break
            continue
        for p in people:
            db.add_contact(l["id"], p.get("first_name", ""), p.get("last_name", "") or p.get("last_name_obfuscated", ""),
                           p.get("title", ""), p.get("email", "") or "", "",
                           p.get("linkedin_url", "") or "", "apollo")
            added += 1
        if on_progress:
            on_progress(int((n + 1) / len(leads) * 100), f"Apollo: {n + 1}/{len(leads)} companies")
    return added
