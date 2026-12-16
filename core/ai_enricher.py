"""
Optional local AI enrichment via Ollama - free, runs on your machine, no
API key and no per-call cost. Generates a short, personalized cold
call/email opener per lead using what the scraper already knows about the
business (name, category, whether it has a website, reviews).

Requires Ollama running locally with a model pulled:
    ollama serve
    ollama pull llama3.1
"""

import logging

import requests

from core import config

SYSTEM_PROMPT = (
    "You write short, natural-sounding openers for cold calls and cold "
    "emails from a software agency that sells CRM setup, websites, AI "
    "services, and business automation to small/local businesses. "
    "Write 2-3 sentences, no greeting, no sign-off, no markdown - just the "
    "opener itself. Reference something specific and true about the "
    "business (its name, category, or an obvious gap like having no "
    "website) rather than generic flattery. Keep it conversational, not "
    "salesy."
)


def is_available() -> bool:
    """Whether Ollama is reachable right now - used to show a status
    indicator in the dashboard rather than failing silently per-lead."""
    try:
        r = requests.get(f"{config.OLLAMA_BASE_URL}/api/tags", timeout=3)
        return r.status_code == 200
    except requests.RequestException:
        return False


def _lead_facts(lead: dict) -> str:
    facts = [
        f"Business name: {lead.get('business_name', '')}",
        f"Category: {lead.get('category', '')}",
    ]
    if lead.get("locality") or lead.get("country"):
        facts.append(f"Location: {lead.get('locality', '')}, {lead.get('country', '')}")
    facts.append("Has a website: " + ("yes" if lead.get("website") else "no"))
    if lead.get("reviews") is not None:
        facts.append(f"Google reviews: {lead.get('reviews')} (rating {lead.get('rating', 'n/a')})")
    return "\n".join(facts)


def generate_pitch(lead: dict, system_prompt: str = "") -> str:
    """Return a personalized opener for this lead, or '' on any failure
    (Ollama not running, model not pulled, request error) - this is a
    nice-to-have enrichment step and should never raise or block the
    scrape/dashboard."""
    prompt = f"Business details:\n{_lead_facts(lead)}\n\nWrite the opener."

    try:
        r = requests.post(
            f"{config.OLLAMA_BASE_URL}/api/generate",
            json={
                "model": config.OLLAMA_MODEL,
                "system": system_prompt or SYSTEM_PROMPT,
                "prompt": prompt,
                "stream": False,
            },
            timeout=config.OLLAMA_TIMEOUT_SECONDS,
        )
        r.raise_for_status()
        return r.json().get("response", "").strip()
    except requests.RequestException as e:
        logging.warning(f"Ollama pitch generation failed: {e}")
        return ""


# ---------------------------------------------------------------------------
# Structured tasks (JSON out): keyword ideas, page extraction, selector help.
# All local via Ollama; every function returns None/[] on failure and never raises.
# ---------------------------------------------------------------------------
import json as _json
import os as _os

_PREFERRED_EXTRACT = ("qwen2.5:7b-instruct", "qwen2.5:14b-instruct", "qwen2.5", "llama3.1", "llama3.2")   # 7B first: ~2x faster, plenty for JSON tasks


def installed_models() -> list:
    try:
        r = requests.get(f"{config.OLLAMA_BASE_URL}/api/tags", timeout=3)
        return [m["name"] for m in r.json().get("models", [])]
    except (requests.RequestException, ValueError):
        return []


def pick_model(task: str = "extract") -> str:
    """OLLAMA_EXTRACT_MODEL wins; else the best installed instruct model; else OLLAMA_MODEL."""
    explicit = _os.environ.get("OLLAMA_EXTRACT_MODEL")
    if explicit:
        return explicit
    have = installed_models()
    for pref in _PREFERRED_EXTRACT:
        for name in have:
            if name == pref or name.startswith(pref + ":") or name.startswith(pref):
                return name
    return config.OLLAMA_MODEL


def chat_json(system: str, prompt: str, model: str = "", timeout: int = 180):
    """Ask Ollama for a JSON object. Returns the parsed object or None."""
    try:
        r = requests.post(f"{config.OLLAMA_BASE_URL}/api/generate", json={
            "model": model or pick_model(), "system": system, "prompt": prompt, "stream": False,
            "format": "json", "options": {"temperature": 0.1}}, timeout=timeout)
        r.raise_for_status()
        return _json.loads(r.json().get("response", "") or "null")
    except (requests.RequestException, ValueError) as e:
        logging.warning("Ollama JSON call failed: %s", e)
        return None


def suggest_keywords(campaign_name: str, goal: str, existing: list, n: int = 12) -> list:
    """Business types to search for, given what the campaign is about."""
    out = chat_json(
        "You help a sales team find business types to search on Google Maps / directories. "
        'Reply as JSON: {"keywords": ["...", ...]}. Short, concrete business types a map search would match '
        "(e.g. \"gift shop\", \"dental clinic\"), 1-4 words each, no duplicates, no explanations.",
        f"Campaign: {campaign_name}\nGoal: {goal or 'not stated'}\nAlready have: {', '.join(existing) or 'nothing'}\n"
        f"Suggest {n} NEW business types to search that fit this campaign.")
    have = {e.lower() for e in existing}
    res = []
    for k in (out or {}).get("keywords", []) if isinstance(out, dict) else []:
        k = str(k).strip()
        if k and k.lower() not in have and k.lower() not in {x.lower() for x in res} and len(k) <= 60:
            res.append(k)
    return res[:n]


def extract_businesses(page_text: str, url: str = "") -> list:
    """Pull business listings out of plain page text. Output is only a *candidate*; callers must
    verify each field against the source text (see web_source._verify_ai)."""
    out = chat_json(
        "You extract business listings from web page text. Reply as JSON: "
        '{"businesses": [{"name": "", "phone": "", "email": "", "website": "", "address": "", "description": ""}]}. '
        "Include ONLY businesses/suppliers/companies that are actually listed on the page, each once. "
        "Copy phone numbers, emails, websites and addresses EXACTLY as written; use an empty string when a field "
        "is not on the page. Never invent or guess values. Do not include the page's own navigation, ads or the "
        "directory site itself.",
        f"Page URL: {url}\n\nPAGE TEXT:\n{page_text}")
    items = (out or {}).get("businesses", []) if isinstance(out, dict) else []
    return [i for i in items if isinstance(i, dict)]


def suggest_selectors(html_sample: str, url: str = ""):
    """Ask for CSS selectors describing one listing card; caller validates them against the DOM."""
    out = chat_json(
        "You write CSS selectors for scraping a directory/listing page. Reply as JSON with these keys: "
        '{"item": "selector matching ONE listing card (repeated)", "name": "selector inside the card", '
        '"phone": "", "website": "selector@href for the business website link", "address": "", "email": "", '
        '"next": "selector@href for the next-page link, or empty"}. '
        "Selectors inside the card are relative to the card. Use stable class names, not nth-child. "
        "Use an empty string for fields the page does not show.",
        f"Page URL: {url}\n\nHTML (trimmed):\n{html_sample}")
    return out if isinstance(out, dict) and out.get("item") else None


def review_leads(campaign: dict, leads: list, industry_keys: list) -> dict:
    """Rate how well each lead fits the campaign AND (when asked) fix its industry, in ONE call.
    leads: [{id, name, category, city, has_website, rating, reviews, description, fix_industry}].
    Returns {lead_id: {"fit": 0-100, "reason": str, "industry": key|None}}; missing ids = model skipped them."""
    lines = []
    for ld in leads:
        lines.append(f"{ld['id']} | {ld['name']} | {ld.get('category') or '-'} | {ld.get('city') or '-'} | "
                     f"website: {'yes' if ld.get('has_website') else 'no'} | rating: {ld.get('rating') or '-'} "
                     f"({ld.get('reviews') or 0} reviews) | {str(ld.get('description') or '')[:120]}")
    out = chat_json(
        "You qualify sales leads for a campaign. For each business, judge how likely it is to be a GOOD target "
        "for the campaign goal. Use only the facts given; when facts are thin, stay between 40 and 60. "
        'Reply as JSON: {"results": [{"id": <number>, "fit": <0-100>, "reason": "<max 12 words>", '
        '"industry": "<one key from the list, or empty>"}]}. '
        f"Allowed industry keys: {', '.join(industry_keys)}. Give an industry for every lead.",
        f"Campaign: {campaign.get('name')}\nGoal: {campaign.get('goal') or 'find good customers'}\n"
        f"Target industry: {campaign.get('industry') or 'mixed'}\n\nLeads (id | name | category | city | ...):\n" + "\n".join(lines))
    res = {}
    for r in (out or {}).get("results", []) if isinstance(out, dict) else []:
        try:
            lid = int(r["id"])
            fit = max(0, min(100, int(round(float(r["fit"])))))
        except (KeyError, TypeError, ValueError):
            continue
        ind = str(r.get("industry") or "").strip().lower()
        res[lid] = {"fit": fit, "reason": str(r.get("reason") or "").strip()[:140],
                    "industry": ind if ind in industry_keys else None}
    return res


def plan_places(campaign: dict, country: str, cities: list, keywords: list, n: int = 15) -> dict:
    """Pick the best cities (from `cities`, a closed list) and extra keywords for a campaign goal."""
    out = chat_json(
        "You plan where a sales team should prospect first. Choose ONLY from the provided city list (copy names "
        'exactly). Reply as JSON: {"cities": [{"city": "", "reason": "<max 10 words>"}], "keywords": ["..."]}. '
        "Prefer cities with many businesses of the target type. Order best first. keywords = up to 5 extra business "
        "types worth searching (short, 1-4 words) that are not already in the list given.",
        f"Campaign: {campaign.get('name')}\nGoal: {campaign.get('goal') or 'not stated'}\n"
        f"Target industry: {campaign.get('industry') or 'mixed'}\nCountry: {country}\n"
        f"Business types already chosen: {', '.join(keywords) or 'none'}\n"
        f"City list: {', '.join(cities)}\n\nPick the best {n} cities.")
    known = {c.lower(): c for c in cities}
    picked, seen = [], set()
    for c in (out or {}).get("cities", []) if isinstance(out, dict) else []:
        name = known.get(str((c or {}).get("city", "")).strip().lower()) if isinstance(c, dict) else None
        if name and name not in seen:
            seen.add(name)
            picked.append({"city": name, "reason": str(c.get("reason") or "")[:100]})
    have = {k.lower() for k in keywords}
    kws = [str(k).strip() for k in (out or {}).get("keywords", []) if isinstance(out, dict) and str(k).strip()
           and str(k).strip().lower() not in have][:5]
    return {"cities": picked[:n], "keywords": kws}
