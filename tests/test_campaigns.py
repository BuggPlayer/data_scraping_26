import time

import responses

from core import campaigns, db, scoring
from tests.conftest import H


def _wait(client, secs=15):
    for _ in range(int(secs * 10)):
        if client.get("/progress").json["status"] in ("completed", "error"):
            return client.get("/progress").json
        time.sleep(0.1)
    raise AssertionError("run did not finish")


def _mk(client, name="Gifts", template="handicraft_gifting"):
    r = client.post("/api/campaigns", json={"name": name, "template": template}, headers=H)
    assert r.status_code == 201, r.json
    return r.json["id"]


def _fake_osm(monkeypatch, places):
    from core import osm_source
    monkeypatch.setattr(osm_source, "search_places", lambda cat, loc, max_results=60: places)


def _place(pid, name, phone="", website=""):
    return {"place_id": pid, "name": name, "formatted_phone_number": phone, "website": website,
            "formatted_address": "Pune", "business_status": "OPERATIONAL"}


BODY = {"keywords": ["gift shop"], "sources": ["osm"], "find_emails": False,
        "selected_cities": [{"country": "India", "city": "Pune"}]}


def test_legacy_campaign_exists_and_cannot_be_archived(client):
    assert campaigns.get_campaign(1)["name"].startswith("Legacy")
    assert client.delete("/api/campaigns/1", headers=H).status_code == 400


def test_campaign_crud_and_duplicate_name(client, anon):
    cid = _mk(client)
    assert client.post("/api/campaigns", json={"name": "gifts"}, headers=H).status_code == 400
    assert anon.post("/api/campaigns", json={"name": "x"}).status_code == 401
    assert client.patch(f"/api/campaigns/{cid}", json={"goal": "sell"}, headers=H).json["goal"] == "sell"


def test_run_then_search_memory_skips_repeat(client, monkeypatch):
    _fake_osm(monkeypatch, [_place("n1", "Artisan Gifts", "+91 98200 11111"), _place("n2", "Craft Corner")])
    cid = _mk(client)
    body = dict(BODY, campaign_id=cid)

    plan = client.post("/api/plan", json=body).json
    assert plan["new"] == 1 and plan["will_run"] == 1

    r = client.post("/api/runs", json=body, headers=H)
    assert r.status_code == 201
    assert _wait(client)["status"] == "completed"

    run = client.get(f"/api/runs/{r.json['batch_id']}").json
    assert (run["new_count"], run["dup_count"], run["status"]) == (2, 0, "done")
    assert run["freshness"] == "fresh" and len(run["searches"]) == 1

    # same search again: memory says it's done, so nothing runs
    plan2 = client.post("/api/plan", json=body).json
    assert plan2["done"] == 1 and plan2["will_run"] == 0
    again = client.post("/api/runs", json=body, headers=H)
    assert again.status_code == 409 and "already searched" in again.json["error"]
    # explicit override runs it and every result is reported as a duplicate
    forced = client.post("/api/runs", json=dict(body, mode="all"), headers=H)
    assert forced.status_code == 201
    _wait(client)
    run2 = client.get(f"/api/runs/{forced.json['batch_id']}").json
    assert (run2["new_count"], run2["dup_count"]) == (0, 2)
    events = client.get(f"/api/duplicates/events?run_id={forced.json['batch_id']}").json
    assert len(events) == 2 and all(e["reason"] for e in events)


def test_cross_source_duplicate_reason(client, monkeypatch):
    cid = _mk(client)
    _fake_osm(monkeypatch, [_place("a1", "Shree Gifts", "+91 98200 22222", "https://shree.in")])
    client.post("/api/runs", json=dict(BODY, campaign_id=cid), headers=H); _wait(client)
    _fake_osm(monkeypatch, [_place("b9", "Shree Gift House", "+91 98200 22222", "https://shree.in")])
    r = client.post("/api/runs", json=dict(BODY, campaign_id=cid, keywords=["souvenir shop"]), headers=H)
    _wait(client)
    ev = client.get(f"/api/duplicates/events?run_id={r.json['batch_id']}").json
    assert ev and ev[0]["reason"] == "same website"
    assert client.get("/api/leads?page=1&campaign_id=%d" % cid).json["total"] == 1


def test_stale_searches_rerun(client, monkeypatch):
    cid = _mk(client)
    campaigns.log_search(cid, "old", "osm", "gift shop", "Pune, Maharashtra, India", 5, 5)
    with db.connect() as c:
        c.execute("UPDATE search_log SET searched_at = datetime('now','-45 days')")
    p = client.post("/api/plan", json=dict(BODY, campaign_id=cid)).json
    assert p["stale"] == 1 and p["will_run"] == 1
    assert client.post("/api/plan", json=dict(BODY, campaign_id=cid, mode="new_only")).json["will_run"] == 0


def test_campaign_scoring_profile_changes_outcome():
    biz = {"formatted_phone_number": "1", "website": "", "business_status": "OPERATIONAL"}
    saas = scoring.score_with_profile(biz, "Acme", "gift", "", {})
    gifting = scoring.score_with_profile(biz, "Acme Handmade", "gift", "", {"no_website": 0, "phone_no_website_bonus": 0,
                                         "keywords": [{"words": ["handmade"], "points": 15}]})
    assert saas > 45 and gifting < saas and scoring.qualify_with(saas, scoring.merge_profile()) == "Hot"


def test_leads_filters_by_campaign_and_bulk_actions(client):
    from core.ingest import ingest_lead
    a, b = _mk(client, "A"), _mk(client, "B")
    from tests.conftest import lead
    l1, _ = ingest_lead(lead(place_id="1", business_name="One Co", campaign_id=a))
    ingest_lead(lead(place_id="2", business_name="Two Ltd", campaign_id=b, locality="Delhi"))
    assert client.get(f"/api/leads?page=1&campaign_id={a}").json["total"] == 1
    assert client.post("/api/leads/bulk", json={"ids": [l1], "action": "move", "value": b}, headers=H).json["updated"] == 1
    assert client.get(f"/api/leads?page=1&campaign_id={b}").json["total"] == 2
    client.post("/api/leads/bulk", json={"ids": [l1], "action": "dnc"}, headers=H)
    assert db.get_lead_by_id(l1)["do_not_contact"] == 1
    assert client.post("/api/leads/bulk", json={"ids": [l1], "action": "call_status", "value": "bogus"}, headers=H).status_code == 400


def test_merge_duplicate_group(client):
    with db.connect() as c:
        for i, nm in ((1, "Same Biz"), (2, "Same Biz Pvt")):
            c.execute("INSERT INTO leads(place_id,business_name,locality,domain,campaign_id,lead_score) VALUES (?,?,?,?,1,5)",
                      (f"p{i}", nm, "Pune", "same.com"))
    g = client.get("/api/duplicates/groups").json
    assert len(g) == 1 and len(g[0]["leads"]) == 2
    ids = [x["id"] for x in g[0]["leads"]]
    assert client.post("/api/duplicates/merge", json={"keep": ids[0], "remove": ids[1:]}, headers=H).json["merged"] == 1
    assert client.get("/api/duplicates/groups").json == []


def test_branches_in_different_cities_are_not_duplicate_groups(client):
    with db.connect() as c:
        for i, city in ((1, "Pune"), (2, "Delhi")):
            c.execute("INSERT INTO leads(place_id,business_name,locality,domain,campaign_id) VALUES (?,?,?,?,1)",
                      (f"p{i}", "Chain", city, "chain.com"))
    assert client.get("/api/duplicates/groups").json == []


@responses.activate
def test_web_source_reads_jsonld_and_selectors(monkeypatch):
    from core import web_source
    monkeypatch.setattr(web_source, "is_safe_url", lambda u: True)
    monkeypatch.setattr(web_source, "_robots_ok", lambda u: True)
    ld = '<script type="application/ld+json">{"@type":"Store","name":"Acme Gifts","telephone":"+91 98200 11111","url":"https://acme.in"}</script>'
    responses.add(responses.GET, "https://dir.test/one", body=f"<html><head>{ld}</head></html>")
    out = web_source.scrape_url("https://dir.test/one")
    assert out[0]["name"] == "Acme Gifts" and out[0]["website"] == "https://acme.in"
    page1 = '<div class=c><b class=n>Foo</b><a class=w href="/x">s</a></div><a class=nx href="/p2">next</a>'
    page2 = '<div class=c><b class=n>Bar</b></div>'
    responses.add(responses.GET, "https://dir.test/list", body=page1)
    responses.add(responses.GET, "https://dir.test/p2", body=page2)
    sel = {"item": ".c", "name": ".n", "website": "a.w@href", "next": "a.nx@href"}
    names = [r["name"] for r in web_source.scrape_url("https://dir.test/list", sel)]
    assert names == ["Foo", "Bar"]


def test_web_source_blocks_private_urls():
    import pytest
    from core import web_source
    with pytest.raises(ValueError):
        web_source.fetch_html("http://127.0.0.1:8000/admin")


def test_pages_render(client):
    cid = _mk(client)
    for url in ("/", "/leads", "/duplicates", "/settings", f"/campaigns/{cid}", f"/campaigns/{cid}/new-run"):
        assert client.get(url).status_code == 200, url
    assert client.get("/campaigns/9999").status_code == 404
    assert client.get("/api/meta").json["templates"]["saas_prospects"]["label"]


# ------------------------------------------------------------- local AI + schedules
def test_ai_guard_drops_invented_fields():
    from core import web_source
    text = "Pink City Crafts handmade gifts. Call +91 98290 12345 or sales@pink.in"
    items = [{"name": "Pink City Crafts", "phone": "+91 98290 12345", "email": "sales@pink.in", "website": "https://fake.com"},
             {"name": "Ghost Co", "phone": "+91 11111 22222"},
             {"name": "Pink City Crafts", "phone": "+91 99999 00000", "email": "made@up.com"}]
    out = web_source._verify_ai(items, text, set(), "u")
    assert len(out) == 2                                   # "Ghost Co" isn't on the page
    assert out[0]["formatted_phone_number"] and out[0]["email"] == "sales@pink.in" and out[0]["website"] == ""
    assert out[1]["formatted_phone_number"] == "" and out[1]["email"] == ""


def test_selector_normalisation():
    from core.webapi import _norm_selectors
    n = _norm_selectors({"item": ".c", "website": "a.visit[href]", "next": "a.nx", "name": "h3"})
    assert n["website"] == "a.visit@href" and n["next"] == "a.nx@href" and n["name"] == "h3"


def test_ai_keywords_endpoint(client, monkeypatch):
    from core import ai_enricher
    cid = _mk(client)
    monkeypatch.setattr(ai_enricher, "is_available", lambda: False)
    assert client.post("/api/ai/keywords", json={"campaign_id": cid}, headers=H).status_code == 503
    monkeypatch.setattr(ai_enricher, "is_available", lambda: True)
    monkeypatch.setattr(ai_enricher, "chat_json", lambda *a, **k: {"keywords": ["Gift shop", "Candle shop", "Candle shop", "Florist"]})
    r = client.post("/api/ai/keywords", json={"campaign_id": cid, "existing": ["gift shop"]}, headers=H)
    assert r.json["keywords"] == ["Candle shop", "Florist"]       # de-duplicated, excludes existing


def test_ai_extraction_used_when_no_structured_data(monkeypatch):
    from core import ai_enricher, web_source
    monkeypatch.setattr(web_source, "fetch_html", lambda *a, **k: (
        "<html><body><h1>Suppliers</h1><div><h3>Rajasthan Arts</h3><p>Brass decor made in Jaipur by artisans. "
        "Call +91 98290 12345 today for wholesale pricing and catalogue details.</p></div></body></html>"))
    monkeypatch.setattr(ai_enricher, "extract_businesses",
                        lambda text, url="": [{"name": "Rajasthan Arts", "phone": "+91 98290 12345"}])
    out = web_source.scrape_url("https://dir.test/x", ai=True)
    assert out[0]["name"] == "Rajasthan Arts" and out[0]["formatted_phone_number"]


def test_recurring_search_fires_and_respects_memory(client, monkeypatch):
    from core import scheduler
    _fake_osm(monkeypatch, [_place("s1", "Sched Gifts", "+91 98200 33333")])
    cid = _mk(client)
    r = client.post(f"/api/campaigns/{cid}/schedules", json={"request": dict(BODY), "every_days": 7}, headers=H)
    assert r.status_code == 201
    assert len(client.get(f"/api/campaigns/{cid}/schedules", headers=H).json) == 1
    with db.connect() as c:
        c.execute("UPDATE schedules SET next_run='2000-01-01 00:00:00'")
    assert len(scheduler.run_due()) == 1
    _wait(client)
    assert client.get(f"/api/leads?page=1&campaign_id={cid}").json["total"] == 1
    # next tick: the search is fresh, so nothing is due and nothing runs again
    with db.connect() as c:
        c.execute("UPDATE schedules SET next_run='2000-01-01 00:00:00'")
    scheduler.run_due()
    assert len(campaigns.list_runs(cid)) == 1
    assert client.get("/api/schedules", headers=H).json[0]["next_run"] > "2001"


def test_schedule_with_bad_request_rejected(client):
    cid = _mk(client)
    r = client.post(f"/api/campaigns/{cid}/schedules", json={"request": {"sources": ["osm"]}}, headers=H)
    assert r.status_code == 400


def test_contacts_import_matches_and_dedupes(client):
    from tests.conftest import lead
    from core.ingest import ingest_lead
    ingest_lead(lead(place_id="m1", business_name="Acme Plumbing Pvt Ltd"))
    csv_text = ("First Name,Last Name,Title,Company,LinkedIn URL,Email,Phone\n"
                "Asha,Rao,Owner,Acme Plumbing,https://li/asha,asha@acme.in,\n"
                "Bo,Lee,CEO,Brand New Co,,bo@new.co,\n,,,,,,\n")
    r = client.post("/api/contacts/import?campaign_id=1", data=csv_text, headers=H).json
    assert (r["matched"], r["new_leads"], r["skipped_existing"]) == (1, 1, 0)
    r2 = client.post("/api/contacts/import?campaign_id=1", data=csv_text, headers=H).json
    assert r2["skipped_existing"] == 2                                   # re-import adds nothing
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) n FROM contacts").fetchone()["n"] == 2
    assert client.post("/api/contacts/import", data="a,b\n1,2\n", headers=H).status_code == 400
