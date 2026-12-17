# ComplyPulse GTM Engine

![CI](https://github.com/DavinGhani/complypulse-gtm-engine/actions/workflows/ci.yml/badge.svg)
![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115.8-009688?logo=fastapi&logoColor=white)
![Google Gemini](https://img.shields.io/badge/Gemini-gemini--3.5--flash--lite-4285F4?logo=googlegemini&logoColor=white)
![HubSpot API](https://img.shields.io/badge/HubSpot_CRM-Shared_State-FF7A59?logo=hubspot&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-Local_Warehouse-003B57?logo=sqlite&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Portable_Image-2496ED?logo=docker&logoColor=white)
![Stack](https://img.shields.io/badge/Cost-Zero_Cost_Free_Tier-2EA44F)

An end-to-end, closed-loop **GTM & Revenue Operations (RevOps) Engineering** pipeline built on a zero-cost stack: **Clay CSV Export → Python Data Hygiene & Scoring → HubSpot CRM (Shared State) + Google Gemini (`gemini-3.5-flash-lite`) → Safe SMTP Outbound Sandbox → Stateless-Safe FastAPI Reply Triage Webhook → SQL Funnel Attribution & GitHub Actions CI**.

---

## 1. Business Scenario

**ComplyPulse** is a fictional B2B Security & Compliance Automation SaaS scenario (automating SOC 2 and ISO 27001 evidence collection to compress audit readiness from ~6 months to ~4 weeks).

- **Target ICP:** Mid-market Indonesian B2B SaaS and FinTech companies (50–250 employees) selling to enterprise buyers who require SOC 2 / ISO 27001 compliance.
- **ICP Exclusions:** External cybersecurity consultancies/auditors, non-product software agencies, and large public enterprises (>1,000 employees) with dedicated internal GRC teams.
- **Buying Signals Tracked:**
  1. `Hiring` — Recruiting Security Engineers, DevSecOps, or Compliance Leads.
  2. `Funding_Expansion` — Recent growth funding or cross-border enterprise expansion.
  3. `Enterprise_Push` — Launching an Enterprise tier or Trust page without public SOC 2 / ISO 27001 certification badges.

For detailed analytical notes and raw funnel findings, see [`CASE_STUDY.md`](CASE_STUDY.md).

---

## 2. End-to-End Architecture & Data Flow

```mermaid
flowchart LR
    A["1. Clay CSV Export<br/>(30 rows, 13 columns)"] --> B["2. Cleaner & Enricher<br/>(Domain Norm, Anti-Merge,<br/>Faker Fallback, 0-100 Score)"]
    B --> C[("Local SQLite<br/>data/gtm_warehouse.db")]
    C --> D["3. Idempotent HubSpot Sync<br/>+ Gemini Drafts (<90w)"]
    D <--> E[("HubSpot CRM<br/>Shared State")]
    D --> F["4. Safe SMTP Sandbox<br/>(Step 1 & Step 2 Auto-Stop)"]
    G["5. Simulated Reply JSON<br/>(HTTPS POST via Tunnel)"] --> H["FastAPI Triage Webhook<br/>(X-Webhook-Secret, Event Dedup,<br/>Gemini Intent + Discord Alert)"]
    H <--> E
    E --> I["6. SQL Funnel Attribution<br/>(sql/funnel_attribution.sql)"]
    C --> I
    J["GitHub Actions CI<br/>(SQL Check, Secret Scan, pytest)"] -.-> C
```

**Why HubSpot as Shared State?**  
The batch pipeline (`src/pipeline/`) runs against local `data/gtm_warehouse.db`, while the webhook server (`src/webhook/app.py`) was verified against an isolated database (`data/webhook_live.db` — matching ephemeral `/tmp` container storage). Routing live state mutations (`dealstage`, `reply_intent`, `is_suppressed`) through HubSpot API guarantees Step 2 auto-stop (`sync_state_from_hubspot()`) always reflects cloud webhook events without coupling two processes to the same SQLite file.

---

## 3. Intent Classification & CRM Routing Matrix

### A. HubSpot Custom Property Contract (Strictly 7 Properties)

| Object | Custom Property (Internal Name) | Purpose |
| :--- | :--- | :--- |
| Company | `clay_row_id` | Source traceability back to CSV row |
| Company | `signal_type` | `Hiring`, `Funding_Expansion`, or `Enterprise_Push` |
| Company | `signal_source_url` | Reference link for the detected buying signal |
| Company | `priority_score` | Computed freshness + signal weight score (`0–100`) |
| Contact | `ai_draft_email` | Signal-grounded draft (`< 90` words, cached after first sync) |
| Contact | `is_suppressed` | Suppression flag (`true` on `Unsubscribe`, blocks Step 2) |
| Deal | `reply_intent` | Latest classified reply intent from webhook triage |

Every outbound HubSpot write passes `validate_hubspot_properties()` to prevent accidental schema drift.

### B. Reply Intent Classification & Routing Rules

| Classified Intent | `meeting_booked` | Target HubSpot `dealstage` | `reply_intent` | Contact `is_suppressed` | Downstream Action |
| :--- | :---: | :--- | :--- | :---: | :--- |
| `Positive` | `true` | `appointmentscheduled` | `Positive` | unchanged | Discord embed alert; Step 2 auto-stopped |
| `Positive` | `false` | `presentationscheduled` | `Positive` | unchanged | Discord embed alert; Step 2 auto-stopped |
| `Objection` | `false` | `qualifiedtobuy` | `Objection` | unchanged | Discord embed alert; Step 2 auto-stopped |
| `Out_of_Office` | `false` | keep current (or `qualifiedtobuy`) | `Out_of_Office` | unchanged | Discord embed alert; Step 2 auto-stopped |
| `Unsubscribe` | `false` | `closedlost` | `Unsubscribe` | `true` | Discord embed alert; Contact suppressed & Step 2 blocked |

---

## 4. Tech Stack & Free-Tier Engineering Tradeoffs

| Layer | Choice | Engineering Tradeoff / Guardrail |
| :--- | :--- | :--- |
| **Language & Validation** | Python 3.10+ / 3.11, Pydantic v2 | Strict schemas for CSV headers, Gemini drafts, and webhook classification |
| **Warehouse & Analytics** | SQLite (`sqlite3`) | Zero-cost single-file warehouse (`sql/schema.sql`, `sql/funnel_attribution.sql`) |
| **AI Reasoning** | Google Gemini (`gemini-3.5-flash-lite`) | `temperature=0.2`, `>= 4.5s` pacing (15 RPM free tier), max 3 bounded retries (`5s`/`10s`) on `429`/`503`; defers failed drafts without aborting CRM sync |
| **CRM (Shared State)** | HubSpot CRM v3/v4 REST API | Search-then-upsert + in-memory `_known_ids` session cache mitigates HubSpot search-indexing lag and eliminates duplicate records |
| **Outbound Sandbox** | `smtplib` (`smtp.gmail.com:587` STARTTLS) | Fails closed if `ALLOWED_TEST_RECIPIENTS` is empty; routes exclusively to test inboxes tagged `[SANDBOX -> <prospect_email>]` |
| **Webhook & Alerting** | FastAPI, Uvicorn, Discord/Slack Webhooks | Fail-closed `X-Webhook-Secret` (`hmac.compare_digest` → `401`), `event_id` deduplication, PII email masking (`mask_email()`), `DRY_RUN` isolation |
| **Container & Hosting** | `Dockerfile` (`python:3.11-slim`) + Cloudflare Quick Tunnel | Zero-cost PaaS Docker tiers (Render Free, Railway trial, HF Spaces Docker) required a card, active trial, or Pro tier; live HTTPS verification ran via temporary `trycloudflare.com` tunnel while keeping `Dockerfile` portable |
| **CI Guardrails** | GitHub Actions (`.github/workflows/ci.yml`) | Runs on `push` / `pull_request` to `main` (`contents: read`): SQLite DDL/attribution validation, tracked-file secret & `.env`/`*.db` scan, and offline `pytest -v` |

**Key Engineering Guardrails:**
- **Personal-Email Anti-Merge:** Normalizes `company_domain` (collapsed `CP-027` `https://www.mekari.com/` → `mekari.com`) while blocking personal domains (`gmail.com`, `yahoo.com`, `outlook.com`, `hotmail.com`, `icloud.com`, `aol.com`) from merging distinct companies (`verihubs.com` and `privy.id` remain separate).
- **Deterministic Faker Seeding:** Missing/unverified emails seed `Faker("id_ID")` from `sha256(company_domain:seed_key)` and are tagged `email_verification_status = "simulated_test"` so repeated runs stay idempotent.

---

## 5. Empirical Verification & Visual Evidence

### A. Verified Pipeline & Live Run Results

| Check / Stage | Verified Output |
| :--- | :--- |
| **Unit Tests (`pytest -v`)** | `18 passed` (`test_deduplication.py`: 6, `test_hubspot_sync.py`: 5, `test_webhook.py`: 7) |
| **Data Hygiene (`cleaner_enricher.py`)** | `30` raw rows → `1` collapsed (`mekari.com`) → `29` unique accounts (`26` approved, `3` rejected, `0` pending); `21` verified + `8` `simulated_test` contacts; idempotent across double run |
| **HubSpot Sync Run 1** | `15` companies created / `11` updated, `15` contacts created / `11` updated, `16` deals created / `10` updated, `12` drafts generated, `10` skipped, `4` deferred (`503`) |
| **HubSpot Sync Run 2 (Idempotency)** | **`0` created**, `26` updated across Companies, Contacts, Deals; `3` drafts generated, `22` skipped, `1` deferred (`503`) |
| **HubSpot Sync Run 3 (Final Drafts)** | **`0` created**, `26` updated across Companies, Contacts, Deals; `1` draft generated, `25` skipped, **`0` deferred** |
| **Outbound Sandbox Step 1 (`--step 1 --limit 3`)** | `candidates: 3`, `sent: 3`, `skipped_stopped: 0` |
| **Live HTTPS Webhook (Cloudflare Tunnel)** | `GET /health` → `200 OK` (`dry_run: False`); bad secret → `401`; 3 fixtures processed (`confidence_score: 1.0`); replay `evt-sim-positive-001` → `duplicate_ignored` |
| **Outbound Sandbox Step 2 (`--step 2 --limit 3`)** | Synced HubSpot Shared State → `candidates: 3`, **`sent: 0`, `skipped_stopped: 3`** (`xendit.co`, `mekari.com`, `oyindonesia.com`) |

### B. Raw Funnel Counts & Signal Attribution (`sql/funnel_attribution.sql`)

| Signal Type | Total Accounts | Approved | Contacted | Total Replies | Positive | Meetings Booked | Objections | Unsubscribes | Avg Priority Score |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `Hiring` | 10 | 9 | 3 | 3 | 1 | 1 | 1 | 1 | 95.0 |
| `Enterprise_Push` | 11 | 9 | 0 | 0 | 0 | 0 | 0 | 0 | 83.2 |
| `Funding_Expansion` | 8 | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 80.0 |

### C. Visual Evidence (`assets/`)

**HubSpot Companies (Deduplication, Anti-Merge & Custom Signal Properties)**
![HubSpot Companies](assets/hubspot-companies.png)

**HubSpot Deals (`ComplyPulse` Stage Transitions & `reply_intent`)**
![HubSpot Deals](assets/hubspot-deals.png)

**HubSpot Contacts (`ai_draft_email` & `is_suppressed` Guardrail)**
![HubSpot Contacts](assets/hubspot-contact-ai.png)

**Discord Triage Alerts (`#complypulse-triage` — 3 Events, Zero Duplicates)**
![Discord Alerts](assets/discord-alert.png)

**Live Webhook Verification & Step 2 Auto-Stop Audit (`skipped_stopped: 3`)**
![Webhook Live and Auto-Stop](assets/webhook-live-and-autostop.png)

**Sandbox Gmail Inbox (Step 1 — Routed Exclusively to `ALLOWED_TEST_RECIPIENTS`)**

| View 1 | View 2 |
| :---: | :---: |
| ![SMTP Sandbox Inbox 1](assets/sandbox-smtp-inbox-1.png) | ![SMTP Sandbox Inbox 2](assets/sandbox-smtp-inbox-2.png) |

---

**GitHub Actions CI (SQL Validation, Secret Scan & `pytest`)**
![GitHub Actions CI](assets/github-actions.png)

## 6. Repository Structure

```text
complypulse-gtm-engine/
├── .github/workflows/
│   └── ci.yml                       # SQL check, secret/hygiene scan, pytest
├── assets/                          # Portfolio verification screenshots
│   ├── discord-alert.png
│   ├── hubspot-companies.png
│   ├── hubspot-contact-ai.png
│   ├── hubspot-deals.png
│   ├── sandbox-smtp-inbox-1.png
│   ├── sandbox-smtp-inbox-2.png
│   └── webhook-live-and-autostop.png
├── data/
│   ├── fixtures/
│   │   └── sample_webhook.json      # Deterministic reply payloads
│   └── raw/
│       └── clay_export_sample.csv   # Curated 30-row B2B SaaS/FinTech dataset
├── sql/
│   ├── schema.sql                   # 5-table SQLite DDL
│   └── funnel_attribution.sql       # Raw funnel, signal attribution & audit queries
├── src/
│   ├── __init__.py
│   ├── config.py                    # Env loader, Gemini model lock, constants
│   ├── pipeline/
│   │   ├── __init__.py
│   │   ├── cleaner_enricher.py      # Domain dedup, anti-merge, Faker fallback, scoring
│   │   ├── hubspot_sync.py          # Idempotent HubSpot upsert, Gemini drafts, state pull
│   │   └── outbound_sequencer.py    # 2-step sandbox SMTP + HubSpot-backed auto-stop
│   └── webhook/
│       ├── __init__.py
│       ├── app.py                   # Stateless-safe FastAPI receiver (/health, /webhook/reply)
│       ├── classifier.py            # Gemini reply intent & meeting_booked classifier
│       └── notifier.py              # Discord/Slack alerts with dry-run & bounded retries
├── tests/
│   ├── __init__.py
│   ├── test_deduplication.py
│   ├── test_hubspot_sync.py
│   └── test_webhook.py
├── .dockerignore
├── .env.example
├── .gitignore
├── CASE_STUDY.md
├── Dockerfile
├── README.md
└── requirements.txt
```

---

## 7. Quickstart & Local Reproduction

1. **Create virtual environment & install dependencies:**
   ```powershell
   python -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. **Configure environment variables:**
   Copy `.env.example` to `.env` and populate `GEMINI_API_KEY`, `HUBSPOT_ACCESS_TOKEN`, `SMTP_USER`, `SMTP_APP_PASSWORD`, `ALLOWED_TEST_RECIPIENTS`, `WEBHOOK_SECRET`, and `SLACK_OR_DISCORD_WEBHOOK_URL`. Keep `DRY_RUN="true"` for safe local dry runs.

3. **Run unit tests (offline, mocked):**
   ```powershell
   .venv\Scripts\python.exe -m pytest -v
   ```

4. **Run Data Hygiene, Enrichment & Scoring:**
   ```powershell
   .venv\Scripts\python.exe -m src.pipeline.cleaner_enricher
   ```

5. **Sync Approved Accounts to HubSpot & Generate Gemini Drafts:**
   ```powershell
   .venv\Scripts\python.exe -m src.pipeline.hubspot_sync
   ```

6. **Run Safe Outbound Sandbox (Step 1 & Step 2 Auto-Stop):**
   ```powershell
   .venv\Scripts\python.exe -m src.pipeline.outbound_sequencer --step 1 --limit 3
   .venv\Scripts\python.exe -m src.pipeline.outbound_sequencer --step 2 --limit 3
   ```

7. **Run FastAPI Reply Triage Webhook Locally (+ optional Cloudflare Quick Tunnel):**
   ```powershell
   $env:DRY_RUN = "false"
   $env:SQLITE_DB_PATH = "data/webhook_live.db"
   .venv\Scripts\uvicorn.exe src.webhook.app:app --host 127.0.0.1 --port 8000
   # Separate terminal for temporary HTTPS exposure:
   cloudflared tunnel --url [http://127.0.0.1:8000](http://127.0.0.1:8000)
   ```

8. **Execute SQL Funnel Attribution Queries:**
   ```powershell
   .venv\Scripts\python.exe -c "import sqlite3; conn = sqlite3.connect('data/gtm_warehouse.db'); sql = open('sql/funnel_attribution.sql', encoding='utf-8').read(); [print(conn.execute(s).fetchall()) for s in sql.split(';') if s.strip()]"
   ```

---

## 8. Simulation Boundaries, Limitations & Non-Overclaiming Disclosure

- **Simulated Webhook Ingress:** Replies are replayed deterministically from `data/fixtures/sample_webhook.json` over HTTPS rather than polled from a live IMAP/MX inbox.
- **Sandbox-Locked Outbound Email:** `outbound_sequencer.py` refuses to send if `ALLOWED_TEST_RECIPIENTS` is empty and never transmits emails to real external prospect domains.
- **Labeled Synthetic Contacts (`simulated_test`):** 8 of 29 contacts lacking verified public work emails use deterministic `Faker("id_ID")` fallback addresses tagged `email_verification_status = "simulated_test"`.
- **Small Sample Size ($N=30$):** Only the top 3 `Hiring` accounts were contacted in the sandbox run; `Enterprise_Push` and `Funding_Expansion` have `0` contacted leads. Metrics reflect raw operational counts without claiming statistical significance or revenue ROI.
- **Hosting & Rollback Transparency:** Live HTTPS testing used local `uvicorn` + temporary Cloudflare Quick Tunnel (`trycloudflare.com`) instead of an always-on cloud server. The `Dockerfile` (`python:3.11-slim`, `${PORT:-8000}`, `/tmp/gtm_warehouse.db`) stays portable for Render, Cloud Run, or Railway. On ephemeral-disk hosts, cold starts/restarts clear `webhook_events`, while HubSpot retains permanent Shared State.
- **Stop / Rollback:** Press `Ctrl+C` in the `uvicorn` and `cloudflared` terminals to close the public tunnel immediately; set `DRY_RUN="true"` to keep `/health` and Gemini classification active while blocking all HubSpot mutations and Discord/Slack alerts.