"""Campaigns (projects), runs (dated folders), search memory and duplicate events."""

import hashlib
import json
import os
import re
from datetime import datetime, timezone

from core import config, db
from core import industries as industry_mod
from core.campaign_templates import TEMPLATES, get as get_template


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40] or "campaign"


def _now():
    return datetime.now(timezone.utc)


def parse_ts(ts: str):
    if not ts:
        return None
    try:
        return datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            return datetime.fromisoformat(ts).astimezone(timezone.utc)
        except ValueError:
            return None


def age_info(ts: str) -> dict:
    """{age_days, freshness: fresh|aging|stale|unknown} for a stored UTC timestamp."""
    dt = parse_ts(ts)
    if not dt:
        return {"age_days": None, "freshness": "unknown"}
    days = max(0, (_now() - dt).days)
    if days < config.FRESH_DAYS:
        f = "fresh"
    elif days < config.STALE_DAYS:
        f = "aging"
    else:
        f = "stale"
    return {"age_days": days, "freshness": f}


# ---------------------------------------------------------------- campaigns
def _row(r):
    d = dict(r)
    try:
        d["scoring"] = json.loads(d.pop("scoring_json", None) or "{}")
    except ValueError:
        d["scoring"] = {}
    d["tags"] = [t for t in (d.get("tags") or "").split(",") if t]
    return d


def create_campaign(name: str, template: str = "custom", goal: str = "", tags=None,
                    scoring: dict = None, opener_prompt: str = "", notes: str = "", industry: str = "") -> int:
    name = (name or "").strip()
    if not name:
        raise ValueError("Campaign name is required")
    template = template if template in TEMPLATES else "custom"
    tpl = get_template(template)
    with db.connect() as conn:
        if conn.execute("SELECT 1 FROM campaigns WHERE lower(name)=lower(?)", (name,)).fetchone():
            raise ValueError(f"A campaign called '{name}' already exists")
        cur = conn.execute(
            "INSERT INTO campaigns(name, slug, template, goal, tags, scoring_json, opener_prompt, notes, industry) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (name, slugify(name), template, goal, ",".join(tags or []),
             json.dumps(scoring if scoring is not None else tpl["scoring"]),
             opener_prompt or tpl["opener_prompt"], notes,
             industry_mod.normalize(industry) or tpl.get("industry", "")))
        return cur.lastrowid


def get_campaign(cid: int):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone()
    return _row(r) if r else None


def update_campaign(cid: int, **fields) -> bool:
    allowed = {"name", "goal", "notes", "opener_prompt", "archived"}
    sets, params = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?"); params.append(v)
        elif k == "tags":
            sets.append("tags=?"); params.append(",".join(v) if isinstance(v, list) else v)
        elif k == "scoring":
            sets.append("scoring_json=?"); params.append(json.dumps(v))
        elif k == "industry":
            sets.append("industry=?"); params.append(industry_mod.normalize(v))
    if "name" in fields:
        sets.append("slug=?"); params.append(slugify(fields["name"]))
    if not sets:
        return False
    with db.connect() as conn:
        return conn.execute(f"UPDATE campaigns SET {', '.join(sets)} WHERE id=?", params + [cid]).rowcount > 0


def list_campaigns(include_archived: bool = False):
    where = "" if include_archived else "WHERE c.archived = 0"
    with db.connect() as conn:
        rows = conn.execute(f"""
            SELECT c.*,
              (SELECT COUNT(*) FROM leads l WHERE l.campaign_id=c.id) AS lead_count,
              (SELECT COUNT(*) FROM leads l WHERE l.campaign_id=c.id AND l.qualification='Hot') AS hot_count,
              (SELECT COUNT(*) FROM leads l WHERE l.campaign_id=c.id AND l.call_status != 'not_called') AS contacted_count,
              (SELECT COUNT(*) FROM batches b WHERE b.campaign_id=c.id) AS run_count,
              (SELECT MAX(COALESCE(b.finished_at, b.created_at)) FROM batches b WHERE b.campaign_id=c.id) AS last_run_at
            FROM campaigns c {where} ORDER BY (c.id=1), COALESCE(last_run_at, c.created_at) DESC""").fetchall()
    out = []
    for r in rows:
        d = _row(r)
        d.update(age_info(d.get("last_run_at")))
        out.append(d)
    return out


# --------------------------------------------------------------- search memory
def fingerprint(source: str, keyword: str, location: str = "") -> str:
    norm = "|".join((x or "").strip().lower() for x in (source, keyword, location))
    return hashlib.sha1(norm.encode()).hexdigest()[:16]


def plan_searches(campaign_id: int, source_queries: list, mode: str = "skip_fresh", stale_days: int = None) -> dict:
    """source_queries: [{source, keyword, location}]. Marks each as new / done / stale and
    decides what will actually run.
    mode: new_only (skip anything ever searched) | skip_fresh (re-run only stale) | all."""
    items = []
    with db.connect() as conn:
        for q in source_queries:
            fp = fingerprint(q["source"], q["keyword"], q.get("location", ""))
            last = conn.execute(
                "SELECT searched_at, found, new_count, run_id FROM search_log "
                "WHERE campaign_id=? AND fingerprint=? ORDER BY searched_at DESC LIMIT 1",
                (campaign_id, fp)).fetchone()
            item = dict(q, location=q.get("location", ""), fingerprint=fp, status="new", last_run=None)
            if last:
                info = age_info(last["searched_at"])
                limit = stale_days or config.STALE_DAYS
                item["status"] = "stale" if (info["age_days"] or 0) >= limit else "done"
                item["last_run"] = {"at": last["searched_at"], "found": last["found"],
                                    "new": last["new_count"], "run_id": last["run_id"], **info}
            if mode == "all":
                item["will_run"] = True
            elif mode == "new_only":
                item["will_run"] = item["status"] == "new"
            else:
                item["will_run"] = item["status"] in ("new", "stale")
            items.append(item)
    return {
        "items": items,
        "total": len(items),
        "new": sum(1 for i in items if i["status"] == "new"),
        "done": sum(1 for i in items if i["status"] == "done"),
        "stale": sum(1 for i in items if i["status"] == "stale"),
        "will_run": sum(1 for i in items if i["will_run"]),
        "skipped": sum(1 for i in items if not i["will_run"]),
    }


def log_search(campaign_id, run_id, source, keyword, location, found, new_count):
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO search_log(campaign_id, run_id, source, keyword, location, fingerprint, found, new_count) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (campaign_id, run_id, source, keyword, location, fingerprint(source, keyword, location), found, new_count))


# ----------------------------------------------------------------------- runs
def run_dir(campaign: dict, batch_id: str) -> str:
    return os.path.join("data", "campaigns", campaign.get("slug") or "campaign", batch_id)


def create_run(batch_id: str, campaign: dict, label: str, sources: str, categories_summary: str,
               locations_summary: str, tags=None, searches_total=0, searches_skipped=0):
    out = run_dir(campaign, batch_id)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO batches(batch_id,label,sources,categories_summary,locations_summary,output_dir,"
            "campaign_id,tags,searches_total,searches_skipped,status,finished_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,'running',NULL)",
            (batch_id, label, sources, categories_summary, locations_summary, out,
             campaign["id"], ",".join(tags or []), searches_total, searches_skipped))
    return out


def finish_run(batch_id: str, status: str, found: int, new: int, dup: int, rejected: int):
    with db.connect() as conn:
        conn.execute(
            "UPDATE batches SET status=?, found_count=?, new_count=?, dup_count=?, reject_count=?, "
            "lead_count=?, finished_at=CURRENT_TIMESTAMP WHERE batch_id=?",
            (status, found, new, dup, rejected, new, batch_id))


def _decorate_run(d: dict) -> dict:
    d.update(age_info(d.get("finished_at") or d.get("created_at")))
    d["tags"] = [t for t in (d.get("tags") or "").split(",") if t]
    return d


def list_runs(campaign_id: int = None, limit: int = 200):
    q = "SELECT b.*, c.name AS campaign_name FROM batches b LEFT JOIN campaigns c ON c.id=b.campaign_id"
    params = []
    if campaign_id:
        q += " WHERE b.campaign_id=?"; params.append(campaign_id)
    q += " ORDER BY b.created_at DESC LIMIT ?"
    params.append(limit)
    with db.connect() as conn:
        return [_decorate_run(dict(r)) for r in conn.execute(q, params)]


def get_run(batch_id: str):
    with db.connect() as conn:
        r = conn.execute("SELECT b.*, c.name AS campaign_name FROM batches b "
                         "LEFT JOIN campaigns c ON c.id=b.campaign_id WHERE batch_id=?", (batch_id,)).fetchone()
    return _decorate_run(dict(r)) if r else None


def update_run(batch_id: str, label: str = None, tags=None) -> bool:
    sets, params = [], []
    if label is not None:
        sets.append("label=?"); params.append(label.strip())
    if tags is not None:
        sets.append("tags=?"); params.append(",".join(t.strip() for t in tags if t.strip()))
    if not sets:
        return False
    with db.connect() as conn:
        return conn.execute(f"UPDATE batches SET {', '.join(sets)} WHERE batch_id=?",
                            params + [batch_id]).rowcount > 0


# ------------------------------------------------------------ duplicate events
def log_dup(run_id, campaign_id, name, source, matched_id, reason, action):
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO dup_events(run_id,campaign_id,incoming_name,incoming_source,matched_lead_id,reason,action) "
            "VALUES (?,?,?,?,?,?,?)", (run_id, campaign_id, name, source, matched_id, reason, action))


def list_dup_events(run_id: str = None, campaign_id: int = None, limit: int = 500):
    q = ("SELECT d.*, l.business_name AS matched_name, l.phone AS matched_phone, l.website AS matched_website, "
         "l.campaign_id AS matched_campaign_id, c.name AS matched_campaign "
         "FROM dup_events d LEFT JOIN leads l ON l.id=d.matched_lead_id "
         "LEFT JOIN campaigns c ON c.id=l.campaign_id")
    cond, params = [], []
    if run_id:
        cond.append("d.run_id=?"); params.append(run_id)
    if campaign_id:
        cond.append("d.campaign_id=?"); params.append(campaign_id)
    if cond:
        q += " WHERE " + " AND ".join(cond)
    q += " ORDER BY d.id DESC LIMIT ?"
    params.append(limit)
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(q, params)]


def duplicate_groups(campaign_id: int = None, limit: int = 100):
    """Leads already in the DB that share a website domain or normalised phone."""
    groups = []
    where = "AND campaign_id=?" if campaign_id else ""
    params = [campaign_id] if campaign_id else []
    with db.connect() as conn:
        for kind, col in (("website", "domain"), ("phone", "phone_norm")):
            keys = conn.execute(
                f"SELECT {col} AS k FROM leads WHERE COALESCE({col},'')!='' {where} "
                f"GROUP BY {col} HAVING COUNT(*)>1 LIMIT ?", params + [limit]).fetchall()
            for k in keys:
                if kind == "website" and k["k"] in config.SOCIAL_MEDIA_DOMAINS:
                    continue
                rows = [dict(r) for r in conn.execute(
                    f"SELECT id,business_name,locality,phone,website,email,source,lead_score,campaign_id "
                    f"FROM leads WHERE {col}=? {where} ORDER BY lead_score DESC, id", [k["k"]] + params)]
                # same chain in different cities is a branch, not a duplicate
                locs = {(r["locality"] or "").lower() for r in rows if r["locality"]}
                if len(locs) > 1:
                    continue
                groups.append({"kind": kind, "key": k["k"], "leads": rows})
    return groups[:limit]


def merge_leads(keep_id: int, remove_ids: list) -> int:
    """Fold `remove_ids` into `keep_id`: fill missing fields, repoint provenance/contacts, delete the rest."""
    remove_ids = [i for i in remove_ids if i != keep_id]
    with db.connect() as conn:
        keep = conn.execute("SELECT * FROM leads WHERE id=?", (keep_id,)).fetchone()
        if not keep:
            raise ValueError("keep lead not found")
        for rid in remove_ids:
            r = conn.execute("SELECT * FROM leads WHERE id=?", (rid,)).fetchone()
            if not r:
                continue
            for col in ("phone", "website", "email", "address", "domain", "phone_norm"):
                if not (keep[col] or "") and (r[col] or ""):
                    conn.execute(f"UPDATE leads SET {col}=? WHERE id=?", (r[col], keep_id))
            if r["do_not_contact"]:
                conn.execute("UPDATE leads SET do_not_contact=1, do_not_contact_reason=? WHERE id=?",
                             (r["do_not_contact_reason"], keep_id))
            conn.execute("UPDATE OR IGNORE lead_sources SET lead_id=? WHERE lead_id=?", (keep_id, rid))
            conn.execute("DELETE FROM lead_sources WHERE lead_id=?", (rid,))
            conn.execute("UPDATE contacts SET lead_id=? WHERE lead_id=?", (keep_id, rid))
            conn.execute("DELETE FROM exports_log WHERE lead_id=?", (rid,))
            conn.execute("UPDATE dup_events SET matched_lead_id=? WHERE matched_lead_id=?", (keep_id, rid))
            conn.execute("DELETE FROM leads WHERE id=?", (rid,))
    db.audit("merge_leads", f"keep={keep_id} removed={remove_ids}")
    return len(remove_ids)
