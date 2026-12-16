"""Unified campaign run: one pipeline for every source.

  searches (google | osm | indiamart | web)  ->  de-dupe within run
  -> parallel enrichment (Google Details + email crawl, skipping what we already hold)
  -> campaign scoring -> ingest (validate, normalise, cross-source dedup)
  -> run stats, duplicate events, search memory, per-run export folder.
"""

import logging
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack

import pandas as pd
import requests

from core import ai_review, campaigns, config, db, email_finder, google_source, indiamart_source, jobs, osm_source, web_source
from core.industries import classify
from core.ingest import ingest_lead_ex
from core.scoring import merge_profile, qualify_with, score_with_profile

log = logging.getLogger(__name__)
progress = jobs.progress

SOURCE_KEYS = {"google": "google_maps", "osm": "openstreetmap", "indiamart": "indiamart", "web": "web"}


def run_campaign(p: dict):
    """p: campaign_id, batch_id, searches[{source,keyword,location(dict|str),url?,selectors?,render?,max_pages?}],
    cities[] (IndiaMART post-filter), find_emails, max_leads."""
    campaign = campaigns.get_campaign(p["campaign_id"])
    batch_id = p["batch_id"]
    profile = merge_profile(campaign["scoring"])
    searches = p["searches"]
    find_emails = p.get("find_emails", True)
    max_leads = p.get("max_leads")
    cities = [c.lower() for c in p.get("cities", [])]
    api_key = os.environ.get("GOOGLE_MAPS_API_KEY")

    use_ai = bool(p.get("ai_review", True))
    osm_source.reset_breaker()
    progress.update(status="running", message="Starting...", percent=0, stage="search", searches_done=0,
                    searches_total=len(searches), found=0, new=0, dup=0, rejected=0, ai_enabled=use_ai)
    stats = {"found": 0, "new": 0, "dup": 0, "rejected": 0, "ai": 0}
    new_ids = []
    enrich_span = 45 if use_ai else 58
    items, seen = [], set()
    per_source = {}
    per_search = {i: {"found": 0, "new": 0, "done": False} for i in range(len(searches))}
    source_errors = []
    session = requests.Session()
    status = "done"

    def capped(src):
        return bool(max_leads) and per_source.get(src, 0) >= max_leads

    def add(item, idx):
        pid = item["place_id"]
        if pid in seen:
            return
        seen.add(pid)
        item["search_idx"] = idx
        items.append(item)
        per_source[item["source"]] = per_source.get(item["source"], 0) + 1
        per_search[idx]["found"] += 1

    try:
        with ExitStack() as stack:
            bsession = None
            if any(s["source"] == "indiamart" or s.get("render") for s in searches):
                try:
                    from core.browser_pool import BrowserSession
                    bsession = stack.enter_context(BrowserSession())
                except Exception as e:
                    source_errors.append(f"Browser unavailable ({e}); run `playwright install chromium`")

            # ---------------- phase A: search
            for i, s in enumerate(searches):
                jobs.check_cancel()
                src, kw = s["source"], s["keyword"]
                loc = s.get("location") or {}
                loc_name = loc.get("query_string") if isinstance(loc, dict) else str(loc or "")
                skey = SOURCE_KEYS[src]
                label = f"[{src}] {kw}" + (f" in {loc_name}" if loc_name else "")
                progress.update(message=f"Searching {label}", percent=int(i / max(1, len(searches)) * 40),
                                stage="search", searches_done=i, found=len(items))
                if capped(skey):
                    per_search[i]["done"] = True
                    continue
                try:
                    if src == "google":
                        if not api_key:
                            raise google_source.GoogleError("GOOGLE_MAPS_API_KEY not set")
                        left = (max_leads - per_source.get(skey, 0)) if max_leads else None
                        for r in google_source.search(session, api_key, kw, loc_name, limit=left):
                            add({"place_id": r["place_id"], "name": r["name"], "types": r["types"], "result": None,
                                 "needs_details": True, "source": skey, "category": kw, "loc": loc}, i)
                    elif src == "osm":
                        if osm_source.breaker_open():
                            if not any("overloaded" in e for e in source_errors):
                                source_errors.append("OpenStreetMap's free server is overloaded, so the remaining "
                                                     "OpenStreetMap searches were skipped. Try again later or use Google.")
                            continue          # NOT marked done, so they are searched next time
                        for r in osm_source.search_places(kw, loc):
                            add({"place_id": r["place_id"], "name": r["name"], "types": [], "result": r,
                                 "needs_details": False, "source": skey, "category": kw, "loc": loc}, i)
                            if capped(skey):
                                break
                    elif src == "indiamart":
                        raw = indiamart_source.fetch_category(kw, session=bsession) if bsession else []
                        for r in raw:
                            if cities and not any(c in (r.get("formatted_address") or "").lower() for c in cities):
                                continue
                            add({"place_id": r["place_id"], "name": r["name"], "types": [], "result": r,
                                 "needs_details": False, "source": skey, "category": _label_for(kw),
                                 "loc": {"country": "India"}}, i)
                            if capped(skey):
                                break
                    elif src == "web":
                        for r in web_source.scrape_url(s.get("url") or kw, s.get("selectors"),
                                                       s.get("max_pages", 3), bool(s.get("render")), bsession,
                                                       max_results=max_leads or 100, ai=bool(s.get("ai"))):
                            add({"place_id": r["place_id"], "name": r["name"], "types": [], "result": r,
                                 "needs_details": False, "source": skey, "category": s.get("label") or "",
                                 "loc": {}}, i)
                    per_search[i]["done"] = True
                except google_source.GoogleError as e:
                    raise RuntimeError(str(e))
                except jobs.Cancelled:
                    raise
                except Exception as e:
                    log.warning("search failed %s: %s", label, e)
                    source_errors.append(f"{label}: {e}")

            if osm_source.osm_source_errors:
                source_errors.append(f"{len(osm_source.osm_source_errors)} OpenStreetMap search(es) failed "
                                     "(servers busy) - re-run later")
                osm_source.osm_source_errors.clear()

            # ---------------- phase B: enrich + ingest
            total = len(items) or 1
            progress.update(stage="enrich", searches_done=len(searches), found=len(items), percent=40,
                            message=f"Found {len(items)} businesses. Collecting details and saving…")

            def enrich(item):
                existing = db.get_lead_by_place_id(item["place_id"])
                failed = False
                result = item["result"]
                if item["needs_details"]:
                    if existing:   # already stored: don't spend a Details call
                        result = {"name": existing["business_name"], "website": existing["website"],
                                  "formatted_phone_number": existing["phone"]}
                    else:
                        result = google_source.details(session, api_key, item["place_id"])
                        failed = not result
                email = (result or {}).get("email", "") or ""
                site = (result or {}).get("website", "")
                if find_emails and site and not email and not (existing and existing["email"]):
                    try:
                        email = email_finder.find_email(site)
                    except Exception as e:
                        log.warning("email lookup failed for %s: %s", site, e)
                return item, result or {}, email, failed, bool(existing)

            saved = 0
            with ThreadPoolExecutor(max_workers=config.ENRICH_WORKERS) as pool:
                futures = [pool.submit(enrich, it) for it in items]
                try:
                    for fut in as_completed(futures):
                        jobs.check_cancel()
                        item, result, email, failed, existed = fut.result()
                        name = result.get("name") or item["name"]
                        score = score_with_profile(result, name, item["category"], email, profile)
                        qual = qualify_with(score, profile)
                        if failed:
                            score, qual = 0, "Unverified"
                        loc = item.get("loc") or {}
                        city = loc.get("city", "") if isinstance(loc, dict) else ""
                        res = ingest_lead_ex({
                            "place_id": item["place_id"], "business_name": name, "category": item["category"],
                            "locality": google_source.locality_of(result) or city or
                                        (result.get("formatted_address", "") if item["source"] == "indiamart" else ""),
                            "region": loc.get("region", "") if isinstance(loc, dict) else "",
                            "country": (loc.get("country", "") if isinstance(loc, dict) else "") or
                                       ("India" if item["source"] == "indiamart" else ""),
                            "address": result.get("formatted_address", ""),
                            "phone": result.get("formatted_phone_number", ""),
                            "website": result.get("website", ""), "email": email,
                            "rating": result.get("rating") or None,
                            "reviews": result.get("user_ratings_total") or None,
                            "business_status": result.get("business_status", ""),
                            "maps_url": result.get("url", ""), "lead_score": score, "qualification": qual,
                            "source": item["source"], "batch_id": batch_id, "campaign_id": campaign["id"],
                            "industry": campaign.get("industry") or classify(f"{item['category']} {name}"),
                        }, raw=result, enrich_failed=failed)
                        stats["found"] += 1
                        if res["action"] == "inserted":
                            stats["new"] += 1
                            new_ids.append(res["lead_id"])
                            per_search[item["search_idx"]]["new"] += 1
                        elif res["action"] == "rejected":
                            stats["rejected"] += 1
                        else:
                            stats["dup"] += 1
                            campaigns.log_dup(batch_id, campaign["id"], res["name"], item["source"],
                                              res["matched_id"], res["reason"], res["action"])
                        saved += 1
                        progress.update(percent=40 + int(saved / total * enrich_span), stage="enrich",
                                        message=f"Saving {saved}/{total}: {name}", saved=saved, total=total,
                                        new=stats["new"], dup=stats["dup"], rejected=stats["rejected"])
                except BaseException:
                    for f in futures:
                        f.cancel()
                    raise

            # ---------------- phase C: local-AI review of the NEW leads (fit rating + industry)
            if use_ai and new_ids:
                progress.update(stage="ai", message=f"AI is rating the fit of {len(new_ids)} new leads…", percent=85,
                                ai_done=0, ai_total=len(new_ids))
                def _ai_progress(done, total_ai):
                    progress.update(percent=85 + int(done / max(1, total_ai) * 14), stage="ai",
                                    message=f"AI rated {done}/{total_ai} leads…", ai_done=done, ai_total=total_ai)
                try:
                    r = ai_review.review_leads(campaign, new_ids, _ai_progress, jobs.check_cancel)
                    stats["ai"] = r["reviewed"]
                    if r["error"]:
                        source_errors.append(r["error"])
                except jobs.Cancelled:
                    raise
                except Exception as e:
                    log.exception("AI review failed")
                    source_errors.append(f"AI review failed: {e}")
    except jobs.Cancelled:
        status = "cancelled"
        raise
    except Exception as e:
        status = "error"
        log.exception("campaign run failed")
        progress.update(status="error", message=str(e))
    finally:
        for i, s in enumerate(searches):
            if per_search[i]["done"]:
                loc = s.get("location") or {}
                loc_name = loc.get("query_string") if isinstance(loc, dict) else str(loc or "")
                campaigns.log_search(campaign["id"], batch_id, s["source"], s["keyword"], loc_name,
                                     per_search[i]["found"], per_search[i]["new"])
        campaigns.finish_run(batch_id, status, stats["found"], stats["new"], stats["dup"], stats["rejected"])
        _snapshot(batch_id, campaign)

    if status == "error":
        return
    note = f" Notes: {'; '.join(source_errors[:3])}" if source_errors else ""
    ai_note = f" AI rated {stats['ai']} leads." if stats["ai"] else ""
    progress.update(status="completed", percent=100, stage="done",
                    message=f"Done: {stats['new']} new, {stats['dup']} duplicates, "
                            f"{stats['rejected']} rejected.{ai_note}{note}")


def _label_for(keyword: str) -> str:
    if keyword.lower().startswith(("http://", "https://")):
        return keyword.rstrip("/").rsplit("/", 1)[-1].replace(".html", "").replace("-", " ") or keyword
    return keyword


def _snapshot(batch_id: str, campaign: dict):
    """Write this run's own folder: data/campaigns/<campaign>/<run>/leads.xlsx"""
    try:
        rows = db.export_rows(include_do_not_contact=True, batch_ids=[batch_id])
        out = os.path.join(db.DATA_DIR, "campaigns", campaign.get("slug") or "campaign", batch_id)
        os.makedirs(out, exist_ok=True)
        pd.DataFrame(rows).to_excel(os.path.join(out, "leads.xlsx"), index=False)
    except Exception:
        log.exception("could not write run snapshot")
