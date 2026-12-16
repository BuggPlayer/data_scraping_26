"""Post-ingest AI review: rate each new lead's fit for its campaign and fix its industry.
Batched (one model call per few leads), only touches leads not yet reviewed, and degrades
gracefully: if Ollama is off the run still finishes, just without ratings."""

import logging

from core import ai_enricher, campaigns, config, db
from core import industries as ind
from core.scoring import merge_profile, qualify_with

log = logging.getLogger(__name__)


def _facts(row) -> dict:
    return {"id": row["id"], "name": row["business_name"], "category": row["category"], "city": row["locality"],
            "has_website": bool(row["website"]), "rating": row["rating"], "reviews": row["reviews"],
            "description": row["address"] or ""}


def review_leads(campaign: dict, lead_ids: list, on_progress=None, check_cancel=None) -> dict:
    """Returns {"reviewed": n, "skipped": n, "error": str|None}."""
    out = {"reviewed": 0, "skipped": 0, "error": None}
    if not lead_ids:
        return out
    if not ai_enricher.is_available():
        out["error"] = "AI review skipped: Ollama isn't running"
        out["skipped"] = len(lead_ids)
        return out
    profile = merge_profile(campaign.get("scoring"))
    keys = ind.KEYS
    mixed = not campaign.get("industry")
    done = 0
    for i in range(0, len(lead_ids), config.AI_BATCH_SIZE):
        if check_cancel:
            check_cancel()
        ids = lead_ids[i:i + config.AI_BATCH_SIZE]
        with db.connect() as conn:
            rows = [r for r in conn.execute(
                f"SELECT * FROM leads WHERE id IN ({','.join('?' * len(ids))}) AND ai_fit IS NULL "
                "AND qualification != 'Unverified'", ids)]
        if not rows:
            continue
        result = ai_enricher.review_leads(campaign, [_facts(r) for r in rows], keys)
        for r in rows:
            got = result.get(r["id"])
            if not got:
                out["skipped"] += 1
                continue
            score = (r["lead_score"] or 0) + round(got["fit"] / 100 * config.AI_FIT_MAX_POINTS)
            new_ind = None
            if mixed and r["industry"] in ("", "other", None):
                new_ind = got["industry"] or ind.classify(f"{r['category']} {r['business_name']}")
                new_ind = None if new_ind == "other" and r["industry"] == "other" else new_ind
            db.set_ai_review(r["id"], got["fit"], got["reason"], score, qualify_with(score, profile), new_ind)
            out["reviewed"] += 1
        done += len(ids)
        if on_progress:
            on_progress(done, len(lead_ids))
    if out["reviewed"] == 0 and out["skipped"]:
        out["error"] = "The AI model returned no usable ratings"
    return out


def write_openers(lead_ids: list, on_progress=None, check_cancel=None) -> dict:
    """Generate and store an opener for each lead (skips leads that already have one)."""
    cache = {}
    made = failed = 0
    for n, lid in enumerate(lead_ids, 1):
        if check_cancel:
            check_cancel()
        lead = db.get_lead_by_id(lid)
        if not lead or lead.get("ai_pitch") or lead.get("do_not_contact"):
            continue
        cid = lead.get("campaign_id") or 1
        if cid not in cache:
            cache[cid] = (campaigns.get_campaign(cid) or {}).get("opener_prompt", "")
        pitch = ai_enricher.generate_pitch(lead, cache[cid])
        if pitch:
            db.set_ai_pitch(lid, pitch)
            made += 1
        else:
            failed += 1
            if failed >= 3 and made == 0:      # model is clearly unavailable; stop wasting time
                break
        if on_progress:
            on_progress(n, len(lead_ids))
    return {"written": made, "failed": failed}
