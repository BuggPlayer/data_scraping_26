"""CRM / webhook delivery. Every target is idempotent per lead via exports_log
(UNIQUE(lead_id, target)) and suppressed/do-not-contact leads are never pushed
(rows come from db.export_rows, which already excludes them)."""

import hashlib
import hmac
import json
import logging
import os

import requests

from core import db
from core.security import is_safe_url

log = logging.getLogger(__name__)
TIMEOUT = 20


def _lead_payload(l: dict) -> dict:
    keys = ("id", "business_name", "category", "locality", "region", "country", "address", "phone",
            "phone_norm", "website", "domain", "email", "email_verified", "rating", "reviews",
            "lead_score", "qualification", "source")
    return {k: l.get(k) for k in keys}


def _pending(rows, target, force=False):
    if force:
        return rows
    with db.connect() as conn:
        done = {r["lead_id"] for r in conn.execute(
            "SELECT lead_id FROM exports_log WHERE target=? AND status='ok'", (target,))}
    return [r for r in rows if r["id"] not in done]


def _log(lead_id, target, status, external_id="", detail=""):
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO exports_log(lead_id,target,external_id,status,detail) VALUES (?,?,?,?,?) "
            "ON CONFLICT(lead_id,target) DO UPDATE SET status=excluded.status, external_id=excluded.external_id, "
            "detail=excluded.detail, created_at=CURRENT_TIMESTAMP",
            (lead_id, target, external_id, status, detail[:500]))


def sign(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def push_webhook(rows, url=None, secret=None, force=False, batch_size=100):
    url = url or os.environ.get("WEBHOOK_URL", "")
    secret = secret or os.environ.get("WEBHOOK_SECRET", "")
    if not url:
        raise ValueError("WEBHOOK_URL not configured")
    if os.environ.get("ALLOW_PRIVATE_WEBHOOKS") != "1" and not is_safe_url(url):
        raise ValueError("webhook URL must resolve to a public host (set ALLOW_PRIVATE_WEBHOOKS=1 for local testing)")
    rows = _pending(rows, "webhook", force)
    ok = failed = 0
    for i in range(0, len(rows), batch_size):
        chunk = rows[i:i + batch_size]
        body = json.dumps({"leads": [_lead_payload(l) for l in chunk]}).encode()
        headers = {"Content-Type": "application/json"}
        if secret:
            headers["X-Signature"] = "sha256=" + sign(body, secret)
        try:
            r = requests.post(url, data=body, headers=headers, timeout=TIMEOUT, allow_redirects=False)
            good = r.status_code < 300
        except requests.RequestException as e:
            good, r = False, None
            log.warning("webhook failed: %s", e)
        for l in chunk:
            _log(l["id"], "webhook", "ok" if good else "failed", detail="" if good else str(getattr(r, "status_code", "error")))
        ok, failed = (ok + len(chunk), failed) if good else (ok, failed + len(chunk))
    return {"pushed": ok, "failed": failed}


def push_hubspot(rows, force=False):
    """Upserts companies keyed on domain (batch/upsert, idProperty=domain)."""
    token = os.environ.get("HUBSPOT_TOKEN", "")
    if not token:
        raise ValueError("HUBSPOT_TOKEN not configured")
    rows = [r for r in _pending(rows, "hubspot", force) if r.get("domain")]
    ok = failed = 0
    for i in range(0, len(rows), 100):
        chunk = rows[i:i + 100]
        inputs = [{"idProperty": "domain", "id": l["domain"], "properties": {
            "name": l["business_name"], "domain": l["domain"], "phone": l.get("phone") or "",
            "city": l.get("locality") or "", "country": l.get("country") or "",
            "address": l.get("address") or ""}} for l in chunk]
        try:
            r = requests.post("https://api.hubapi.com/crm/v3/objects/companies/batch/upsert",
                              headers={"Authorization": f"Bearer {token}"}, json={"inputs": inputs}, timeout=TIMEOUT)
            good = r.status_code < 300
        except requests.RequestException:
            good = False
        for l in chunk:
            _log(l["id"], "hubspot", "ok" if good else "failed", l["domain"])
        ok, failed = (ok + len(chunk), failed) if good else (ok, failed + len(chunk))
    return {"pushed": ok, "failed": failed}


def push_salesforce(rows, force=False):
    """Upserts Lead by an external-id field (default Leadgen_Id__c - create it in Salesforce first)."""
    inst, token = os.environ.get("SF_INSTANCE_URL", ""), os.environ.get("SF_ACCESS_TOKEN", "")
    field = os.environ.get("SF_EXTERNAL_ID_FIELD", "Leadgen_Id__c")
    if not (inst and token):
        raise ValueError("SF_INSTANCE_URL / SF_ACCESS_TOKEN not configured")
    ok = failed = 0
    for l in _pending(rows, "salesforce", force):
        body = {"Company": l["business_name"], "LastName": "Unknown", "Phone": l.get("phone") or "",
                "Website": l.get("website") or "", "Email": l.get("email") or "",
                "City": l.get("locality") or "", "Country": l.get("country") or ""}
        try:
            r = requests.patch(f"{inst}/services/data/v59.0/sobjects/Lead/{field}/{l['id']}",
                               headers={"Authorization": f"Bearer {token}"}, json=body, timeout=TIMEOUT)
            good = r.status_code < 300
        except requests.RequestException:
            good = False
        _log(l["id"], "salesforce", "ok" if good else "failed", str(l["id"]))
        ok, failed = (ok + 1, failed) if good else (ok, failed + 1)
    return {"pushed": ok, "failed": failed}


def push_sheets(rows, force=False):
    """Appends rows to a Google Sheet via the Sheets REST API (OAuth access token in env)."""
    token, sheet = os.environ.get("GOOGLE_SHEETS_TOKEN", ""), os.environ.get("GOOGLE_SHEET_ID", "")
    rng = os.environ.get("GOOGLE_SHEET_RANGE", "Leads!A1")
    if not (token and sheet):
        raise ValueError("GOOGLE_SHEETS_TOKEN / GOOGLE_SHEET_ID not configured")
    rows = _pending(rows, "sheets", force)
    ok = failed = 0
    for i in range(0, len(rows), 200):
        chunk = rows[i:i + 200]
        values = [[l.get(k) or "" for k in ("business_name", "phone", "email", "website", "locality",
                                            "country", "lead_score", "qualification", "source")] for l in chunk]
        try:
            r = requests.post(
                f"https://sheets.googleapis.com/v4/spreadsheets/{sheet}/values/{rng}:append",
                params={"valueInputOption": "RAW"}, headers={"Authorization": f"Bearer {token}"},
                json={"values": values}, timeout=TIMEOUT)
            good = r.status_code < 300
        except requests.RequestException:
            good = False
        for l in chunk:
            _log(l["id"], "sheets", "ok" if good else "failed")
        ok, failed = (ok + len(chunk), failed) if good else (ok, failed + len(chunk))
    return {"pushed": ok, "failed": failed}


TARGETS = {"webhook": push_webhook, "hubspot": push_hubspot,
           "salesforce": push_salesforce, "sheets": push_sheets}
