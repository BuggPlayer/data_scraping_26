"""JSON API + pages for the campaign-based UI (Flask blueprint)."""

import os
import re
import uuid
from datetime import datetime

from flask import Blueprint, jsonify, render_template, request

from core import campaigns, config, db, jobs, usage_tracker
from core.campaign_templates import TEMPLATES
from core import industries as ind
from core.categories import CATEGORY_GROUPS
from core.locations import COUNTRY_CITY_LISTS, get_locations_by_selection
from core.security import require_api_key

bp = Blueprint("ui", __name__)


# ------------------------------------------------------------------ pages
@bp.route("/")
def page_campaigns():
    return render_template("campaigns.html", active="campaigns")


@bp.route("/campaigns/<int:cid>")
def page_campaign(cid):
    if not campaigns.get_campaign(cid):
        return render_template("notfound.html", active="campaigns"), 404
    return render_template("campaign.html", active="campaigns", cid=cid)


@bp.route("/campaigns/<int:cid>/new-run")
def page_new_run(cid):
    if not campaigns.get_campaign(cid):
        return render_template("notfound.html", active="campaigns"), 404
    return render_template("new_run.html", active="campaigns", cid=cid)


@bp.route("/runs/<batch_id>")
def page_run(batch_id):
    if not campaigns.get_run(batch_id):
        return render_template("notfound.html", active="campaigns"), 404
    return render_template("run.html", active="campaigns", batch_id=batch_id)


@bp.route("/leads")
def page_leads():
    return render_template("leads.html", active="leads")


@bp.route("/industries")
def page_industries():
    return render_template("industries.html", active="industries")


@bp.route("/duplicates")
def page_duplicates():
    return render_template("duplicates.html", active="duplicates")


@bp.route("/settings")
def page_settings():
    return render_template("settings.html", active="settings")


# -------------------------------------------------------------------- meta
@bp.route("/api/meta")
def api_meta():
    return jsonify({
        "templates": {k: {kk: v.get(kk) for kk in ("label", "icon", "description", "keywords", "sources",
                                                     "indiamart_keywords", "industry")} for k, v in TEMPLATES.items()},
        "industries": [{"key": i["key"], "label": i["label"]} for i in ind.INDUSTRIES],
        "category_groups": {k: {"label": g["label"], "categories": g["categories"]} for k, g in CATEGORY_GROUPS.items()},
        "countries": {c: [city for city, _ in cities] for c, cities in COUNTRY_CITY_LISTS.items()},
        "sources": {
            "google": {"label": "Google Places", "available": bool(os.environ.get("GOOGLE_MAPS_API_KEY")),
                       "note": "Ratings and reviews. Free quota, then paid."},
            "osm": {"label": "OpenStreetMap", "available": True, "note": "Free. No ratings; coverage varies."},
            "indiamart": {"label": "IndiaMART", "available": _playwright_ok(),
                          "note": "India product suppliers. Needs Chromium."},
            "web": {"label": "Any website / directory", "available": True,
                    "note": "Paste a URL. Reads structured data or your CSS selectors."},
        },
        "limits": {"max_queries": config.MAX_QUERIES_PER_RUN, "fresh_days": config.FRESH_DAYS,
                   "stale_days": config.STALE_DAYS},
        "call_statuses": sorted(db.CALL_STATUSES), "email_statuses": sorted(db.EMAIL_STATUSES),
    })


def _playwright_ok() -> bool:
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


# --------------------------------------------------------------- campaigns
@bp.route("/api/campaigns", methods=["GET", "POST"])
def api_campaigns():
    if request.method == "GET":
        return jsonify(campaigns.list_campaigns(include_archived=request.args.get("archived") == "1"))
    return _create_campaign()


@require_api_key
def _create_campaign():
    d = request.json or {}
    try:
        cid = campaigns.create_campaign(d.get("name", ""), d.get("template", "custom"), d.get("goal", ""),
                                        d.get("tags") or [], d.get("scoring"), d.get("opener_prompt", ""),
                                        d.get("notes", ""), d.get("industry", ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(campaigns.get_campaign(cid)), 201


@bp.route("/api/campaigns/<int:cid>", methods=["GET", "PATCH", "DELETE"])
def api_campaign(cid):
    c = campaigns.get_campaign(cid)
    if not c:
        return jsonify({"error": "not found"}), 404
    if request.method == "GET":
        stats = next((x for x in campaigns.list_campaigns(include_archived=True) if x["id"] == cid), c)
        stats["template_info"] = {k: v for k, v in TEMPLATES.get(c["template"], TEMPLATES["custom"]).items()
                                  if k in ("label", "keywords", "sources", "indiamart_keywords")}
        return jsonify(stats)
    return _mutate_campaign(cid)


@require_api_key
def _mutate_campaign(cid):
    if cid == 1 and request.method == "DELETE":
        return jsonify({"error": "The Legacy campaign can't be archived"}), 400
    if request.method == "DELETE":
        campaigns.update_campaign(cid, archived=1)
        return jsonify({"ok": True})
    try:
        campaigns.update_campaign(cid, **(request.json or {}))
    except Exception as e:  # unique name clash etc.
        return jsonify({"error": str(e)}), 400
    return jsonify(campaigns.get_campaign(cid))


# -------------------------------------------------------------------- plan
def _build_searches(d: dict):
    """-> (campaign, source_queries, error)"""
    campaign = campaigns.get_campaign(int(d.get("campaign_id") or 0))
    if not campaign:
        return None, None, "Choose a campaign first"
    sources = [s for s in d.get("sources", []) if s in ("google", "osm", "indiamart", "web")]
    if not sources:
        return campaign, None, "Pick at least one source"
    keywords = [k.strip() for k in d.get("keywords", []) if k and k.strip()]
    locs = get_locations_by_selection(d.get("selected_cities", []))
    for name in d.get("custom_locations", []):
        name = name.strip()
        if name:
            locs.append({"city": name, "region": "", "country": "", "query_string": name})
    qs = []
    if ("google" in sources or "osm" in sources):
        if not keywords:
            return campaign, None, "Add at least one keyword (what kind of business)"
        if not locs:
            return campaign, None, "Add at least one location for Google/OpenStreetMap"
        for src in ("google", "osm"):
            if src in sources:
                for kw in keywords:
                    for loc in locs:
                        qs.append({"source": src, "keyword": kw, "location": loc["query_string"], "loc": loc})
    if "indiamart" in sources:
        ikw = [k.strip() for k in d.get("indiamart_keywords", []) if k and k.strip()] or keywords
        if not ikw:
            return campaign, None, "Add product keywords for IndiaMART"
        for kw in ikw:
            qs.append({"source": "indiamart", "keyword": kw, "location": "", "loc": {}})
    if "web" in sources:
        urls = d.get("urls", [])
        if not urls:
            return campaign, None, "Add at least one URL for the website source"
        for u in urls:
            url = (u.get("url") if isinstance(u, dict) else str(u)).strip()
            if not url:
                continue
            if not re.match(r"^https?://", url, re.I):
                url = "https://" + url
            qs.append({"source": "web", "keyword": url, "location": "", "loc": {},
                       "url": url, "selectors": (u.get("selectors") if isinstance(u, dict) else None) or None,
                       "render": bool(u.get("render")) if isinstance(u, dict) else False,
                       "max_pages": int(u.get("max_pages") or 3) if isinstance(u, dict) else 3,
                       "ai": bool(u.get("ai")) if isinstance(u, dict) else False,
                       "label": (u.get("label") if isinstance(u, dict) else "") or ""})
    if not qs:
        return campaign, None, "Nothing to search"
    return campaign, qs, None


def _stale(d: dict):
    try:
        v = int(d.get("stale_days") or 0)
    except (TypeError, ValueError):
        v = 0
    return v if v > 0 else None


def limits_ok(will_run: int, est: dict):
    """-> (ok, reason). Free / within-budget runs may be big; runs that could cost money keep the strict cap."""
    if will_run > config.HARD_MAX_SEARCHES:
        return False, (f"{will_run} searches is above the absolute ceiling of {config.HARD_MAX_SEARCHES}. "
                       "Split it into several runs.")
    if will_run <= config.MAX_QUERIES_PER_RUN:
        return True, ""
    if est["cost_high"] <= config.MAX_COST_PER_RUN_USD:
        return True, ""
    return False, (f"{will_run} searches could cost up to ${est['cost_high']:.2f}, over your ${config.MAX_COST_PER_RUN_USD:.2f} "
                   f"per-run budget (runs above {config.MAX_QUERIES_PER_RUN} searches must stay near-free). "
                   "Pick fewer places/keywords, or raise MAX_COST_PER_RUN_USD in .env.")


def _estimate(plan: dict, max_leads):
    g = sum(1 for i in plan["items"] if i["will_run"] and i["source"] == "google")
    o = sum(1 for i in plan["items"] if i["will_run"] and i["source"] == "osm")
    low, high = config.ESTIMATE_LOW_MULTIPLIER, config.ESTIMATE_HIGH_MULTIPLIER

    def biz(n, avg):
        lo, hi = n * avg * low, n * avg * high
        return (min(lo, max_leads), min(hi, max_leads)) if max_leads else (lo, hi)
    g_lo, g_hi = biz(g, config.AVG_RESULTS_PER_QUERY)
    o_lo, o_hi = biz(o, config.OSM_AVG_RESULTS_PER_QUERY)
    other = sum(1 for i in plan["items"] if i["will_run"] and i["source"] in ("indiamart", "web"))
    cost = [0.0, 0.0]
    if g:
        usage = usage_tracker.get_usage()
        for idx, (m, b) in enumerate(((low, g_lo), (high, g_hi))):
            searches = g * config.AVG_PAGES_PER_QUERY * m
            cost[idx] = (max(0, searches - usage["text_search_free_remaining"]) / 1000 * config.TEXT_SEARCH_COST_PER_1000
                         + max(0, b - usage["details_free_remaining"]) / 1000 * config.DETAILS_COST_PER_1000)
    return {"leads_low": int(g_lo + o_lo + other * 3), "leads_high": int(g_hi + o_hi + other * 30),
            "cost_low": round(cost[0], 2), "cost_high": round(cost[1], 2),
            "google_searches": g, "osm_searches": o}


@bp.route("/api/plan", methods=["POST"])
def api_plan():
    d = request.json or {}
    campaign, qs, err = _build_searches(d)
    if err:
        return jsonify({"error": err}), 400
    plan = campaigns.plan_searches(campaign["id"], qs, d.get("mode", "skip_fresh"), _stale(d))
    for it, q in zip(plan["items"], qs):
        it.pop("loc", None)
    max_leads = int(d["max_leads"]) if str(d.get("max_leads") or "").isdigit() and int(d["max_leads"]) > 0 else None
    plan["estimate"] = _estimate(plan, max_leads)
    plan["max_queries"] = config.MAX_QUERIES_PER_RUN
    plan["within_cap"], plan["limit_reason"] = limits_ok(plan["will_run"], plan["estimate"])
    # compact: don't ship thousands of rows
    plan["items"] = plan["items"][:300]
    return jsonify(plan)


# -------------------------------------------------------------------- runs
@bp.route("/api/runs", methods=["GET", "POST"])
def api_runs():
    if request.method == "GET":
        return jsonify(campaigns.list_runs(request.args.get("campaign_id", type=int)))
    return _start_run()


@require_api_key
def _start_run():
    out, code = start_run(request.json or {})
    return (out), code


def start_run(d: dict):
    """Validate + launch a campaign run. Returns (payload, http_status). Used by the API and the scheduler."""
    campaign, qs, err = _build_searches(d)
    if err:
        return ({"error": err}), 400
    plan = campaigns.plan_searches(campaign["id"], qs, d.get("mode", "skip_fresh"), _stale(d))
    todo = [(it, q) for it, q in zip(plan["items"], qs) if it["will_run"]]
    if not todo:
        return ({"error": "Everything you selected was already searched recently. "
                                 "Change the mode to re-run, or add new keywords/locations.",
                        "plan": {k: plan[k] for k in ("total", "done", "stale", "new")}}), 409
    probe = {"items": [it for it, _ in todo]}
    ok, why = limits_ok(len(todo), _estimate(probe, int(d["max_leads"]) if str(d.get("max_leads") or "").isdigit() and int(d["max_leads"]) > 0 else None))
    if not ok:
        return ({"error": why}), 400
    sources = sorted({q["source"] for _, q in todo})
    if "google" in sources and not os.environ.get("GOOGLE_MAPS_API_KEY"):
        return ({"error": "Google Places needs GOOGLE_MAPS_API_KEY in .env. Untick Google or add the key."}), 400
    if jobs.is_running():
        return ({"error": "Another run is in progress. Wait for it to finish."}), 409

    max_leads = int(d["max_leads"]) if str(d.get("max_leads") or "").isdigit() and int(d["max_leads"]) > 0 else None
    cities = [loc["city"] for loc in (get_locations_by_selection(d.get("selected_cities", [])))
              if loc.get("country") == "India"]
    kws = sorted({q["keyword"] for _, q in todo if q["source"] != "web"})
    locs = sorted({q["location"].split(",")[0] for _, q in todo if q["location"]})
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    batch_id = (f"{stamp}_{campaigns.slugify(kws[0] if kws else (todo[0][1].get('label') or 'web'))[:24]}"
                f"_{uuid.uuid4().hex[:4]}")
    label = (d.get("label") or "").strip() or (
        f"{', '.join(kws[:2]) or 'Web pages'}{' +' + str(len(kws) - 2) if len(kws) > 2 else ''}"
        f"{' · ' + ', '.join(locs[:2]) if locs else ''}")
    campaigns.create_run(batch_id, campaign, label, ",".join(sources), ", ".join(kws[:6]),
                         ", ".join(locs[:6]), d.get("tags") or [], plan["total"], plan["skipped"])
    searches = [{"source": q["source"], "keyword": q["keyword"], "location": q.get("loc") or q["location"],
                 **{k: q[k] for k in ("url", "selectors", "render", "max_pages", "label", "ai") if k in q}}
                for _, q in todo]
    job_id = jobs.submit("campaign_run", {
        "campaign_id": campaign["id"], "batch_id": batch_id, "searches": searches, "cities": cities,
        "find_emails": bool(d.get("find_emails", True)), "max_leads": max_leads,
        "ai_review": bool(d.get("ai_review", True))})
    if job_id is None:
        with db.connect() as conn:
            conn.execute("DELETE FROM batches WHERE batch_id=?", (batch_id,))
        return ({"error": "Another run is in progress."}), 409
    return ({"batch_id": batch_id, "job_id": job_id, "searches": len(searches),
                    "skipped": plan["skipped"]}), 201


@bp.route("/api/runs/<batch_id>", methods=["GET", "PATCH"])
def api_run(batch_id):
    run = campaigns.get_run(batch_id)
    if not run:
        return jsonify({"error": "not found"}), 404
    if request.method == "PATCH":
        return _patch_run(batch_id)
    run["searches"] = _run_searches(batch_id)
    return jsonify(run)


@require_api_key
def _patch_run(batch_id):
    d = request.json or {}
    campaigns.update_run(batch_id, d.get("label"), d.get("tags"))
    return jsonify(campaigns.get_run(batch_id))


def _run_searches(batch_id):
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT source, keyword, location, found, new_count, searched_at FROM search_log "
            "WHERE run_id=? ORDER BY id", (batch_id,))]


# --------------------------------------------------------------- duplicates
@bp.route("/api/duplicates/events")
def api_dup_events():
    return jsonify(campaigns.list_dup_events(request.args.get("run_id"), request.args.get("campaign_id", type=int)))


@bp.route("/api/duplicates/groups")
def api_dup_groups():
    return jsonify(campaigns.duplicate_groups(request.args.get("campaign_id", type=int)))


@bp.route("/api/duplicates/merge", methods=["POST"])
@require_api_key
def api_dup_merge():
    d = request.json or {}
    try:
        n = campaigns.merge_leads(int(d["keep"]), [int(i) for i in d.get("remove", [])])
    except (KeyError, ValueError, TypeError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"merged": n})


# --------------------------------------------------------------- bulk leads
@bp.route("/api/leads/bulk", methods=["POST"])
@require_api_key
def api_leads_bulk():
    d = request.json or {}
    ids = [int(i) for i in d.get("ids", [])][:5000]
    action, value = d.get("action"), d.get("value")
    if not ids:
        return jsonify({"error": "No leads selected"}), 400
    try:
        for i in ids:
            if action == "dnc":
                db.set_do_not_contact(i, value or "bulk")
            elif action == "call_status":
                db.set_call_status(i, value)
            elif action == "email_status":
                db.set_email_status(i, value)
            elif action == "move":
                with db.connect() as conn:
                    conn.execute("UPDATE leads SET campaign_id=? WHERE id=?", (int(value), i))
            else:
                return jsonify({"error": "unknown action"}), 400
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"updated": len(ids)})


@bp.route("/api/stats")
def api_stats():
    cid = request.args.get("campaign_id", type=int)
    w, p = ("WHERE campaign_id=?", [cid]) if cid else ("", [])
    with db.connect() as conn:
        def n(extra=""):
            cond = (w + (" AND " if w else "WHERE ") + extra) if extra else w
            return conn.execute(f"SELECT COUNT(*) c FROM leads {cond}", p).fetchone()["c"]
        return jsonify({
            "total": n(), "hot": n("qualification='Hot'"), "warm": n("qualification='Warm'"),
            "with_email": n("COALESCE(email,'')!=''"), "with_phone": n("COALESCE(phone,'')!=''"),
            "contacted": n("call_status!='not_called' OR email_status!='not_sent'"),
            "dnc": n("do_not_contact=1")})


@bp.route("/api/usage")
def api_usage():
    return jsonify(dict(usage_tracker.get_usage(), limits={"text_search": config.TEXT_SEARCH_FREE_QUOTA_MONTHLY,
                                                          "details": config.DETAILS_FREE_QUOTA_MONTHLY}))


# ----------------------------------------------------------------- local AI
@bp.route("/api/ai/keywords", methods=["POST"])
@require_api_key
def api_ai_keywords():
    from core import ai_enricher
    d = request.json or {}
    c = campaigns.get_campaign(int(d.get("campaign_id") or 0))
    if not c:
        return jsonify({"error": "campaign not found"}), 404
    if not ai_enricher.is_available():
        return jsonify({"error": "Ollama isn't running. Start it with `ollama serve`."}), 503
    kws = ai_enricher.suggest_keywords(c["name"], d.get("goal") or c["goal"], d.get("existing") or [])
    if not kws:
        return jsonify({"error": "The model returned no usable suggestions. Try again."}), 502
    return jsonify({"keywords": kws, "model": ai_enricher.pick_model()})


def _norm_selectors(sel: dict) -> dict:
    """Models write 'a.x[href]'; our syntax is 'a.x@href'. Also default links to @href."""
    out = {}
    for k, v in (sel or {}).items():
        v = str(v or "").strip()
        m = re.match(r"^(.*)\[(href|src|content)\]$", v)
        if m:
            v = f"{m.group(1)}@{m.group(2)}"
        if k in ("website", "next") and v and "@" not in v:
            v += "@href"
        out[k] = v
    return out


@bp.route("/api/web/preview", methods=["POST"])
@require_api_key
def api_web_preview():
    """Fetch ONE page and show what would be extracted, without saving anything."""
    from core import web_source
    d = request.json or {}
    url = (d.get("url") or "").strip()
    if not url:
        return jsonify({"error": "Enter a URL first"}), 400
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    try:
        if d.get("render"):
            from core.browser_pool import BrowserSession
            with BrowserSession() as bs:
                rows = web_source.scrape_url(url, d.get("selectors") or None, max_pages=1, render=True, bsession=bs,
                                             ai=bool(d.get("ai")), max_results=15)
        else:
            rows = web_source.scrape_url(url, d.get("selectors") or None, max_pages=1, ai=bool(d.get("ai")),
                                         max_results=15)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Couldn't read that page: {e}"}), 502
    method = rows[0].get("method", "") if rows else ""
    keys = ("name", "formatted_phone_number", "email", "website", "formatted_address")
    return jsonify({"count": len(rows), "method": method,
                    "rows": [{k: r.get(k, "") for k in keys} for r in rows[:10]]})


@bp.route("/api/web/suggest-selectors", methods=["POST"])
@require_api_key
def api_web_suggest_selectors():
    from bs4 import BeautifulSoup
    from core import ai_enricher, web_source
    url = ((request.json or {}).get("url") or "").strip()
    if not url:
        return jsonify({"error": "Enter a URL first"}), 400
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    if not ai_enricher.is_available():
        return jsonify({"error": "Ollama isn't running. Start it with `ollama serve`."}), 503
    try:
        html = web_source.fetch_html(url)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    sel = ai_enricher.suggest_selectors(web_source.trimmed_html(html), url)
    if not sel:
        return jsonify({"error": "The model couldn't work out the page layout. Try AI extraction instead."}), 502
    sel = _norm_selectors(sel)
    try:
        found = web_source._from_selectors(BeautifulSoup(html, "lxml"), url, sel)
    except Exception:
        found = []
    if not found:
        return jsonify({"error": "The suggested selectors matched nothing on that page. Use AI extraction instead."}), 502
    return jsonify({"selectors": sel, "matches": len(found), "sample": [r["name"] for r in found[:5]]})


# ---------------------------------------------------------------- schedules
@bp.route("/api/campaigns/<int:cid>/schedules", methods=["GET", "POST"])
@require_api_key
def api_campaign_schedules(cid):
    from core import scheduler
    if request.method == "GET":
        out = []
        for s in scheduler.list_schedules():
            if s["job_type"] == "campaign_search":
                import json as _j
                req = _j.loads(s["params"]).get("request", {})
                if req.get("campaign_id") == cid:
                    out.append(dict(s, request=req))
        return jsonify(out)
    d = request.json or {}
    req = dict(d.get("request") or {}, campaign_id=cid)
    days = max(1, int(d.get("every_days") or 7))
    req["stale_days"] = days
    req["mode"] = req.get("mode") or "skip_fresh"
    _, qs, err = _build_searches(req)
    if err:
        return jsonify({"error": err}), 400
    sid = scheduler.add_schedule(d.get("name") or f"Repeat every {days} days", "campaign_search",
                                 {"request": req}, days * 24)
    return jsonify({"id": sid}), 201


@bp.route("/api/contacts/import", methods=["POST"])
@require_api_key
def api_contacts_import():
    """Body: CSV text exported by you (LinkedIn Sales Navigator etc.). ?campaign_id= for new standalone leads."""
    from core import contacts_import
    try:
        return jsonify(contacts_import.import_contacts_csv(
            request.get_data(as_text=True), request.args.get("campaign_id", 1, type=int)))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@bp.route("/api/industries")
def api_industries():
    """Per-industry rollup across all campaigns: volume, quality and outreach funnel."""
    with db.connect() as conn:
        leads = {r["industry"] or "other": dict(r) for r in conn.execute("""
            SELECT industry, COUNT(*) leads,
              SUM(qualification='Hot') hot, SUM(qualification='Warm') warm,
              SUM(COALESCE(email,'')!='') with_email, SUM(COALESCE(phone,'')!='') with_phone,
              SUM(call_status!='not_called' OR email_status!='not_sent') contacted,
              SUM(call_status='interested') interested, SUM(call_status='converted') converted,
              SUM(do_not_contact) dnc, MAX(created_at) last_added
            FROM leads GROUP BY industry""")}
        camps = {r["industry"] or "other": r["n"] for r in conn.execute(
            "SELECT industry, COUNT(*) n FROM campaigns WHERE archived=0 GROUP BY industry")}
    out = []
    for i in ind.INDUSTRIES:
        k = i["key"]
        row = leads.get(k, {})
        if not row and not camps.get(k):
            continue
        total = row.get("leads") or 0
        contacted = row.get("contacted") or 0
        out.append({"key": k, "label": i["label"], "campaigns": camps.get(k, 0), "leads": total,
                    "hot": row.get("hot") or 0, "warm": row.get("warm") or 0,
                    "with_email": row.get("with_email") or 0, "with_phone": row.get("with_phone") or 0,
                    "contacted": contacted, "interested": row.get("interested") or 0,
                    "converted": row.get("converted") or 0, "dnc": row.get("dnc") or 0,
                    "hot_rate": round(100 * (row.get("hot") or 0) / total, 1) if total else 0,
                    "contact_rate": round(100 * contacted / total, 1) if total else 0,
                    "conversion_rate": round(100 * (row.get("converted") or 0) / contacted, 1) if contacted else 0,
                    "last_added": row.get("last_added")})
    out.sort(key=lambda r: (-r["leads"], r["label"]))
    return jsonify(out)


# ---------------------------------------------------- AI jobs (review, openers, planning)
@bp.route("/api/ai/review", methods=["POST"])
@require_api_key
def api_ai_review():
    """Rate every not-yet-reviewed lead in a campaign (background job)."""
    from core import ai_enricher
    d = request.json or {}
    cid = int(d.get("campaign_id") or 0)
    if not campaigns.get_campaign(cid):
        return jsonify({"error": "campaign not found"}), 404
    if not ai_enricher.is_available():
        return jsonify({"error": "Ollama isn't running. Start it with `ollama serve`."}), 503
    with db.connect() as conn:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM leads WHERE campaign_id=? AND ai_fit IS NULL AND qualification!='Unverified' "
            "AND do_not_contact=0 ORDER BY lead_score DESC LIMIT ?", (cid, int(d.get("limit") or 300)))]
    if not ids:
        return jsonify({"error": "Every lead in this campaign has already been rated."}), 409
    job = jobs.submit("ai_review", {"campaign_id": cid, "ids": ids})
    return (jsonify({"job_id": job, "leads": len(ids)}), 202) if job else (jsonify({"error": "Another job is running."}), 409)


@bp.route("/api/ai/openers", methods=["POST"])
@require_api_key
def api_ai_openers():
    """Write openers for chosen leads, or for a campaign's Hot (default) / Hot+Warm leads. Background job."""
    from core import ai_enricher
    d = request.json or {}
    if not ai_enricher.is_available():
        return jsonify({"error": "Ollama isn't running. Start it with `ollama serve`."}), 503
    if d.get("ids"):
        ids = [int(i) for i in d["ids"]][:200]
    else:
        quals = ("Hot", "Warm") if d.get("include_warm") else ("Hot",)
        with db.connect() as conn:
            ids = [r["id"] for r in conn.execute(
                f"SELECT id FROM leads WHERE campaign_id=? AND qualification IN ({','.join('?' * len(quals))}) "
                "AND COALESCE(ai_pitch,'')='' AND do_not_contact=0 ORDER BY lead_score DESC LIMIT ?",
                (int(d.get("campaign_id") or 0), *quals, int(d.get("limit") or 50)))]
    if not ids:
        return jsonify({"error": "No leads need an opener (they already have one, or none qualify)."}), 409
    job = jobs.submit("ai_openers", {"ids": ids})
    return (jsonify({"job_id": job, "leads": len(ids)}), 202) if job else (jsonify({"error": "Another job is running."}), 409)


@bp.route("/api/ai/plan", methods=["POST"])
@require_api_key
def api_ai_plan():
    """Pick the best places (and extra keywords) for a campaign instead of brute-forcing every city."""
    from core import ai_enricher
    d = request.json or {}
    c = campaigns.get_campaign(int(d.get("campaign_id") or 0))
    country = d.get("country") or ""
    cities = COUNTRY_CITY_LISTS.get(country)
    if not c or not cities:
        return jsonify({"error": "Choose a campaign and a country first"}), 400
    if not ai_enricher.is_available():
        return jsonify({"error": "Ollama isn't running. Start it with `ollama serve`."}), 503
    plan = ai_enricher.plan_places(c, country, [city for city, _ in cities], d.get("keywords") or [],
                                   int(d.get("n") or 15))
    if not plan["cities"]:
        return jsonify({"error": "The model didn't return usable places. Try again."}), 502
    return jsonify(dict(plan, model=ai_enricher.pick_model()))
