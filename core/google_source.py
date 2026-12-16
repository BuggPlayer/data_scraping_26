"""Google Places (legacy Text Search + Details), extracted from the old monolithic scraper."""

import logging
import time

import requests

from core import config, usage_tracker


class GoogleError(RuntimeError):
    pass


def search(session, api_key: str, keyword: str, location_query: str, limit: int = None) -> list:
    """Text Search with pagination. Returns [{place_id, name, types}]. Raises GoogleError on key/quota problems."""
    out = []
    params = {"query": f"{keyword} in {location_query}", "key": api_key}
    while True:
        r = session.get(config.GOOGLE_PLACES_SEARCH_URL, params=params, timeout=config.PLACE_REQUEST_TIMEOUT_SECONDS)
        usage_tracker.record_text_search_calls(1)
        r.raise_for_status()
        data = r.json()
        status = data.get("status", "OK")
        if status in ("OVER_QUERY_LIMIT", "REQUEST_DENIED"):
            raise GoogleError(f"Google Places {status}: {data.get('error_message', '')}")
        if status not in ("OK", "ZERO_RESULTS"):
            logging.warning("Google text search %s for %r", status, params.get("query"))
            break
        for p in data.get("results", []):
            out.append({"place_id": p["place_id"], "name": p["name"], "types": p.get("types", [])})
            if limit and len(out) >= limit:
                return out
        token = data.get("next_page_token")
        if not token:
            break
        time.sleep(config.NEXT_PAGE_TOKEN_DELAY_SECONDS)
        params = {"pagetoken": token, "key": api_key}
    return out


def details(session, api_key: str, place_id: str) -> dict:
    """Place Details result dict, or {} on failure. Raises GoogleError on key/quota problems."""
    try:
        r = session.get(config.GOOGLE_PLACES_DETAIL_URL, params={
            "place_id": place_id, "fields": ",".join(config.PLACE_DETAIL_FIELDS), "key": api_key,
        }, timeout=config.PLACE_REQUEST_TIMEOUT_SECONDS)
        usage_tracker.record_details_calls(1)
        r.raise_for_status()
        payload = r.json()
    except requests.RequestException as e:
        logging.error("Place details failed for %s: %s", place_id, e)
        return {}
    if payload.get("status") in ("OVER_QUERY_LIMIT", "REQUEST_DENIED"):
        raise GoogleError(f"Google Places {payload['status']}: {payload.get('error_message', '')}")
    return payload.get("result", {}) if payload.get("status") == "OK" else {}


def locality_of(result: dict) -> str:
    for wanted in ("sublocality_level_1", "sublocality", "neighborhood", "locality"):
        for comp in result.get("address_components", []):
            if wanted in comp.get("types", []):
                return comp.get("short_name", "")
    return ""
