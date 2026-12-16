"""Users, roles and passwords. Roles:
  admin  - everything, including team management, audit log, backups, GDPR erasure
  member - create campaigns, run searches, work leads, export
  viewer - read-only (can look at leads and export)"""

import re
import time

from werkzeug.security import check_password_hash, generate_password_hash

from core import db

ROLES = ("admin", "member", "viewer")
MIN_PASSWORD = 10
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DUMMY = generate_password_hash("not-a-real-password", method="pbkdf2:sha256")


def _pub(r):
    d = dict(r)
    d.pop("password_hash", None)
    return d


def check_password_strength(pw: str):
    if len(pw or "") < MIN_PASSWORD:
        raise ValueError(f"Password must be at least {MIN_PASSWORD} characters")
    if (pw or "").lower() in ("password123", "1234567890", "qwertyuiop", "letmein123"):
        raise ValueError("That password is too common")


def create_user(email: str, password: str, role: str = "member", name: str = "") -> int:
    email = (email or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise ValueError("Enter a valid email address")
    if role not in ROLES:
        raise ValueError("Role must be admin, member or viewer")
    check_password_strength(password)
    with db.connect() as conn:
        if conn.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            raise ValueError("A user with that email already exists")
        return conn.execute(
            "INSERT INTO users(email,name,role,password_hash) VALUES (?,?,?,?)",
            (email, (name or "").strip(), role, generate_password_hash(password, method="pbkdf2:sha256"))).lastrowid


def authenticate(email: str, password: str):
    """Returns the user dict, or None. Does equivalent work for unknown emails (timing)."""
    email = (email or "").strip().lower()
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not r:
        check_password_hash(_DUMMY, password or "")
        return None
    if not check_password_hash(r["password_hash"], password or "") or not r["active"]:
        return None
    with db.connect() as conn:
        conn.execute("UPDATE users SET last_login=CURRENT_TIMESTAMP WHERE id=?", (r["id"],))
    return _pub(r)


def get_user(uid: int):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return _pub(r) if r else None


def list_users():
    with db.connect() as conn:
        return [_pub(r) for r in conn.execute("SELECT * FROM users ORDER BY created_at")]


def count_users() -> int:
    with db.connect() as conn:
        return conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]


def _active_admins(conn, excluding: int = 0) -> int:
    return conn.execute("SELECT COUNT(*) c FROM users WHERE role='admin' AND active=1 AND id!=?",
                        (excluding,)).fetchone()["c"]


def update_user(uid: int, role: str = None, active: bool = None, password: str = None, name: str = None):
    with db.connect() as conn:
        cur = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not cur:
            raise ValueError("User not found")
        if role is not None and role not in ROLES:
            raise ValueError("Role must be admin, member or viewer")
        loses_admin = cur["role"] == "admin" and cur["active"] and (
            (role is not None and role != "admin") or (active is not None and not active))
        if loses_admin and _active_admins(conn, excluding=uid) == 0:
            raise ValueError("You can't remove the last active admin")
        if role is not None:
            conn.execute("UPDATE users SET role=? WHERE id=?", (role, uid))
        if active is not None:
            conn.execute("UPDATE users SET active=? WHERE id=?", (1 if active else 0, uid))
        if name is not None:
            conn.execute("UPDATE users SET name=? WHERE id=?", (name.strip(), uid))
        if password is not None:
            check_password_strength(password)
            conn.execute("UPDATE users SET password_hash=? WHERE id=?",
                         (generate_password_hash(password, method="pbkdf2:sha256"), uid))


def change_own_password(uid: int, current: str, new: str):
    with db.connect() as conn:
        r = conn.execute("SELECT password_hash FROM users WHERE id=?", (uid,)).fetchone()
    if not r or not check_password_hash(r["password_hash"], current or ""):
        raise ValueError("Your current password is wrong")
    update_user(uid, password=new)


# ---- tiny in-memory login throttle (per IP+email): 6 failures / 10 minutes
_fails = {}
WINDOW, MAX_FAILS = 600, 6


def throttled(key: str) -> bool:
    now = time.time()
    hits = [t for t in _fails.get(key, []) if now - t < WINDOW]
    _fails[key] = hits
    return len(hits) >= MAX_FAILS


def record_failure(key: str):
    _fails.setdefault(key, []).append(time.time())


def clear_failures(key: str):
    _fails.pop(key, None)
