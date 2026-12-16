"""Consistent SQLite backups (uses SQLite's online backup API, safe while the app is running)."""

import logging
import os
import sqlite3
import time
from datetime import datetime

from core import db

log = logging.getLogger(__name__)
KEEP_AUTO = int(os.environ.get("BACKUP_KEEP", "14"))
INTERVAL_HOURS = float(os.environ.get("BACKUP_INTERVAL_HOURS", "24"))


def backup_dir() -> str:
    d = os.path.join(db.DATA_DIR, "backups")
    os.makedirs(d, exist_ok=True)
    return d


def create_backup(kind: str = "manual") -> dict:
    kind = kind if kind in ("manual", "auto") else "manual"
    name = f"leads-{datetime.now():%Y%m%d-%H%M%S}-{kind}.db"
    path = os.path.join(backup_dir(), name)
    src = sqlite3.connect(db.DB_PATH, timeout=30)
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.chmod(path, 0o600)
    if kind == "auto":
        _prune()
    log.info("backup written: %s", name)
    return _info(name)


def _info(name: str) -> dict:
    p = os.path.join(backup_dir(), name)
    st = os.stat(p)
    return {"name": name, "kind": "auto" if name.endswith("-auto.db") else "manual",
            "size": st.st_size, "created": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "age_hours": round((time.time() - st.st_mtime) / 3600, 1)}


def list_backups() -> list:
    names = [n for n in os.listdir(backup_dir()) if n.startswith("leads-") and n.endswith(".db")]
    return sorted((_info(n) for n in names), key=lambda b: b["name"], reverse=True)


def _prune():
    autos = [b for b in list_backups() if b["kind"] == "auto"]
    for old in autos[KEEP_AUTO:]:
        try:
            os.remove(os.path.join(backup_dir(), old["name"]))
        except OSError:
            pass


def latest_age_hours():
    b = list_backups()
    return b[0]["age_hours"] if b else None


def run_if_due() -> bool:
    age = latest_age_hours()
    if age is None or age >= INTERVAL_HOURS:
        try:
            create_backup("auto")
            return True
        except Exception:
            log.exception("automatic backup failed")
    return False


def path_for(name: str):
    """Safe lookup (no path traversal)."""
    if name != os.path.basename(name) or not name.startswith("leads-") or not name.endswith(".db"):
        return None
    p = os.path.join(backup_dir(), name)
    return p if os.path.isfile(p) else None
