# Running LeadForge in production

## 1. First start

```bash
cp .env.example .env     # set CONTACT_EMAIL, API_KEY, GOOGLE_MAPS_API_KEY (optional)
docker compose up -d --build        # or: python3 app.py
```

Open the app. The first visit goes to **/setup**, where you create the admin account. After that /setup is closed.
Add teammates under **Team**.

## 2. Who can do what

| Role | Can |
|---|---|
| **admin** | Everything: team, audit log, backups, GDPR erasure |
| **member** | Create campaigns, run searches, work leads, export, push to CRM |
| **viewer** | Read-only (look at leads, export) |

- People sign in with email and password (stored as salted PBKDF2 hashes; 6 wrong tries in 10 minutes locks that login for 10 minutes).
- Changes from a signed-in session need a CSRF token; the UI sends it for you.
- Scripts use the `API_KEY` from `.env` in an `X-API-Key` header. It acts as an admin, so keep it secret and rotate it if it leaks.
- Every change is written to the **audit log** with who did it.

## 3. Environment

| Variable | Purpose |
|---|---|
| `API_KEY` | Key for scripts and automation (required) |
| `SECRET_KEY` | Signs login cookies. If unset, one is generated once into `data/.secret_key`. Set it explicitly when running more than one copy. |
| `COOKIE_SECURE=1` | **Set this when serving over HTTPS.** Marks cookies Secure and turns on HSTS. |
| `SESSION_HOURS` | Login lifetime (default 12) |
| `HOST`, `PORT` | Bind address. Keep `127.0.0.1` unless a TLS reverse proxy is in front. |
| `BACKUP_KEEP`, `BACKUP_INTERVAL_HOURS` | Automatic backup retention (14) and frequency (24 h) |
| `LEADGEN_DATA_DIR` | Where the database, backups and logs live (`/data` in Docker) |
| `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, `OLLAMA_EXTRACT_MODEL` | Local AI |

## 4. HTTPS and remote access

Do not expose port 8000 directly. Put a TLS reverse proxy in front and set `COOKIE_SECURE=1`. Example with Caddy (automatic certificates):

```
leads.yourcompany.com {
    reverse_proxy 127.0.0.1:8000
}
```

## 5. Backups and restore

- A consistent copy of the database is taken automatically every 24 hours, and at startup if the last one is older (14 kept). Take one any time from **Settings → Backups**, and download it from the same card.
- **Also copy `data/backups/` somewhere off the machine** (another disk or cloud storage). A backup on the same disk doesn't survive a dead disk.
- **Restore:** stop the app, copy the backup over `data/leads.db` (delete `leads.db-wal` and `leads.db-shm` if present), start the app.

## 6. Monitoring

- `GET /healthz` is public and returns 200 when healthy, 503 if the database is unusable or the disk has under 200 MB free. It also reports hours since the last backup. Point your uptime monitor at it (Docker's `HEALTHCHECK` already does).
- `GET /metrics` (needs the API key) exposes Prometheus metrics.
- Logs are structured JSON in `data/logs/`.

## 7. Upgrading

1. Take a backup (**Settings → Backups**).
2. Pull the new code and restart (`docker compose up -d --build`). Database migrations run automatically at startup and are versioned.
3. Check `/healthz`.

## 8. Why SQLite, and when to move to Postgres

SQLite in WAL mode is the right database for this app today: one writer at a time is fine for a team working leads plus one search running, and it makes backup, restore and deployment trivial. At your volume (hundreds to low thousands of leads a month) it will not be the bottleneck.

Consider Postgres if you need any of these: several app servers behind a load balancer, more than roughly 20 people working at the same time, millions of leads, or a managed database with point-in-time recovery. That migration is a separate, planned piece of work. Don't do it earlier than you need to.

## 9. Compliance reminders

Use **Settings → Do-not-contact list** before any outreach and honour opt-outs immediately. See the README's compliance section for TCPA / DNC / CAN-SPAM / GDPR / Spam Act notes. None of it is legal advice.
