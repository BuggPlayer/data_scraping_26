"""
Persisted background jobs. Replaces the old in-memory global `progress` dict:
job state lives in the `jobs` table so it survives restarts, the
"is a run active?" check is lock-guarded (no race between two /start calls),
runs can be cancelled, and jobs interrupted by a crash/restart are flagged
and can be resumed from their stored params (upserts make re-runs idempotent).
"""

import json
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from core import db
from core.logging_conf import run_id_var

log = logging.getLogger(__name__)

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="job")
_lock = threading.Lock()
_runners = {}          # job type -> fn(params: dict)
_active_id = None
_cancel_flags = {}


class Cancelled(Exception):
    pass


def register(job_type: str, fn):
    _runners[job_type] = fn


class Progress:
    """Dict-like view of the active job (keeps the old progress["x"] = ... call
    sites working) that persists to the jobs table, throttled to ~1 write/s."""

    def __init__(self):
        self._state = {"status": "idle", "message": "", "percent": 0}
        self._job_id = None
        self._last_write = 0.0
        self._lock = threading.Lock()

    def bind(self, job_id):
        with self._lock:
            self._job_id = job_id
            self._state = {"status": "running", "message": "", "percent": 0, "started": time.time()}

    def __getitem__(self, k):
        return self._state[k]

    def __setitem__(self, k, v):
        self.update(**{k: v})

    def get(self, k, default=None):
        return self._state.get(k, default)

    def update(self, **kw):
        with self._lock:
            self._state.update(kw)
            terminal = kw.get("status") in ("completed", "error")
            now = time.monotonic()
            if self._job_id and (terminal or now - self._last_write >= 1.0):
                self._last_write = now
                self._persist(terminal)

    def _persist(self, terminal):
        st = self._state
        try:
            with db.connect() as conn:
                conn.execute(
                    "UPDATE jobs SET progress=?, message=?, "
                    "status=COALESCE(?, status), error=?, "
                    "finished_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE finished_at END WHERE id=?",
                    (st["percent"], st["message"],
                     {"completed": "done", "error": "error"}.get(st["status"]),
                     st["message"] if st["status"] == "error" else None,
                     1 if terminal else 0, self._job_id))
        except Exception:  # never let bookkeeping kill a scrape
            log.exception("failed to persist job progress")

    def snapshot(self):
        return dict(self._state, job_id=self._job_id)


progress = Progress()


def check_cancel():
    """Call inside loops; raises Cancelled if the active job was cancelled."""
    if _active_id and _cancel_flags.get(_active_id):
        raise Cancelled()


def init_jobs():
    """On startup: anything left queued/running was killed by a restart."""
    with db.connect() as conn:
        conn.execute("UPDATE jobs SET status='interrupted', finished_at=CURRENT_TIMESTAMP "
                     "WHERE status IN ('queued','running')")


def is_running() -> bool:
    return _active_id is not None


def submit(job_type: str, params: dict):
    """Start a job; returns job_id, or None if another job is already active."""
    global _active_id
    if job_type not in _runners:
        raise KeyError(job_type)
    with _lock:
        if _active_id is not None:
            return None
        job_id = uuid.uuid4().hex[:12]
        _active_id = job_id
        _cancel_flags[job_id] = False
    with db.connect() as conn:
        conn.execute("INSERT INTO jobs(id,type,params,status,started_at) VALUES (?,?,?,?,CURRENT_TIMESTAMP)",
                     (job_id, job_type, json.dumps(params), "running"))
    progress.bind(job_id)
    _executor.submit(_run, job_id, job_type, params)
    return job_id


def _run(job_id, job_type, params):
    global _active_id
    run_id_var.set(job_id)
    try:
        _runners[job_type](params)
        if progress["status"] == "running":  # runner returned without marking completion
            progress.update(status="completed", percent=100)
    except Cancelled:
        log.info("job cancelled")
        progress.update(status="error", message="Cancelled by user")
        _finish(job_id, "cancelled", "Cancelled by user")
    except Exception as e:
        log.exception("job failed")
        progress.update(status="error", message=str(e))
    finally:
        with _lock:
            _active_id = None
            _cancel_flags.pop(job_id, None)


def _finish(job_id, status, msg):
    with db.connect() as conn:
        conn.execute("UPDATE jobs SET status=?, message=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
                     (status, msg, job_id))


def cancel(job_id: str) -> bool:
    if _active_id == job_id:
        _cancel_flags[job_id] = True
        return True
    return False


def list_jobs(limit: int = 50):
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id,type,status,progress,message,error,created_at,started_at,finished_at "
            "FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,))]


def get_job(job_id: str):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(r) if r else None
