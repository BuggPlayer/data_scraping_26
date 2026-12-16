import json

import responses

from core import db, exporters, ingest
from tests.conftest import H, lead


def test_mutations_require_key(anon):
    client = anon
    assert client.post("/start", json={}).status_code == 401
    assert client.post("/start", json={}, headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post("/start", json={}, headers=H).status_code == 400   # authed, bad body


def test_healthz_and_metrics(client):
    assert client.get("/healthz").json["status"] == "ok"
    assert b"leadgen_leads" in client.get("/metrics").data


def test_status_endpoint_validation(client):
    lid, _ = ingest.ingest_lead(lead())
    assert client.post("/api/leads/99999/status", json={"call_status": "called"}, headers=H).status_code == 404
    assert client.post(f"/api/leads/{lid}/status", json={"call_status": "zzz"}, headers=H).status_code == 400
    assert client.post(f"/api/leads/{lid}/status", json={"do_not_contact": True, "reason": "asked"}, headers=H).status_code == 200
    assert db.get_lead_by_id(lid)["do_not_contact"] == 1
    client.post(f"/api/leads/{lid}/status", json={"do_not_contact": False}, headers=H)
    assert db.get_lead_by_id(lid)["do_not_contact"] == 0


def test_pagination_and_export_formats(client):
    for i in range(5):
        ingest.ingest_lead(lead(place_id=f"p{i}", business_name=f"B{i}", locality=f"L{i}"))
    j = client.get("/api/leads?page=1&limit=2").json
    assert j["total"] == 5 and len(j["items"]) == 2
    assert isinstance(client.get("/api/leads").json, list)     # legacy shape for dashboard
    assert client.get("/export/all?format=csv").data.startswith(b"id,")
    assert len(json.loads(client.get("/export/all?format=json").data)) == 5


def test_suppression_import_and_gdpr(client):
    ingest.ingest_lead(lead(place_id="a", email="x@acme.in", website="https://acme.in"))
    r = client.post("/api/suppression/import", data="email\nx@acme.in\nbad.com\n", headers=H)
    assert r.json["added"] == 2
    assert client.get("/export/all?format=json").json == []
    assert client.post("/api/gdpr/delete", json={"email": "x@acme.in"}, headers=H).json["deleted"] == 1


@responses.activate
def test_webhook_push_is_signed_and_idempotent(client):
    ingest.ingest_lead(lead(place_id="a", website="https://acme.in"))
    responses.add(responses.POST, "http://hook.test/in", status=200)
    rows = db.export_rows()
    out = exporters.push_webhook(rows, url="http://hook.test/in", secret="s")
    assert out == {"pushed": 1, "failed": 0}
    req = responses.calls[0].request
    assert req.headers["X-Signature"] == "sha256=" + exporters.sign(req.body, "s")
    assert exporters.push_webhook(rows, url="http://hook.test/in", secret="s") == {"pushed": 0, "failed": 0}


def test_schedule_crud(client):
    r = client.post("/api/schedules", json={"job_type": "scrape", "interval_hours": 24,
                                            "params": {"categories": ["plumber"], "locations": [], "sources": ["osm"],
                                                       "amc_mode": False, "find_emails": False}}, headers=H)
    assert r.status_code == 200
    assert len(client.get("/api/schedules", headers=H).json) == 1
    assert client.delete(f"/api/schedules/{r.json['id']}", headers=H).status_code == 200


def test_job_lifecycle_and_single_active(client):
    import threading
    from core import jobs
    gate = threading.Event()
    jobs.register("t", lambda p: gate.wait(5))
    j1 = jobs.submit("t", {})
    assert j1 and jobs.submit("t", {}) is None      # second concurrent job refused
    assert jobs.cancel(j1)
    gate.set()
    import time
    for _ in range(50):
        if not jobs.is_running():
            break
        time.sleep(0.1)
    assert not jobs.is_running()
    assert jobs.get_job(j1)["status"] in ("done", "cancelled", "error")


def test_full_scrape_pipeline_with_mocked_osm(client, monkeypatch):
    """/start -> job -> parallel enrichment -> validated ingest -> cross-source dedup -> API/export."""
    import time

    from core import osm_source
    fake = [
        {"place_id": "osm:node:1", "name": "Sharma Pharmacy", "formatted_phone_number": "+91 98765 43210",
         "website": "https://sharmapharmacy.in", "formatted_address": "MG Road, Pune", "business_status": "OPERATIONAL",
         "rating": 0, "user_ratings_total": 0, "url": "", "types": []},
        {"place_id": "osm:node:2", "name": "No Phone Chemist", "formatted_phone_number": "", "website": "",
         "formatted_address": "FC Road, Pune", "business_status": "", "rating": 0, "user_ratings_total": 0, "url": "", "types": []},
        {"place_id": "osm:node:3", "name": "", "formatted_phone_number": "", "website": "", "formatted_address": "",
         "business_status": "", "rating": 0, "user_ratings_total": 0, "url": "", "types": []},   # invalid -> rejected
    ]
    monkeypatch.setattr(osm_source, "search_places", lambda cat, loc: fake)
    r = client.post("/start", json={"sources": ["osm"], "custom_categories": ["pharmacy"],
                                    "custom_locations": ["Pune"], "find_emails": False}, headers=H)
    assert r.status_code == 200, r.json
    for _ in range(100):
        if client.get("/progress").json["status"] in ("completed", "error"):
            break
        time.sleep(0.1)
    assert client.get("/progress").json["status"] == "completed"
    j = client.get("/api/leads?page=1").json
    assert j["total"] == 2
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM rejects").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM lead_sources").fetchone()[0] == 2
    assert db.get_batches()[0]["lead_count"] == 2
