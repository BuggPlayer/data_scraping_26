import os


from core import auth, backup
from tests.conftest import H, lead

PW = "correct-horse-battery"


def _session(anon, email="boss@x.com", role="admin", password=PW):
    """Sign `anon` in as a (new) user; returns (client, csrf_header)."""
    if not any(u["email"] == email for u in auth.list_users()):
        auth.create_user(email, password, role)
    r = anon.post("/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.json
    return anon, {"X-CSRF-Token": anon.get("/api/me").json["csrf"]}


# ------------------------------------------------------------ gate + setup
def test_everything_requires_login(anon):
    assert anon.get("/api/leads?page=1").status_code == 401
    assert anon.get("/progress").status_code == 401
    assert anon.get("/metrics").status_code == 401
    assert anon.get("/healthz").status_code == 200                      # liveness stays public
    r = anon.get("/")
    assert r.status_code == 302 and "/setup" in r.headers["Location"]   # no users yet -> setup


def test_first_run_setup_creates_admin_then_closes(anon):
    assert anon.get("/setup").status_code == 200
    assert anon.post("/setup", json={"email": "a@b.co", "password": "short"}).status_code == 400
    r = anon.post("/setup", json={"email": "a@b.co", "password": PW, "name": "Ann"})
    assert r.status_code == 200 and anon.get("/api/me").json["user"]["role"] == "admin"
    assert anon.get("/setup").status_code == 302                         # closed once a user exists
    assert anon.get("/").status_code == 200


def test_login_wrong_password_and_throttle(anon):
    auth.create_user("u@x.com", PW, "member")
    assert anon.post("/login", json={"email": "u@x.com", "password": "nope"}).status_code == 401
    auth._fails.clear()
    for _ in range(auth.MAX_FAILS):
        anon.post("/login", json={"email": "u@x.com", "password": "bad"})
    assert anon.post("/login", json={"email": "u@x.com", "password": PW}).status_code == 429
    auth._fails.clear()


def test_pages_redirect_to_login_with_next(anon):
    auth.create_user("u@x.com", PW, "member")
    r = anon.get("/leads")
    assert r.status_code == 302 and r.headers["Location"].startswith("/login?next=")
    anon.post("/login", json={"email": "u@x.com", "password": PW, "next": "//evil.com"})  # open-redirect attempt
    assert anon.post("/login", json={"email": "u@x.com", "password": PW, "next": "//evil.com"}).json["next"] == "/"


# -------------------------------------------------------------- csrf + roles
def test_csrf_required_for_session_changes(anon):
    c, h = _session(anon, role="member")
    assert c.post("/api/campaigns", json={"name": "NoToken"}).status_code == 403
    assert c.post("/api/campaigns", json={"name": "WithToken"}, headers=h).status_code == 201


def test_viewer_is_read_only_member_cannot_admin(anon):
    v, vh = _session(anon, "v@x.com", "viewer")
    assert v.get("/api/leads?page=1").status_code == 200
    assert v.post("/api/campaigns", json={"name": "X"}, headers=vh).status_code == 403
    assert v.get("/api/users").status_code == 403
    from app import app
    m = app.test_client()
    m, mh = _session(m, "m@x.com", "member")
    assert m.post("/api/campaigns", json={"name": "Mine"}, headers=mh).status_code == 201
    assert m.get("/api/users").status_code == 403
    assert m.get("/api/audit").status_code == 403
    assert m.post("/api/gdpr/delete", json={"email": "a@b.c"}, headers=mh).status_code == 403
    assert m.get("/team").status_code == 403


def test_admin_manages_team_and_last_admin_protected(anon):
    c, h = _session(anon)
    r = c.post("/api/users", json={"email": "new@x.com", "password": PW, "role": "viewer"}, headers=h)
    assert r.status_code == 201 and "password_hash" not in r.json
    assert c.post("/api/users", json={"email": "new@x.com", "password": PW}, headers=h).status_code == 400
    me = c.get("/api/me").json["user"]["id"]
    assert c.patch(f"/api/users/{me}", json={"role": "member"}, headers=h).status_code == 400   # last admin
    assert c.patch(f"/api/users/{me}", json={"active": False}, headers=h).status_code == 400
    uid = r.json["id"]
    c.patch(f"/api/users/{uid}", json={"active": False}, headers=h)
    from app import app
    assert app.test_client().post("/login", json={"email": "new@x.com", "password": PW}).status_code == 401


def test_change_own_password(anon):
    c, h = _session(anon)
    assert c.post("/api/me/password", json={"current": "wrong", "new": "another-long-pass"}, headers=h).status_code == 400
    assert c.post("/api/me/password", json={"current": PW, "new": "another-long-pass"}, headers=h).status_code == 200
    from app import app
    assert app.test_client().post("/login", json={"email": "boss@x.com", "password": "another-long-pass"}).status_code == 200


def test_api_key_still_works_without_csrf(client):
    assert client.post("/api/campaigns", json={"name": "ViaKey"}, headers=H).status_code == 201
    assert client.get("/api/me").json["user"]["via"] == "key"


# --------------------------------------------------------- audit + headers
def test_audit_trail_records_actor(anon):
    c, h = _session(anon)
    c.post("/api/campaigns", json={"name": "Audited"}, headers=h)
    items = c.get("/api/audit").json["items"]
    assert any(i["action"] == "POST /api/campaigns" and i["actor"] == "boss@x.com" for i in items)
    assert any(i["action"] == "login" for i in items)


def test_security_headers_and_cookie_flags(anon):
    r = anon.get("/healthz")
    assert r.headers["X-Frame-Options"] == "DENY" and "default-src 'self'" in r.headers["Content-Security-Policy"]
    auth.create_user("u@x.com", PW, "member")
    r = anon.post("/login", json={"email": "u@x.com", "password": PW})
    cookie = r.headers["Set-Cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie


# ------------------------------------------------------------------ backups
def test_backup_create_list_prune_download(client):
    from core.ingest import ingest_lead
    ingest_lead(lead(place_id="bk1"))
    b = client.post("/api/backups", headers=H).json
    assert b["kind"] == "manual" and b["size"] > 0
    import sqlite3
    conn = sqlite3.connect(backup.path_for(b["name"]))
    assert conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 1
    conn.close()
    assert client.get(f"/api/backups/{b['name']}").status_code == 200
    assert client.get("/api/backups/..%2F..%2Fetc%2Fpasswd").status_code == 404
    assert backup.path_for("../x.db") is None
    for i in range(backup.KEEP_AUTO + 3):
        n = f"leads-20200101-0000{i:02d}-auto.db"
        open(os.path.join(backup.backup_dir(), n), "wb").write(b"x")
    backup.create_backup("auto")
    assert len([x for x in backup.list_backups() if x["kind"] == "auto"]) == backup.KEEP_AUTO


def test_backup_due_logic(client):
    for f in os.listdir(backup.backup_dir()):
        os.remove(os.path.join(backup.backup_dir(), f))
    assert backup.run_if_due() is True          # nothing yet -> takes one
    assert backup.run_if_due() is False         # fresh -> does not


def test_healthz_reports_checks(anon):
    j = anon.get("/healthz").json
    assert j["status"] == "ok" and j["checks"]["database"] == "ok" and j["checks"]["disk_free_mb"] > 0


# --------------------------------------------------------------- industries
def test_industry_classification_and_campaign_inheritance(client, monkeypatch):
    from core import industries, osm_source
    assert industries.classify("Dental clinic") == "healthcare"
    assert industries.classify("Wedding planner") == "events_media"
    assert industries.classify("zzz qqq") == "other"
    monkeypatch.setattr(osm_source, "search_places", lambda c, loc, max_results=60: [
        {"place_id": "i1", "name": "Smile Dental", "formatted_phone_number": "", "website": "",
         "formatted_address": "Pune", "business_status": "OPERATIONAL"}])
    # a mixed-industry campaign classifies each lead from its own business type
    cid = client.post("/api/campaigns", json={"name": "Mixed", "template": "custom"}, headers=H).json["id"]
    body = {"campaign_id": cid, "keywords": ["dental clinic"], "sources": ["osm"], "find_emails": False,
            "selected_cities": [{"country": "India", "city": "Pune"}]}
    client.post("/api/runs", json=body, headers=H)
    import time
    for _ in range(100):
        if client.get("/progress").json["status"] == "completed":
            break
        time.sleep(0.1)
    assert client.get("/api/leads?page=1&industry=healthcare").json["total"] == 1
    # a campaign with a fixed industry stamps its leads
    cid2 = client.post("/api/campaigns", json={"name": "Gifts", "template": "handicraft_gifting"}, headers=H).json["id"]
    assert client.get(f"/api/campaigns/{cid2}").json["industry"] == "gifting_handicrafts"
    stats = {r["key"]: r for r in client.get("/api/industries").json}
    assert stats["healthcare"]["leads"] == 1 and "gifting_handicrafts" in stats
    assert client.patch(f"/api/campaigns/{cid2}", json={"industry": "bogus"}, headers=H).json["industry"] == ""


def test_new_pages_render_for_admin(anon):
    c, h = _session(anon)
    for url in ("/industries", "/team", "/audit", "/settings", "/"):
        assert c.get(url).status_code == 200, url
