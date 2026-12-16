"""
Unified lead-gen tool: scrapes Google Places, enriches with an email guess
from each business's website, and stores everything in SQLite so re-runs
never duplicate or re-contact the same lead. Replaces the three near-
identical standalone scripts now archived under archive_legacy/ (amc_leads.py,
profixer_leads.py, lead_generator_all.py) with one configurable tool.

Run:
    cp .env.example .env   # add your Google Maps API key
    pip install -r requirements.txt
    python3 app.py
    open http://localhost:8000       # scrape leads
    open http://localhost:8000/leads # browse/call/email dashboard
"""

import io
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
import time
from datetime import datetime
from typing import Dict, List

import pandas as pd
import requests
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, send_file
from flask_cors import CORS

from core import ai_enricher, config, db, email_finder, indiamart_source, jobs, osm_source, usage_tracker
from core.logging_conf import setup_logging
from core.scoring import calculate_lead_score, qualify
from core.ingest import ingest_lead
from core.security import require_api_key
from core.categories import LEGACY_PRESETS, categories_for_groups
from core.locations import get_locations_by_selection

load_dotenv()
setup_logging()

app = Flask(__name__)
# Only explicitly configured origins get CORS; same-origin UI needs none.
if config.CORS_ORIGINS:
    CORS(app, origins=config.CORS_ORIGINS)
db.init_db()
jobs.init_jobs()

progress = jobs.progress  # persisted, dict-like (see core/jobs.py)

RUNS_DIR = os.path.join(db.DATA_DIR, "runs")
os.makedirs(RUNS_DIR, exist_ok=True)


def _make_batch_id(categories: List[str], locations: List[dict]) -> str:
    """One new directory per scrape run: data/runs/<batch_id>/, so each
    run's output stays separate on disk - merge multiple runs together
    later via the batch export endpoints, without losing that separation."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    hint = categories[0] if categories else (locations[0]["city"] if locations else "run")
    slug = re.sub(r"[^a-z0-9]+", "-", hint.lower()).strip("-")[:30]
    return f"{timestamp}_{slug}" if slug else timestamp


def extract_locality(result: dict) -> str:
    components = result.get("address_components", [])
    for wanted in ("sublocality_level_1", "sublocality", "neighborhood", "locality"):
        for comp in components:
            if wanted in comp.get("types", []):
                return comp.get("short_name", "")
    return ""


def _resolve_categories(data: dict) -> List[str]:
    seen = []
    for c in categories_for_groups(data.get("group_keys", [])):
        if c not in seen:
            seen.append(c)
    for c in LEGACY_PRESETS.get(data.get("legacy_preset", ""), []):
        if c not in seen:
            seen.append(c)
    for c in data.get("custom_categories", []):
        c = c.strip()
        if c and c not in seen:
            seen.append(c)
    return seen


def _resolve_locations(data: dict) -> List[dict]:
    locations = get_locations_by_selection(data.get("selected_cities", []))
    for loc in data.get("custom_locations", []):
        loc = loc.strip()
        if loc:
            locations.append({"city": loc, "region": "", "country": "", "query_string": loc})
    return locations


def _resolve_sources(data: dict) -> List[str]:
    # IndiaMART lives on its own dedicated page/flow (/indiamart) - it doesn't
    # fit the categories x cities grid the same way (product keyword search,
    # India-only, no per-city URL), so it's not a selectable source here.
    sources = [s for s in data.get("sources", ["google"]) if s in ("google", "osm")]
    return sources or ["google"]


def _resolve_max_leads(data: dict):
    """None means no per-run cap (still subject to MAX_QUERIES_PER_RUN)."""
    raw = data.get("max_leads")
    if raw in (None, "", 0, "0"):
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def scrape_leads(api_key: str, categories: List[str], locations: List[dict], amc_mode: bool,
                  find_emails: bool, sources: List[str], max_leads=None, batch_id: str = None):
    """max_leads caps each selected source independently - Google stops
    once it's found max_leads, and separately OpenStreetMap also stops once
    it's found max_leads (still bounded by MAX_QUERIES_PER_RUN on
    categories x locations, which is a separate politeness/safety cap on
    query volume, not a per-source lead-count cap)."""
    global progress
    progress.update(status="running", message="Searching...", percent=0)

    session = requests.Session()
    # Each item: place_id/name/category/types/region/country/city, plus either
    # needs_details=True (Google - still needs a Details call) or a fully
    # normalized result dict already in hand (OSM - already complete,
    # shaped like a Google Details response).
    all_items = []
    seen_ids = set()
    source_counts = {"google_maps": 0, "openstreetmap": 0}
    source_capped = {"google_maps": False, "openstreetmap": False}
    active_source_keys = [k for k, present in (("google_maps", "google" in sources), ("openstreetmap", "osm" in sources)) if present]
    query_pairs = [(cat, loc) for cat in categories for loc in locations]
    search_steps = len(query_pairs) * len(sources) or 1
    step = 0

    def add_item(item, source_key):
        is_new = item["place_id"] not in seen_ids
        if is_new:
            seen_ids.add(item["place_id"])
            all_items.append(item)
            source_counts[source_key] += 1
        if max_leads and source_counts[source_key] >= max_leads:
            source_capped[source_key] = True
        return is_new

    try:
        for category, loc in query_pairs:
            if max_leads and active_source_keys and all(source_capped[k] for k in active_source_keys):
                break

            if "google" in sources and not source_capped["google_maps"]:
                step += 1
                params = {"query": f"{category} in {loc['query_string']}", "key": api_key}
                while True:
                    r = session.get(config.GOOGLE_PLACES_SEARCH_URL, params=params,
                                     timeout=config.PLACE_REQUEST_TIMEOUT_SECONDS)
                    usage_tracker.record_text_search_calls(1)
                    r.raise_for_status()
                    data = r.json()
                    g_status = data.get("status", "OK")
                    if g_status in ("OVER_QUERY_LIMIT", "REQUEST_DENIED"):
                        # fatal for the whole run: bad/disabled key or quota exhausted
                        raise RuntimeError(f"Google Places {g_status}: {data.get('error_message', '')}")
                    if g_status not in ("OK", "ZERO_RESULTS"):
                        logging.warning("Google text search %s for %r", g_status, params.get("query"))
                        break
                    for p in data.get("results", []):
                        add_item({
                            "place_id": p["place_id"], "name": p["name"],
                            "category": category, "types": p.get("types", []),
                            "region": loc["region"], "country": loc["country"], "city": loc["city"],
                            "needs_details": True, "result": None, "source": "google_maps",
                        }, "google_maps")
                        if source_capped["google_maps"]:
                            break
                    if source_capped["google_maps"]:
                        break
                    next_token = data.get("next_page_token")
                    if not next_token:
                        break
                    time.sleep(config.NEXT_PAGE_TOKEN_DELAY_SECONDS)
                    params = {"pagetoken": next_token, "key": api_key}
                jobs.check_cancel()
                progress["percent"] = int((step / search_steps) * 40)
                progress["message"] = f"[Google] Searching '{category}' in {loc['query_string']}... ({source_counts['google_maps']} found)"

            if "osm" in sources and not source_capped["openstreetmap"]:
                step += 1
                osm_places = osm_source.search_places(category, loc)
                for p in osm_places:
                    add_item({
                        "place_id": p["place_id"], "name": p["name"],
                        "category": category, "types": [],
                        "region": loc["region"], "country": loc["country"], "city": loc["city"],
                        "needs_details": False, "result": p, "source": "openstreetmap",
                    }, "openstreetmap")
                    if source_capped["openstreetmap"]:
                        break
                progress["percent"] = int((step / search_steps) * 40)
                progress["message"] = f"[OpenStreetMap] Searching '{category}' in {loc['query_string']}... ({source_counts['openstreetmap']} found)"

        unique = list({item["place_id"]: item for item in all_items}.values())
        total = len(unique) or 1
        saved = 0

        def process(item):
            """Network-bound enrichment (Details + email crawl); runs in a worker thread."""
            enrich_failed = False
            if item["needs_details"]:
                try:
                    r = session.get(config.GOOGLE_PLACES_DETAIL_URL, params={
                        "place_id": item["place_id"], "fields": ",".join(config.PLACE_DETAIL_FIELDS), "key": api_key,
                    }, timeout=config.PLACE_REQUEST_TIMEOUT_SECONDS)
                    usage_tracker.record_details_calls(1)
                    r.raise_for_status()
                    payload = r.json()
                    if payload.get("status") in ("OVER_QUERY_LIMIT", "REQUEST_DENIED"):
                        raise RuntimeError(f"Google Places {payload['status']}: {payload.get('error_message', '')}")
                    result = payload.get("result", {}) if payload.get("status") == "OK" else {}
                    enrich_failed = not result
                except requests.RequestException as e:
                    logging.error(f"Place details failed for {item['name']}: {e}")
                    result, enrich_failed = {}, True
            else:
                result = item["result"]

            email = ""
            website = result.get("website", "")
            if find_emails and website:
                try:
                    email = email_finder.find_email(website)
                except Exception as e:
                    logging.warning(f"Email lookup failed for {website}: {e}")
            return item, result, email, enrich_failed

        saved = 0
        with ThreadPoolExecutor(max_workers=config.ENRICH_WORKERS) as pool:
            futures = [pool.submit(process, it) for it in unique]
            try:
                for fut in as_completed(futures):
                    jobs.check_cancel()
                    item, result, email, enrich_failed = fut.result()
                    biz_name = result.get("name", item["name"])
                    biz_types = result.get("types", item.get("types", []))
                    score = calculate_lead_score(result, biz_name, biz_types, amc_mode)
                    qualification = qualify(score)
                    if enrich_failed:
                        # a blank result would look like "no website, no phone" and inflate the score
                        score, qualification = 0, "Unverified"
                    ingest_lead({
                        "place_id": item["place_id"],
                        "business_name": biz_name,
                        "category": item.get("category", ""),
                        "locality": extract_locality(result) or item.get("city", ""),
                        "region": item.get("region", ""),
                        "country": item.get("country", ""),
                        "address": result.get("formatted_address", ""),
                        "phone": result.get("formatted_phone_number", ""),
                        "website": result.get("website", ""),
                        "email": email,
                        "rating": result.get("rating") or None,
                        "reviews": result.get("user_ratings_total") or None,
                        "business_status": result.get("business_status", ""),
                        "maps_url": result.get("url", ""),
                        "lead_score": score,
                        "qualification": qualification,
                        "source": item["source"],
                        "batch_id": batch_id or "",
                    }, raw=result, enrich_failed=enrich_failed)
                    saved += 1
                    progress["percent"] = 40 + int(saved / total * 60)
                    progress["message"] = f"Saved {saved}/{total}: {biz_name}"
            except BaseException:
                for f in futures:
                    f.cancel()   # stop queued work on cancel/fatal error
                raise

        if batch_id:
            _finalize_batch(batch_id)

        note = ""
        if osm_source.osm_source_errors:
            note = f" WARNING: {len(osm_source.osm_source_errors)} OSM search(es) failed (Overpass servers busy) - re-run later."
            osm_source.osm_source_errors.clear()
        progress.update(status="completed", percent=100, message=f"Done. {saved} leads processed, stored in data/leads.db{note}")

    except jobs.Cancelled:
        raise
    except Exception as e:
        logging.exception("scrape failed")
        progress.update(status="error", message=str(e))


def _finalize_batch(batch_id: str):
    """Writes this run's own snapshot export into data/runs/<batch_id>/ and
    records the final lead count - the 'new directory per scrape' this
    batch actually produced (leads found by an earlier run and merely
    re-touched this run don't count as newly discovered by it)."""
    rows = db.export_rows(include_do_not_contact=True, batch_ids=[batch_id])
    batch_dir = os.path.join(RUNS_DIR, batch_id)
    os.makedirs(batch_dir, exist_ok=True)
    df = pd.DataFrame(rows)
    df.to_excel(os.path.join(batch_dir, "leads.xlsx"), index=False)
    db.set_batch_lead_count(batch_id, len(rows))


def scrape_indiamart_leads(keywords: List[str], cities: List[str], find_emails: bool, batch_id: str):
    """IndiaMART's own dedicated scrape flow - product-keyword search,
    India-only, one Playwright page load per keyword (not per city, since
    there's no reliable per-city URL filter). Saves into the same shared
    leads.db as everything else, tagged source='indiamart'."""
    global progress
    progress.update(status="running", message="Searching...", percent=0)

    all_items = []
    seen_ids = set()
    total_steps = len(keywords) or 1

    try:
        from contextlib import ExitStack
        from core.browser_pool import BrowserSession
        stack = ExitStack()
        try:
            bsession = stack.enter_context(BrowserSession())   # one Chromium for the whole run
        except Exception as e:
            logging.error("Playwright unavailable: %s", e)
            bsession = None
        for i, keyword in enumerate(keywords):
            jobs.check_cancel()
            # A pasted URL makes an ugly "category" value in the dashboard -
            # store the slug (e.g. "wicker-chair") instead, while still
            # fetching from the exact URL the user gave.
            label = keyword
            if keyword.lower().startswith(("http://", "https://")):
                path_segment = keyword.rstrip("/").rsplit("/", 1)[-1]
                label = path_segment.replace(".html", "").replace("-", " ") or keyword

            progress["message"] = f"[IndiaMART] Loading suppliers for '{label}'..."
            raw = indiamart_source.fetch_category(keyword, session=bsession) if bsession else []
            matches = [r for r in raw if any(c.lower() in r["formatted_address"].lower() for c in cities)] if cities else raw
            for p in matches:
                if p["place_id"] not in seen_ids:
                    seen_ids.add(p["place_id"])
                    all_items.append({"place_id": p["place_id"], "name": p["name"], "category": label, "result": p})
            progress["percent"] = int(((i + 1) / total_steps) * 40)
            progress["message"] = f"[IndiaMART] '{label}' done ({len(all_items)} found so far)"

        stack.close()
        total = len(all_items) or 1
        saved = 0

        for i, item in enumerate(all_items):
            jobs.check_cancel()
            result = item["result"]
            biz_name = result.get("name", item["name"])
            score = calculate_lead_score(result, biz_name, [], amc_mode=False)
            qualification = ("Hot" if score >= config.HOT_THRESHOLD
                              else "Warm" if score >= config.WARM_THRESHOLD
                              else "Cold")
            website = result.get("website", "")

            email = ""
            if find_emails and website:
                progress["message"] = f"Looking up email for {biz_name}..."
                try:
                    email = email_finder.find_email(website)
                except Exception as e:
                    logging.warning(f"Email lookup failed for {website}: {e}")

            ingest_lead({
                "place_id": item["place_id"],
                "business_name": biz_name,
                "category": item["category"],
                "locality": result.get("formatted_address", ""),
                "region": "",
                "country": "India",
                "address": result.get("formatted_address", ""),
                "phone": result.get("formatted_phone_number", ""),
                "website": website,
                "email": email,
                "rating": result.get("rating") or None,
                "reviews": result.get("user_ratings_total") or None,
                "business_status": "",
                "maps_url": result.get("url", ""),
                "lead_score": score,
                "qualification": qualification,
                "source": "indiamart",
                "batch_id": batch_id,
            })
            saved += 1

            progress["percent"] = 40 + int((i + 1) / total * 60)
            progress["message"] = f"Saved {saved}/{total}: {biz_name}"
            time.sleep(config.PER_LEAD_THROTTLE_SECONDS)

        if batch_id:
            _finalize_batch(batch_id)

        progress.update(status="completed", percent=100, message=f"Done. {saved} suppliers processed, stored in data/leads.db")

    except jobs.Cancelled:
        raise
    except Exception as e:
        logging.exception("indiamart scrape failed")
        progress.update(status="error", message=str(e))


@app.route("/estimate", methods=["POST"])
def estimate():
    data = request.json or {}
    categories = _resolve_categories(data)
    locations = _resolve_locations(data)
    sources = _resolve_sources(data)
    max_leads = _resolve_max_leads(data)
    total_queries = len(categories) * len(locations)
    low, high = config.ESTIMATE_LOW_MULTIPLIER, config.ESTIMATE_HIGH_MULTIPLIER

    use_google = "google" in sources
    use_osm = "osm" in sources

    # max_leads caps each selected source independently (mirrors scrape_leads).
    google_businesses_low = google_businesses_high = 0
    if use_google:
        google_businesses_point = total_queries * config.AVG_RESULTS_PER_QUERY
        google_businesses_low = google_businesses_point * low
        google_businesses_high = google_businesses_point * high
        if max_leads:
            google_businesses_low = min(google_businesses_low, max_leads)
            google_businesses_high = min(google_businesses_high, max_leads)

    osm_businesses_low = osm_businesses_high = 0
    if use_osm:
        osm_businesses_point = total_queries * config.OSM_AVG_RESULTS_PER_QUERY
        osm_businesses_low = osm_businesses_point * low
        osm_businesses_high = osm_businesses_point * high
        if max_leads:
            osm_businesses_low = min(osm_businesses_low, max_leads)
            osm_businesses_high = min(osm_businesses_high, max_leads)

    businesses_low = google_businesses_low + osm_businesses_low
    businesses_high = google_businesses_high + osm_businesses_high

    cost_low = cost_high = 0.0
    quota = None
    if use_google:
        search_requests_point = total_queries * config.AVG_PAGES_PER_QUERY
        # A max_leads cap makes Google's search stop early once enough are
        # found, so the search-request volume shrinks roughly proportionally
        # to how much the business count itself got capped.
        uncapped_low = total_queries * config.AVG_RESULTS_PER_QUERY * low
        uncapped_high = total_queries * config.AVG_RESULTS_PER_QUERY * high
        cap_ratio_low = min(1.0, google_businesses_low / uncapped_low) if uncapped_low > 0 else 1.0
        cap_ratio_high = min(1.0, google_businesses_high / uncapped_high) if uncapped_high > 0 else 1.0

        usage = usage_tracker.get_usage()
        search_free_left = usage["text_search_free_remaining"]
        details_free_left = usage["details_free_remaining"]
        quota = {
            "month": usage["month"],
            "text_search_free_remaining": search_free_left,
            "details_free_remaining": details_free_left,
        }

        def cost(search_requests, business_count):
            billable_search = max(0, search_requests - search_free_left)
            billable_details = max(0, business_count - details_free_left)
            return (billable_search / 1000 * config.TEXT_SEARCH_COST_PER_1000
                    + billable_details / 1000 * config.DETAILS_COST_PER_1000)

        cost_low = cost(search_requests_point * low * cap_ratio_low, google_businesses_low)
        cost_high = cost(search_requests_point * high * cap_ratio_high, google_businesses_high)

    free_source_names = []
    if use_osm:
        free_source_names.append("OpenStreetMap")

    if use_google:
        note = ("Estimate accounts for your remaining free monthly Google Places quota "
                "(5,000 Text Search + 5,000 Place Details/month, Pro SKU) based on calls "
                "this app has already made this month. Verify against your actual Google "
                "Cloud billing page before relying on it.")
        if free_source_names:
            note += f" {' and '.join(free_source_names)} results (also included above) are free."
    elif free_source_names:
        verb = "is" if len(free_source_names) == 1 else "are"
        note = f"{' and '.join(free_source_names)} {verb} free - no quota, no API cost."
    else:
        note = ""

    return jsonify({
        "categories": len(categories),
        "locations": len(locations),
        "sources": sources,
        "total_queries": total_queries,
        "max_queries_allowed": config.MAX_QUERIES_PER_RUN,
        "within_cap": total_queries <= config.MAX_QUERIES_PER_RUN,
        "estimated_businesses_low": int(businesses_low),
        "estimated_businesses_high": int(businesses_high),
        "estimated_cost_low": round(cost_low, 2),
        "estimated_cost_high": round(cost_high, 2),
        "quota": quota,
        "note": note,
    })


@app.route("/start", methods=["POST"])
@require_api_key
def start_scrape():
    data = request.json or {}
    sources = _resolve_sources(data)

    api_key = os.environ.get("GOOGLE_MAPS_API_KEY")
    if "google" in sources and not api_key:
        return jsonify({"error": "GOOGLE_MAPS_API_KEY not set on the server (.env). "
                                  "Uncheck Google Places, or add a key, to continue."}), 400

    categories = _resolve_categories(data)
    locations = _resolve_locations(data)
    if not categories:
        return jsonify({"error": "Select at least one category group, legacy preset, or custom category"}), 400
    if not locations:
        return jsonify({"error": "Select at least one country or custom location"}), 400

    total_queries = len(categories) * len(locations)
    if total_queries > config.MAX_QUERIES_PER_RUN:
        return jsonify({
            "error": f"This run would make {total_queries} searches, over the {config.MAX_QUERIES_PER_RUN}-query "
                     f"safety cap (set MAX_QUERIES_PER_RUN in .env to raise it). Narrow your categories/countries, "
                     f"or raise the cap if you really mean to run this big."
        }), 400

    find_emails = bool(data.get("find_emails", True))
    amc_mode = data.get("legacy_preset") == "amc"
    max_leads = _resolve_max_leads(data)

    if jobs.is_running():
        return jsonify({"error": "A scrape is already running"}), 409

    batch_id = _make_batch_id(categories, locations)
    db.create_batch(
        batch_id=batch_id,
        label=f"{categories[0]}{' +' + str(len(categories) - 1) if len(categories) > 1 else ''} "
              f"in {locations[0]['city']}{' +' + str(len(locations) - 1) if len(locations) > 1 else ''}",
        sources=",".join(sources),
        categories_summary=", ".join(categories[:5]) + ("..." if len(categories) > 5 else ""),
        locations_summary=", ".join(loc["city"] for loc in locations[:5]) + ("..." if len(locations) > 5 else ""),
        output_dir=os.path.join("data", "runs", batch_id),
    )

    job_id = jobs.submit("scrape", {
        "categories": categories, "locations": locations, "amc_mode": amc_mode,
        "find_emails": find_emails, "sources": sources, "max_leads": max_leads, "batch_id": batch_id,
    })
    if job_id is None:  # lost the race against another /start
        return jsonify({"error": "A scrape is already running"}), 409
    return jsonify({"message": "Scraping started", "total_queries": total_queries,
                     "max_leads": max_leads, "batch_id": batch_id, "job_id": job_id})


@app.route("/progress")
def get_progress():
    return jsonify(progress.snapshot())


@app.route("/api/jobs")
def api_jobs():
    return jsonify(jobs.list_jobs())


@app.route("/api/jobs/<job_id>/cancel", methods=["POST"])
@require_api_key
def api_job_cancel(job_id):
    return (jsonify({"ok": True}) if jobs.cancel(job_id)
            else (jsonify({"error": "job not active"}), 404))


@app.route("/api/jobs/<job_id>/resume", methods=["POST"])
@require_api_key
def api_job_resume(job_id):
    job = jobs.get_job(job_id)
    if not job or job["status"] not in ("interrupted", "error", "cancelled"):
        return jsonify({"error": "job not resumable"}), 404
    import json as _json
    new_id = jobs.submit(job["type"], _json.loads(job["params"]))
    if new_id is None:
        return jsonify({"error": "A scrape is already running"}), 409
    return jsonify({"ok": True, "job_id": new_id})


@app.route("/healthz")
def healthz():
    """Liveness + readiness. 503 if the database is unusable or the disk is nearly full."""
    import shutil
    from core import backup
    problems, checks = [], {}
    try:
        with db.connect() as conn:
            conn.execute("SELECT 1")
        checks["database"] = "ok"
    except Exception as e:
        checks["database"] = f"error: {e}"
        problems.append("database")
    free_mb = shutil.disk_usage(db.DATA_DIR).free // (1024 * 1024)
    checks["disk_free_mb"] = free_mb
    if free_mb < 200:
        problems.append("disk")
    checks["last_backup_hours"] = backup.latest_age_hours()
    return jsonify({"status": "degraded" if problems else "ok", "problems": problems,
                    "job_running": jobs.is_running(), "checks": checks}), (503 if problems else 200)


@app.route("/metrics")
def metrics():
    with db.connect() as conn:
        by_source = conn.execute("SELECT source, COUNT(*) c FROM leads GROUP BY source").fetchall()
        by_job = conn.execute("SELECT status, COUNT(*) c FROM jobs GROUP BY status").fetchall()
    usage = usage_tracker.get_usage()
    lines = ["# TYPE leadgen_leads gauge"]
    lines += [f'leadgen_leads{{source="{r["source"]}"}} {r["c"]}' for r in by_source]
    lines.append("# TYPE leadgen_jobs gauge")
    lines += [f'leadgen_jobs{{status="{r["status"]}"}} {r["c"]}' for r in by_job]
    lines.append(f'leadgen_google_text_search_calls {usage["text_search_calls_used"]}')
    lines.append(f'leadgen_google_details_calls {usage["details_calls_used"]}')
    return "\n".join(lines) + "\n", 200, {"Content-Type": "text/plain; version=0.0.4"}


@app.route("/api/leads")
def list_leads():
    # No page param -> legacy full array (older clients). With ?page=N -> paginated envelope.
    if "page" not in request.args:
        return jsonify(db.export_rows(include_do_not_contact=True))
    min_score = request.args.get("min_score", type=int)
    rows, total = db.query_leads(
        page=request.args.get("page", 1, type=int), limit=request.args.get("limit", 50, type=int),
        q=request.args.get("q", ""), source=request.args.get("source", ""),
        qualification=request.args.get("status", ""), min_score=min_score,
        country=request.args.get("country", ""), campaign_id=request.args.get("campaign_id", type=int),
        batch_id=request.args.get("batch_id", ""), call_status=request.args.get("call_status", ""),
        sort=request.args.get("sort", "lead_score"), direction=request.args.get("dir", "desc"),
        has_email=request.args.get("has_email") == "1", has_phone=request.args.get("has_phone") == "1",
        industry=request.args.get("industry", ""))
    return jsonify({"items": rows, "total": total,
                    "page": request.args.get("page", 1, type=int), "limit": min(request.args.get("limit", 50, type=int), 500)})


@app.route("/api/batches")
def list_batches():
    return jsonify(db.get_batches())


@app.route("/api/leads/<int:lead_id>/status", methods=["POST"])
@require_api_key
def update_status(lead_id):
    data = request.json or {}
    if not db.get_lead_by_id(lead_id):
        return jsonify({"error": "Lead not found"}), 404
    try:
        if "call_status" in data:
            db.set_call_status(lead_id, data["call_status"], data.get("call_notes"))
        if "email_status" in data:
            db.set_email_status(lead_id, data["email_status"])
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if "do_not_contact" in data:
        if data["do_not_contact"]:
            db.set_do_not_contact(lead_id, data.get("reason", ""))
        else:
            db.clear_do_not_contact(lead_id)
    return jsonify({"ok": True})


@app.route("/api/ai/status")
def ai_status():
    ok = ai_enricher.is_available()
    return jsonify({"available": ok, "model": config.OLLAMA_MODEL,
                    "extract_model": ai_enricher.pick_model() if ok else None})


@app.route("/api/leads/<int:lead_id>/generate-pitch", methods=["POST"])
@require_api_key
def generate_pitch(lead_id):
    lead = db.get_lead_by_id(lead_id)
    if not lead:
        return jsonify({"error": "Lead not found"}), 404

    from core import campaigns as _camp
    camp = _camp.get_campaign(lead.get("campaign_id") or 1) or {}
    pitch = ai_enricher.generate_pitch(lead, camp.get("opener_prompt", ""))
    if not pitch:
        return jsonify({
            "error": "Couldn't reach Ollama. Make sure it's running locally "
                     f"(`ollama serve`) with the model pulled (`ollama pull {config.OLLAMA_MODEL}`)."
        }), 503

    db.set_ai_pitch(lead_id, pitch)
    return jsonify({"pitch": pitch})


def _export(rows: List[Dict], filename: str):
    """filename's extension is the default; override with ?format=csv|json|xlsx."""
    fmt = request.args.get("format", filename.rsplit(".", 1)[-1]).lower()
    base = filename.rsplit(".", 1)[0]
    if fmt == "json":
        return Response(json.dumps(rows, default=str), mimetype="application/json",
                        headers={"Content-Disposition": f"attachment; filename={base}.json"})
    df = pd.DataFrame(rows)
    if fmt == "csv":
        return Response(df.to_csv(index=False), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename={base}.csv"})
    buf = io.BytesIO()
    df.to_excel(buf, index=False)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"{base}.xlsx",
                      mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def _campaign_from_request():
    return request.args.get("campaign", type=int)


def _batch_ids_from_request():
    raw = request.args.get("batches", "")
    ids = [b.strip() for b in raw.split(",") if b.strip()]
    return ids or None


@app.route("/export/calls")
def export_calls():
    country = request.args.get("country") or None
    return _export(db.export_rows(callable_only=True, country=country, batch_ids=_batch_ids_from_request(), campaign_id=_campaign_from_request()), "call_list.xlsx")


@app.route("/export/emails")
def export_emails():
    country = request.args.get("country") or None
    return _export(db.export_rows(emailable_only=True, country=country, batch_ids=_batch_ids_from_request(), campaign_id=_campaign_from_request()), "email_list.xlsx")


@app.route("/export/all")
def export_all():
    country = request.args.get("country") or None
    return _export(db.export_rows(country=country, batch_ids=_batch_ids_from_request(), campaign_id=_campaign_from_request()), "all_leads.xlsx")


@app.route("/indiamart/start", methods=["POST"])
@require_api_key
def indiamart_start():
    data = request.json or {}
    keywords = [k.strip() for k in data.get("keywords", []) if k.strip()]
    if not keywords:
        return jsonify({"error": "Enter at least one product keyword"}), 400

    if len(keywords) > config.MAX_QUERIES_PER_RUN:
        return jsonify({"error": f"Too many keywords ({len(keywords)}), over the "
                                  f"{config.MAX_QUERIES_PER_RUN}-keyword safety cap (set "
                                  f"MAX_QUERIES_PER_RUN in .env to raise it)."}), 400

    cities = [c.strip() for c in data.get("cities", []) if c.strip()]
    find_emails = bool(data.get("find_emails", True))

    if jobs.is_running():
        return jsonify({"error": "A scrape is already running"}), 409

    location_hint = [{"city": c} for c in cities] if cities else [{"city": "India"}]
    batch_id = _make_batch_id(keywords, location_hint)
    db.create_batch(
        batch_id=batch_id,
        label=f"IndiaMART: {keywords[0]}" + (f" +{len(keywords) - 1}" if len(keywords) > 1 else ""),
        sources="indiamart",
        categories_summary=", ".join(keywords[:5]) + ("..." if len(keywords) > 5 else ""),
        locations_summary=(", ".join(cities[:5]) + ("..." if len(cities) > 5 else "")) if cities else "All cities",
        output_dir=os.path.join("data", "runs", batch_id),
    )

    job_id = jobs.submit("indiamart", {"keywords": keywords, "cities": cities,
                                       "find_emails": find_emails, "batch_id": batch_id})
    if job_id is None:
        return jsonify({"error": "A scrape is already running"}), 409
    return jsonify({"message": "Scraping started", "batch_id": batch_id, "job_id": job_id})


@app.route("/api/push/<target>", methods=["POST"])
@require_api_key
def api_push(target):
    from core import exporters
    fn = exporters.TARGETS.get(target)
    if not fn:
        return jsonify({"error": f"unknown target; choose from {sorted(exporters.TARGETS)}"}), 404
    data = request.json or {}
    rows = db.export_rows(country=data.get("country") or None, batch_ids=data.get("batches") or None,
                          campaign_id=data.get("campaign_id") or None)
    if data.get("min_score") is not None:
        rows = [r for r in rows if (r.get("lead_score") or 0) >= data["min_score"]]
    try:
        return jsonify(fn(rows, force=bool(data.get("force"))))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/suppression/import", methods=["POST"])
@require_api_key
def api_suppression_import():
    """Body: text/csv or plain lines. Each value auto-typed: contains '@' -> email, digits -> phone, else domain."""
    from core.normalize import canonical_domain, normalize_phone
    text = request.get_data(as_text=True)
    added = 0
    for line in text.splitlines():
        v = line.split(",")[0].strip().strip('"')
        if not v or v.lower() in ("email", "domain", "phone", "value"):
            continue
        if "@" in v:
            added += db.add_suppression("email", v, "import")
        elif re.fullmatch(r"[+\d\s().-]{7,}", v):
            added += db.add_suppression("phone", normalize_phone(v, request.args.get("country", "")) or v, "import")
        else:
            added += db.add_suppression("domain", canonical_domain(v), "import")
    db.audit("suppression_import", f"added={added}")
    return jsonify({"added": added})


@app.route("/api/gdpr/delete", methods=["POST"])
@require_api_key
def api_gdpr_delete():
    data = request.json or {}
    if not (data.get("email") or data.get("domain")):
        return jsonify({"error": "email or domain required"}), 400
    return jsonify({"deleted": db.gdpr_delete(data.get("email", ""), data.get("domain", ""))})


@app.route("/api/schedules", methods=["GET", "POST"])
@require_api_key
def api_schedules():
    from core import scheduler
    if request.method == "GET":
        return jsonify(scheduler.list_schedules())
    d = request.json or {}
    if d.get("job_type") not in ("scrape", "indiamart") or not d.get("params") or not d.get("interval_hours"):
        return jsonify({"error": "job_type (scrape|indiamart), params, interval_hours required"}), 400
    d["params"].setdefault("batch_id", _make_batch_id(d["params"].get("categories") or d["params"].get("keywords") or [], []))
    return jsonify({"id": scheduler.add_schedule(d.get("name", d["job_type"]), d["job_type"], d["params"], d["interval_hours"])})


@app.route("/api/schedules/<int:sid>", methods=["DELETE"])
@require_api_key
def api_schedule_delete(sid):
    from core import scheduler
    return jsonify({"ok": True}) if scheduler.delete_schedule(sid) else (jsonify({"error": "not found"}), 404)


@app.route("/api/apollo/enrich", methods=["POST"])
@require_api_key
def api_apollo_enrich():
    if not os.environ.get("APOLLO_API_KEY"):
        return jsonify({"error": "APOLLO_API_KEY not set"}), 400
    job_id = jobs.submit("apollo", {"limit": (request.json or {}).get("limit")})
    return (jsonify({"job_id": job_id}) if job_id else (jsonify({"error": "A job is already running"}), 409))


def _run_apollo_job(p):
    from core import apollo_source
    n = apollo_source.enrich_leads(p.get("limit"), lambda pct, msg: progress.update(percent=pct, message=msg),
                                   jobs.check_cancel)
    progress.update(status="completed", percent=100, message=f"Apollo: {n} contacts added")


def _run_scrape_job(p):
    scrape_leads(os.environ.get("GOOGLE_MAPS_API_KEY"), p["categories"], p["locations"], p["amc_mode"],
                 p["find_emails"], p["sources"], p.get("max_leads"), p["batch_id"])


def _run_indiamart_job(p):
    scrape_indiamart_leads(p["keywords"], p["cities"], p["find_emails"], p["batch_id"])


jobs.register("scrape", _run_scrape_job)
jobs.register("indiamart", _run_indiamart_job)
jobs.register("apollo", _run_apollo_job)


def _run_campaign_job(p):
    from core import runner
    runner.run_campaign(p)


jobs.register("campaign_run", _run_campaign_job)


def _run_ai_review_job(p):
    from core import ai_review
    c = campaigns_mod.get_campaign(p["campaign_id"])
    r = ai_review.review_leads(c, p["ids"], lambda d, t: progress.update(percent=int(d / max(1, t) * 100), stage="ai", ai_done=d, ai_total=t,
                                                                          message=f"AI rated {d}/{t} leads…"),
                               jobs.check_cancel)
    if r["error"] and not r["reviewed"]:
        progress.update(status="error", message=r["error"])
    else:
        progress.update(status="completed", percent=100, message=f"AI rated {r['reviewed']} leads.")


def _run_ai_openers_job(p):
    from core import ai_review
    r = ai_review.write_openers(p["ids"], lambda d, t: progress.update(percent=int(d / max(1, t) * 100), stage="ai", ai_done=d, ai_total=t,
                                                                       message=f"Wrote {d}/{t} openers…"),
                                jobs.check_cancel)
    progress.update(status="completed" if r["written"] else "error", percent=100,
                    message=f"Wrote {r['written']} openers." + (f" {r['failed']} failed." if r["failed"] else ""))


from core import campaigns as campaigns_mod  # noqa: E402

jobs.register("ai_review", _run_ai_review_job)
jobs.register("ai_openers", _run_ai_openers_job)

from core import authweb  # noqa: E402
from core.adminweb import bp as admin_bp  # noqa: E402
from core.webapi import bp as ui_bp  # noqa: E402

authweb.init_app(app)
app.register_blueprint(ui_bp)
app.register_blueprint(admin_bp)


if __name__ == "__main__":
    from core import scheduler
    scheduler.start()
    app.run(debug=False, host=config.HOST, port=config.PORT)
