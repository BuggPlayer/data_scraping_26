"""Tiny in-process scheduler: recurring jobs stored in the `schedules` table
(interval-based). Fires through core.jobs.submit so it obeys the one-active-job rule;
if busy it simply tries again on the next tick."""

import json
import logging
import threading
from datetime import datetime, timedelta

from core import db, jobs

log = logging.getLogger(__name__)
TICK_SECONDS = 30
_stop = threading.Event()
_started = False


def _now():
    return datetime.utcnow()


def add_schedule(name, job_type, params, interval_hours):
    nxt = (_now() + timedelta(hours=interval_hours)).strftime("%Y-%m-%d %H:%M:%S")
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO schedules(name,job_type,params,interval_hours,next_run) VALUES (?,?,?,?,?)",
            (name, job_type, json.dumps(params), float(interval_hours), nxt))
        return cur.lastrowid


def list_schedules():
    with db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM schedules ORDER BY id")]


def delete_schedule(sid):
    with db.connect() as conn:
        return conn.execute("DELETE FROM schedules WHERE id=?", (sid,)).rowcount > 0


def run_due():
    """One tick; returns list of schedule ids fired (exposed for tests)."""
    fired = []
    now = _now().strftime("%Y-%m-%d %H:%M:%S")
    with db.connect() as conn:
        due = conn.execute("SELECT * FROM schedules WHERE enabled=1 AND next_run<=?", (now,)).fetchall()
    for s in due:
        params = json.loads(s["params"])
        if s["job_type"] == "campaign_search":
            if _fire_campaign_search(s, params, now):
                fired.append(s["id"])
            continue
        if s["job_type"] in jobs._runners and "batch_id" in params:
            params["batch_id"] = f"{params['batch_id'].split('_sched')[0]}_sched{_now():%Y%m%d%H%M%S}"
            _ensure_batch(params, s["name"])
        job_id = jobs.submit(s["job_type"], params)
        if job_id:
            nxt = (_now() + timedelta(hours=s["interval_hours"])).strftime("%Y-%m-%d %H:%M:%S")
            with db.connect() as conn:
                conn.execute("UPDATE schedules SET last_run=?, next_run=? WHERE id=?", (now, nxt, s["id"]))
            fired.append(s["id"])
    return fired


def _fire_campaign_search(s, params, now) -> bool:
    """Re-run a saved campaign search; the search memory makes it refresh only what's due."""
    from core import webapi
    try:
        out, code = webapi.start_run(dict(params["request"]))
    except Exception:
        log.exception("scheduled campaign search failed to start")
        out, code = {}, 500
    nxt = (_now() + timedelta(hours=s["interval_hours"])).strftime("%Y-%m-%d %H:%M:%S")
    if code == 409 and "already searched" in str(out.get("error", "")):
        pass                      # nothing due yet: just wait for the next interval
    elif code == 409:
        return False              # another job running: retry on the next tick
    elif code >= 400:
        log.warning("scheduled search skipped: %s", out.get("error"))
    with db.connect() as conn:
        conn.execute("UPDATE schedules SET last_run=?, next_run=? WHERE id=?", (now, nxt, s["id"]))
    return code == 201


def _ensure_batch(params, name):
    try:
        db.create_batch(params["batch_id"], f"[scheduled] {name}", ",".join(params.get("sources", [])),
                        "", "", f"data/runs/{params['batch_id']}")
    except Exception:
        pass


def start():
    global _started
    if _started:
        return
    _started = True

    def loop():
        from core import backup
        backup.run_if_due()                       # take a backup at startup if the last one is old
        while not _stop.wait(TICK_SECONDS):
            try:
                run_due()
                backup.run_if_due()
            except Exception:
                log.exception("scheduler tick failed")
    threading.Thread(target=loop, daemon=True, name="scheduler").start()
