"""Authentication for the web app: sessions for people, API key for scripts.

Every request passes through `guard`:
  * X-API-Key (the API_KEY in .env)  -> treated as an admin service account, no CSRF needed
  * signed session cookie            -> the user's role applies; changes need the CSRF token
  * anything else                    -> pages redirect to /login, API calls get 401
"""

import hmac
import os
import secrets
from datetime import timedelta
from urllib.parse import urlparse

from flask import Blueprint, g, jsonify, redirect, render_template, request, session

from core import auth, db

bp = Blueprint("auth", __name__)

PUBLIC = ("/healthz", "/login", "/logout", "/setup")
ADMIN_ONLY = ("/api/users", "/api/gdpr", "/api/backups", "/api/audit", "/team", "/audit")
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
VIEWER_OK = ("/api/me/password", "/api/plan")   # POSTs that only compute or change the viewer's own account
API_PREFIXES = ("/api/", "/export/", "/progress", "/metrics", "/start", "/indiamart/")


def secret_key() -> str:
    """SECRET_KEY from the environment, else a random key generated once and kept in the data dir."""
    env = os.environ.get("SECRET_KEY")
    if env:
        return env
    path = os.path.join(db.DATA_DIR, ".secret_key")
    if os.path.exists(path):
        return open(path).read().strip()
    key = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key)
    return key


def _is_api(path: str) -> bool:
    return path.startswith(API_PREFIXES)


def _service_user():
    return {"id": 0, "email": "api-key", "name": "API key", "role": "admin", "via": "key"}


def _deny():
    if _is_api(request.path):
        return jsonify({"error": "unauthorized", "login": "/login"}), 401
    if auth.count_users() == 0:
        return redirect("/setup")
    return redirect("/login?next=" + request.full_path.rstrip("?"))


def _safe_next(target: str) -> str:
    p = urlparse(target or "")
    return target if target.startswith("/") and not target.startswith("//") and not p.netloc else "/"


def init_app(app):
    app.secret_key = secret_key()
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=int(os.environ.get("SESSION_HOURS", "12"))))
    app.register_blueprint(bp)

    @app.before_request
    def guard():
        p = request.path
        g.user = None
        if p.startswith("/static/") or p in PUBLIC:
            return None
        supplied = request.headers.get("X-API-Key") or request.args.get("api_key", "")
        expected = os.environ.get("API_KEY", "")
        if expected and supplied and hmac.compare_digest(supplied.encode(), expected.encode()):
            g.user = _service_user()
            return None
        if os.environ.get("ALLOW_INSECURE_NO_AUTH") == "1":
            g.user = dict(_service_user(), email="local-dev")
            return None
        uid = session.get("uid")
        user = auth.get_user(uid) if uid else None
        if not user or not user["active"]:
            session.clear()
            return _deny()
        user["via"] = "session"
        g.user = user
        if request.method in MUTATING:
            token = request.headers.get("X-CSRF-Token", "")
            if not token or not hmac.compare_digest(token, session.get("csrf", "")):
                return jsonify({"error": "Your session expired. Reload the page and try again."}), 403
            if user["role"] == "viewer" and p not in VIEWER_OK:
                return jsonify({"error": "Your account is read-only."}), 403
        if p.startswith(ADMIN_ONLY) and user["role"] != "admin":
            return (jsonify({"error": "Admins only."}), 403) if _is_api(p) else (render_template("notfound.html", active=""), 403)
        return None

    @app.after_request
    def harden(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
        if os.environ.get("COOKIE_SECURE") == "1":
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.path.startswith("/api/") or request.path in ("/progress",):
            resp.headers.setdefault("Cache-Control", "no-store")
        # audit trail for every successful change
        if request.method in MUTATING and g.get("user") and resp.status_code < 400 and request.path not in ("/login", "/setup"):
            try:
                db.audit(f"{request.method} {request.path}", f"status={resp.status_code}", g.user["email"])
            except Exception:
                pass
        return resp

    @app.context_processor
    def inject():
        user = g.get("user")
        if user and user.get("via") == "session" and "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        return {"me": user, "csrf_token": session.get("csrf", "")}


# ------------------------------------------------------------------- pages
@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if auth.count_users() == 0:
            return redirect("/setup")
        return render_template("login.html", next=_safe_next(request.args.get("next", "/")))
    d = request.get_json(silent=True) or request.form
    email, pw = (d.get("email") or "").strip().lower(), d.get("password") or ""
    key = f"{request.remote_addr}|{email}"
    if auth.throttled(key):
        db.audit("login_throttled", email, email)
        return jsonify({"error": "Too many failed attempts. Wait 10 minutes and try again."}), 429
    user = auth.authenticate(email, pw)
    if not user:
        auth.record_failure(key)
        db.audit("login_failed", email, email)
        return jsonify({"error": "Wrong email or password."}), 401
    auth.clear_failures(key)
    session.clear()
    session.permanent = True
    session["uid"] = user["id"]
    session["csrf"] = secrets.token_urlsafe(24)
    db.audit("login", "", user["email"])
    return jsonify({"ok": True, "next": _safe_next(d.get("next", "/"))})


@bp.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    return redirect("/login")


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    """First-run only: create the initial admin. Closed once any user exists."""
    if auth.count_users() > 0:
        return redirect("/login")
    if request.method == "GET":
        return render_template("setup.html")
    d = request.get_json(silent=True) or request.form
    try:
        uid = auth.create_user(d.get("email", ""), d.get("password", ""), "admin", d.get("name", ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    session.clear()
    session.permanent = True
    session["uid"] = uid
    session["csrf"] = secrets.token_urlsafe(24)
    db.audit("setup_admin", d.get("email", ""), d.get("email", ""))
    return jsonify({"ok": True, "next": "/"})


@bp.route("/api/me")
def me():
    u = g.user
    if u.get("via") == "session" and "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return jsonify({"user": {k: u.get(k) for k in ("id", "email", "name", "role", "via")}, "csrf": session.get("csrf", "")})


@bp.route("/api/me/password", methods=["POST"])
def my_password():
    if g.user.get("via") != "session":
        return jsonify({"error": "Only signed-in users have a password"}), 400
    d = request.get_json(silent=True) or {}
    try:
        auth.change_own_password(g.user["id"], d.get("current", ""), d.get("new", ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True})
