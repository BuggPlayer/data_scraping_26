import time

from core import ai_enricher, ai_review, campaigns, config, db
from core.ingest import ingest_lead
from tests.conftest import H, lead


def _wait(client, secs=15):
    for _ in range(int(secs * 10)):
        p = client.get("/progress").json
        if p["status"] in ("completed", "error"):
            return p
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def _lead(i, **kw):
    lid, _ = ingest_lead(lead(place_id=f"ai{i}", business_name=f"Biz {i}", locality=f"City{i}", **kw))
    return lid


def _camp(client, industry="", **kw):
    return client.post("/api/campaigns", json=dict({"name": f"C{time.time_ns()}", "industry": industry}, **kw), headers=H).json["id"]


def test_review_adds_bonus_sets_reason_and_only_runs_once(client, monkeypatch):
    cid = _camp(client)
    a, b = _lead(1, campaign_id=cid), _lead(2, campaign_id=cid)
    calls = []

    def fake(system, prompt, model="", timeout=180):
        calls.append(prompt)
        return {"results": [{"id": a, "fit": 100, "reason": "perfect", "industry": "healthcare"},
                            {"id": b, "fit": 0, "reason": "poor", "industry": "bogus"}]}
    monkeypatch.setattr(ai_enricher, "chat_json", fake)
    monkeypatch.setattr(ai_enricher, "is_available", lambda: True)
    before = {r["id"]: r["lead_score"] for r in db.export_rows(include_do_not_contact=True)}
    r = ai_review.review_leads(campaigns.get_campaign(cid), [a, b])
    assert r["reviewed"] == 2 and len(calls) == 1            # ONE model call for both leads
    la, lb = db.get_lead_by_id(a), db.get_lead_by_id(b)
    assert la["lead_score"] == before[a] + config.AI_FIT_MAX_POINTS and lb["lead_score"] == before[b]
    assert la["ai_fit"] == 100 and la["ai_reason"] == "perfect"
    assert la["industry"] == "healthcare"                     # mixed campaign + was 'other'/blank -> fixed
    assert lb["industry"] != "bogus"                          # invalid industry from the model is ignored
    again = ai_review.review_leads(campaigns.get_campaign(cid), [a, b])
    assert again["reviewed"] == 0 and len(calls) == 1         # already rated: no second call


def test_fixed_industry_campaign_keeps_its_industry(client, monkeypatch):
    cid = _camp(client, industry="real_estate")
    a = _lead(3, campaign_id=cid, industry="real_estate")
    monkeypatch.setattr(ai_enricher, "is_available", lambda: True)
    monkeypatch.setattr(ai_enricher, "chat_json", lambda *a_, **k: {"results": [{"id": a, "fit": 50, "reason": "ok", "industry": "healthcare"}]})
    ai_review.review_leads(campaigns.get_campaign(cid), [a])
    assert db.get_lead_by_id(a)["industry"] == "real_estate"


def test_review_degrades_when_ollama_is_off(client, monkeypatch):
    monkeypatch.setattr(ai_enricher, "is_available", lambda: False)
    a = _lead(4)
    r = ai_review.review_leads(campaigns.get_campaign(1), [a])
    assert r["reviewed"] == 0 and "Ollama" in r["error"] and db.get_lead_by_id(a)["ai_fit"] is None


def test_run_includes_ai_review_and_survives_model_garbage(client, monkeypatch):
    from core import osm_source
    monkeypatch.setattr(osm_source, "search_places", lambda c, loc, max_results=60: [
        {"place_id": "r1", "name": "Smile Dental", "formatted_phone_number": "+91 98200 11111", "website": "",
         "formatted_address": "Pune", "business_status": "OPERATIONAL"}])
    monkeypatch.setattr(ai_enricher, "is_available", lambda: True)
    monkeypatch.setattr(ai_enricher, "chat_json", lambda *a, **k: "not a dict")      # garbage from the model
    cid = _camp(client)
    body = {"campaign_id": cid, "keywords": ["dental"], "sources": ["osm"], "find_emails": False,
            "selected_cities": [{"country": "India", "city": "Pune"}]}
    assert client.post("/api/runs", json=body, headers=H).status_code == 201
    p = _wait(client)
    assert p["status"] == "completed" and "no usable ratings" in p["message"]       # run still succeeds
    assert client.get(f"/api/leads?page=1&campaign_id={cid}").json["total"] == 1


def test_review_endpoint_and_job(client, monkeypatch):
    cid = _camp(client)
    a = _lead(5, campaign_id=cid)
    monkeypatch.setattr(ai_enricher, "is_available", lambda: True)
    monkeypatch.setattr(ai_enricher, "chat_json", lambda *x, **k: {"results": [{"id": a, "fit": 80, "reason": "good", "industry": ""}]})
    r = client.post("/api/ai/review", json={"campaign_id": cid}, headers=H)
    assert r.status_code == 202 and r.json["leads"] == 1
    assert "rated 1" in _wait(client)["message"]
    assert client.post("/api/ai/review", json={"campaign_id": cid}, headers=H).status_code == 409   # nothing left


def test_bulk_openers_job_skips_existing_and_dnc(client, monkeypatch):
    cid = _camp(client)
    a, b, c = (_lead(i, campaign_id=cid) for i in (6, 7, 8))
    db.set_ai_pitch(b, "already written")
    db.set_do_not_contact(c, "asked")
    monkeypatch.setattr(ai_enricher, "is_available", lambda: True)
    monkeypatch.setattr(ai_enricher, "generate_pitch", lambda lead, sp="": f"Hi {lead['business_name']}")
    assert client.post("/api/ai/openers", json={"ids": [a, b, c]}, headers=H).status_code == 202
    assert "Wrote 1" in _wait(client)["message"]
    assert db.get_lead_by_id(a)["ai_pitch"] == "Hi Biz 6" and db.get_lead_by_id(b)["ai_pitch"] == "already written"
    assert not db.get_lead_by_id(c)["ai_pitch"]


def test_plan_places_only_returns_real_cities(client, monkeypatch):
    cid = _camp(client)
    monkeypatch.setattr(ai_enricher, "is_available", lambda: True)
    monkeypatch.setattr(ai_enricher, "chat_json", lambda *a, **k: {
        "cities": [{"city": "mumbai", "reason": "big market"}, {"city": "Atlantis", "reason": "made up"},
                   {"city": "Mumbai", "reason": "dup"}, {"city": "Jaipur", "reason": "handicrafts hub"}],
        "keywords": ["Art gallery", "gift shop"]})
    r = client.post("/api/ai/plan", json={"campaign_id": cid, "country": "India", "keywords": ["gift shop"]}, headers=H).json
    assert [c["city"] for c in r["cities"]] == ["Mumbai", "Jaipur"]       # real, de-duplicated, exact names
    assert r["keywords"] == ["Art gallery"]                               # excludes ones already chosen
    assert client.post("/api/ai/plan", json={"campaign_id": cid, "country": "Narnia"}, headers=H).status_code == 400


def test_prefers_fast_model(monkeypatch):
    monkeypatch.delenv("OLLAMA_EXTRACT_MODEL", raising=False)
    monkeypatch.setattr(ai_enricher, "installed_models", lambda: ["qwen2.5:14b-instruct", "llama3.1:latest", "qwen2.5:7b-instruct"])
    assert ai_enricher.pick_model() == "qwen2.5:7b-instruct"


# ------------------------------------------------------- run limits + progress shape
def test_limits_are_cost_aware(monkeypatch):
    from core.webapi import limits_ok
    free = {"cost_high": 0.0}
    paid = {"cost_high": 12.5}
    assert limits_ok(100, paid)[0] is True                       # small runs always fine
    ok, _ = limits_ok(1104, free)
    assert ok is True                                            # big but free: allowed (the case from the screenshot)
    ok, why = limits_ok(1104, paid)
    assert ok is False and "$12.50" in why and "MAX_COST_PER_RUN_USD" in why
    assert limits_ok(config.HARD_MAX_SEARCHES + 1, free)[0] is False


def test_plan_allows_large_free_run_and_blocks_large_paid_run(client):
    from core.locations import COUNTRY_CITY_LISTS
    cid = _camp(client)
    cities = [{"country": "India", "city": c} for c, _ in COUNTRY_CITY_LISTS["India"]]
    body = {"campaign_id": cid, "keywords": [f"kw{i}" for i in range(20)], "sources": ["osm"], "selected_cities": cities}
    p = client.post("/api/plan", json=body).json
    assert p["will_run"] > config.MAX_QUERIES_PER_RUN and p["within_cap"] is True      # OSM = free
    assert client.get("/api/usage").json["limits"]["text_search"] == config.TEXT_SEARCH_FREE_QUOTA_MONTHLY


def test_progress_snapshot_has_stage_counters(client, monkeypatch):
    from core import osm_source
    monkeypatch.setattr(osm_source, "search_places", lambda c, loc, max_results=60: [
        {"place_id": "pg1", "name": "Progress Co", "formatted_phone_number": "", "website": "",
         "formatted_address": "Pune", "business_status": "OPERATIONAL"}])
    monkeypatch.setattr(ai_enricher, "is_available", lambda: False)
    cid = _camp(client)
    client.post("/api/runs", json={"campaign_id": cid, "keywords": ["x"], "sources": ["osm"], "find_emails": False,
                                   "selected_cities": [{"country": "India", "city": "Pune"}]}, headers=H)
    p = _wait(client)
    assert p["stage"] == "done" and p["searches_total"] == 1 and p["new"] == 1 and p["started"] > 0


def test_osm_breaker_stops_after_repeated_failures(monkeypatch):
    from core import osm_source
    osm_source.reset_breaker()
    monkeypatch.setattr(osm_source, "geocode_location", lambda q: (0, 0, 1, 1))
    monkeypatch.setattr(osm_source, "_query_overpass", lambda q, context: None)
    for _ in range(osm_source.BREAKER_LIMIT):
        osm_source.search_places("x", {"query_string": "Q"})
    assert osm_source.breaker_open()
    calls = []
    monkeypatch.setattr(osm_source, "_query_overpass", lambda q, context: calls.append(1) or [])
    assert osm_source.search_places("x", {"query_string": "Q"}) == [] and not calls     # no more server calls
    osm_source.reset_breaker(); osm_source.osm_source_errors.clear()
    assert not osm_source.breaker_open()
