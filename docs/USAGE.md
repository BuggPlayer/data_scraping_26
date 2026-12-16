# How to Use the Lead Generation System

A quick-start guide. For deep detail (OSM tradeoffs, IndiaMART limits, compliance), see the top-level [README](../README.md).

## What it does

1. Scrapes local businesses from **Google Places**, **OpenStreetMap** (free) and/or **IndiaMART** (free, India-only suppliers).
2. Crawls each business's own website for a contact email.
3. Validates, normalizes and **de-duplicates** across sources, then **scores** each lead (Hot / Warm / Cold).
4. Stores everything in SQLite (`data/leads.db`), so re-runs never re-scrape or re-contact the same lead.
5. Lets your team call/email from a dashboard, and export or push leads to a CRM.

## 1. Install and configure

```bash
cp .env.example .env
pip install -r requirements.txt
playwright install chromium     # only needed for IndiaMART
```

Edit `.env`:

| Variable | Needed for | Notes |
|---|---|---|
| `API_KEY` | Every action that changes data (start scrape, update lead, push) | Generate one: `python3 -c "import secrets;print(secrets.token_urlsafe(32))"` |
| `CONTACT_EMAIL` | Always | A real address. It goes in crawler and OSM User-Agents, and Nominatim blocks placeholder addresses. |
| `GOOGLE_MAPS_API_KEY` | Google Places source only | Not needed for OSM-only runs. |
| `MAX_QUERIES_PER_RUN` | Optional | Safety cap on categories × cities (default 400). |
| `OLLAMA_MODEL` / `OLLAMA_BASE_URL` | Optional | For AI-written openers. |
| `APOLLO_API_KEY` | Optional | Decision-maker enrichment. |
| `HUBSPOT_TOKEN`, `SF_*`, `GOOGLE_SHEETS_TOKEN`, `WEBHOOK_URL` | Optional | CRM / webhook push targets. |

Never commit `.env`. It holds real secrets.

## 2. Run it

```bash
make run                 # same as: python3 app.py
# or
docker compose up --build    # needs .env with API_KEY
```

Open <http://localhost:8000>. The first visit asks you to create the admin account; after that everyone signs in with email and password (add teammates under **Team**). Scripts use the `API_KEY` header instead. See [DEPLOY.md](DEPLOY.md) for roles, HTTPS, backups and monitoring.

| Page | URL | For |
|---|---|---|
| Industries | `/industries` | Compare industries across all campaigns: volume, quality and the outreach funnel |
| Team / Audit log | `/team`, `/audit` | Admins only: people and roles, and who changed what |
| Campaigns | `/` | One project per thing you sell or source. Shows lead counts and how old the data is. |
| Campaign | `/campaigns/<id>` | Its runs (dated folders), leads and scoring settings |
| New search | `/campaigns/<id>/new-run` | 3-step wizard: Targets, Sources, Review & start |
| Run | `/runs/<id>` | One search: new vs duplicate counts, searches, leads |
| All leads | `/leads` | Every lead, all campaigns |
| Duplicates | `/duplicates` | What was caught, and merge tools for existing duplicates |
| Settings & compliance | `/settings` | Access key, do-not-contact list, GDPR erase, CRM push |

## 3. Run a search

1. **Create a campaign** (for example "Handicraft gifting"). Pick its **industry** (leads are tagged with it, or classified from their business type when a campaign is mixed), and a template (Handicraft & gifting, SaaS prospects, Wholesale suppliers, Local services or Custom). It pre-fills keywords, sources, scoring and the AI opener prompt, and you can edit all of it.
2. **Targets**: business types plus places (cities, countries or any custom place).
3. **Sources**: Google Places, OpenStreetMap, IndiaMART, or **any website or directory URL**. For a listing page, add CSS selectors once. Without selectors it reads the page's structured business data.
4. **Review**: the app compares your plan with its search memory:
   - *Never searched*, *Already done recently* and *Stale* (older than 30 days) are shown for every search.
   - Choose **skip unless stale** (default), **only brand-new** or **run everything again**.
   - You see the estimated leads and cost before anything runs.
5. **Start**. When it finishes you get a summary: new leads, duplicates (not re-added), rejected rows and skipped searches.

Each run is saved as a folder on disk: `data/campaigns/<campaign>/<run>/leads.xlsx`. In the app it shows a Fresh / Aging / Stale badge (under 7 days, under 30 days, older).

### Duplicates
A duplicate is matched by website, phone number, or business name + city. A chain in a different city is kept separate. Duplicates are never added twice. Each one is logged with the reason ("same website", "same phone", "similar name") on the run page and on `/duplicates`.

### IndiaMART notes
- Search **product keywords**, not services. Paste a full `https://dir.indiamart.com/impcat/...` URL if a keyword finds nothing.
- No phone numbers are returned. The company website goes through the email finder.

## Local AI (Ollama) and recurring searches

Everything AI runs on your own Ollama, with no API cost. Page reading uses the best installed instruct model (`qwen2.5` if present, else `llama3.1`); override with `OLLAMA_EXTRACT_MODEL` in `.env`. Openers use `OLLAMA_MODEL`.

| Feature | Where | What it does |
|---|---|---|
| Suggest keywords | New search, Targets | Proposes new business types to search for, based on the campaign goal. |
| Read pages with AI | New search, Sources, website URLs | For pages with no structured data, the model pulls out businesses. Every phone, email and website must literally appear on the page or it is dropped, so nothing is invented. |
| Test first URL | Same place | Shows what would be extracted from the page before you run anything. |
| Suggest selectors | Same place | The model writes CSS selectors for a listing page and checks them against the page. |
| AI opener | Lead side panel | Writes a first call or email line using the campaign's own prompt. |
| Repeat automatically | New search, Review | Saves the search to re-run every N days. It only re-searches what is older than N days and only adds new, non-duplicate leads. Manage these on the campaign's **Recurring** tab. The app has to be running for schedules to fire. |

## 4. Work the leads (campaign page or `/leads`)

- Click a phone number to call and an email to draft a message.
- Filter by score, source, call status or contact info, search, sort by any column, and select many rows for bulk actions (status, move campaign, do-not-contact).
- Change **Call status** / **Email status** on a row. It saves automatically.
- Tick **Stop contact** as soon as someone opts out. They are excluded from every future export and push.
- **Generate opener** writes a short personalized pitch with local Ollama (`ollama serve`, then `ollama pull llama3.1`). Read and edit it before using it.

## 5. Export or push leads

```
/export/calls?format=csv|json|xlsx     leads with a phone
/export/emails?format=...              leads with an email
/export/all?format=...                 everything
/export/all?batches=id1,id2            merge specific scrape runs
```

Do-not-contact and suppressed leads are always excluded.

Push to a CRM (idempotent per lead, so repeats are safe):

```bash
curl -X POST http://localhost:8000/api/push/hubspot \
  -H "X-API-Key: $API_KEY"
# targets: webhook | hubspot | salesforce | sheets
```

Webhook pushes are signed with HMAC-SHA256 in the `X-Signature` header.

## 6. Compliance steps before outreach

```bash
# Load your DNC / unsubscribe list (emails, phones or domains)
curl -X POST http://localhost:8000/api/suppression/import \
  -H "X-API-Key: $API_KEY" --data-binary @suppress.csv

# GDPR erasure (deletes, suppresses and audit-logs)
curl -X POST http://localhost:8000/api/gdpr/delete \
  -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"email": "person@example.com"}'
```

Check TCPA, DNC, CAN-SPAM, GDPR and Spam Act rules for your region. See the README's Compliance section.

## 7. Automation and extras

| Task | How |
|---|---|
| Recurring scrapes | `GET/POST /api/schedules`, `DELETE /api/schedules/<id>`. The scheduler starts with `app.py`. |
| Job control | `GET /api/jobs`, `POST /api/jobs/<id>/cancel`, `POST /api/jobs/<id>/resume`. Jobs interrupted by a restart can be resumed. |
| Decision-maker contacts | `POST /api/apollo/enrich` (needs `APOLLO_API_KEY`; verify against your Apollo plan first). |
| LinkedIn contacts | Export a CSV by hand (`first_name,last_name,title,company,linkedin_url,email,phone`), then run `python3 tools/linkedin_import.py contacts.csv`. |
| Merge old duplicates | `python3 tools/dedup_existing.py` is a dry run. Back up the DB, then add `--apply`. |
| Health and metrics | `/healthz`, `/metrics` (Prometheus) |

## 8. Development

```bash
make install     # runtime + dev deps
make test        # pytest with coverage
make lint        # ruff
```

## Where things live

```
app.py            Flask app and routes
core/             sources, enrichment, ingest, dedup, scoring, db, exporters
core/config.py    every tunable number (scores, caps, thresholds)
templates/        the three web pages
tools/            one-off CLI scripts
data/leads.db     the shared database
data/runs/<id>/   a snapshot per scrape run
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| Mutating endpoints return **503** | `API_KEY` is not set. Set it, or use `ALLOW_INSECURE_NO_AUTH=1` for local dev only. |
| Start button disabled | The selection is over `MAX_QUERIES_PER_RUN`. Narrow it or raise the cap. |
| OSM returns nothing or errors | Public Overpass mirrors can be busy. The app fails over automatically, so retry later. Make sure `CONTACT_EMAIL` is real. |
| IndiaMART returns 0 | You searched a service, not a product. Or run `playwright install chromium`. Or no result matched your cities. |
| Opener button errors | Ollama isn't running. Start it with `ollama serve`. |
