# Case Study: ComplyPulse Closed-Loop GTM & RevOps Engine

> ← Back to [`README.md`](README.md) for architecture diagram, visual evidence, and local quickstart.

> **Scenario Context:** **ComplyPulse** is a fictional B2B Security & Compliance Automation SaaS scenario (automating SOC 2 and ISO 27001 audit evidence collection to reduce audit preparation from 6 months to 4 weeks). This case study documents the end-to-end engineering, live CRM/AI/SMTP execution, and verified raw metrics from a controlled $N=30$ dataset of Indonesian B2B SaaS and FinTech companies.

---

## 1. Target ICP & Buying Signal Design

- **ICP:** Mid-market B2B SaaS and FinTech companies (50–250 employees) selling to enterprise buyers who require SOC 2 or ISO 27001 compliance.
- **ICP Exclusions:** External cybersecurity consultancies/auditors, non-product software agencies, and large public enterprises (>1,000 employees) with dedicated internal GRC teams.
- **Tracked Buying Signals:**
  1. `Hiring`: Recruiting Security Engineers, DevSecOps, or Compliance Leads.
  2. `Funding_Expansion`: Recent growth funding or cross-border enterprise expansion.
  3. `Enterprise_Push`: Launching an Enterprise tier or Trust page without public SOC 2 / ISO 27001 certification badges.

---

## 2. Verified Raw Funnel Metrics

All counts below were extracted from `data/gtm_warehouse.db` via [`sql/funnel_attribution.sql`](sql/funnel_attribution.sql) after synchronizing final HubSpot Shared State (`sync_state_from_hubspot()`), except raw input/collapse counts (`30` read / `1` collapsed), which come from the `cleaner_enricher.py` run log.

### Overall Raw Funnel Counts

| Metric | Raw Count | Notes |
| :--- | :---: | :--- |
| Raw CSV Rows Read | 30 | Curated Clay-formatted sample CSV (`data/raw/clay_export_sample.csv`) |
| Duplicate Domains Collapsed | 1 | `https://www.mekari.com/` collapsed into `mekari.com` |
| Unique Accounts in Warehouse | 29 | Preserved across `approved` and `rejected` |
| Approved Accounts (Synced to CRM) | 26 | Passed ICP & human review gate |
| Rejected Accounts (Retained for Audit) | 3 | Excluded ICPs (`suitmedia.com`, `vantagepoint.sg`, `bca.co.id`) |
| Pending Accounts | 0 | — |
| Verified Contacts | 21 | Sample contacts with `email_verification_status = "verified"` |
| Simulated Test Contacts (`simulated_test`) | 8 | Deterministic `Faker("id_ID")` fallback emails |
| Step 1 Outbound Sent (Sandbox) | 3 | Routed to `ALLOWED_TEST_RECIPIENTS` via Gmail STARTTLS |
| Step 2 Follow-Up Sent | 0 | — |
| Step 2 Auto-Stopped (`skipped_stopped`) | 3 | Halted after pulling HubSpot `reply_intent` / `is_suppressed` |
| Total Simulated Replies Processed | 3 | Delivered via HTTPS webhook (`data/fixtures/sample_webhook.json`) |
| Positive Replies | 1 | `xendit.co` (`dealstage = appointmentscheduled`) |
| Meetings Booked (`meeting_booked = 1`) | 1 | Mapped from `appointmentscheduled` Deal stage |
| Objections | 1 | `oyindonesia.com` (`dealstage = qualifiedtobuy`) |
| Unsubscribes | 1 | `mekari.com` (`dealstage = closedlost`, `is_suppressed = true`) |
| Suppressed Contacts (`is_suppressed = 1`) | 1 | Enforced in both HubSpot and local SQLite |

### Signal-Type Attribution Breakdown (Raw Counts)

| Signal Type | Total Accounts | Approved Accounts | Contacted Leads | Total Replies | Positive Replies | Meetings Booked | Objections | Unsubscribes | Avg Priority Score |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `Hiring` | 10 | 9 | 3 | 3 | 1 | 1 | 1 | 1 | 95.0 |
| `Enterprise_Push` | 11 | 9 | 0 | 0 | 0 | 0 | 0 | 0 | 83.2 |
| `Funding_Expansion` | 8 | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 80.0 |

---

## 3. Engineering Lessons Learned

1. **Domain Normalization vs. Personal-Email Anti-Merge:**
   - Normalizing `company_domain` (stripping `http://`, `https://`, `www.`, and paths) cleanly collapsed `CP-027` (`https://www.mekari.com/`) into `CP-002` (`mekari.com`).
   - Enforcing an explicit blocklist for personal webmail domains (`gmail.com`, `yahoo.com`, `outlook.com`, `hotmail.com`, `icloud.com`, `aol.com`) prevented `verihubs.com` and `privy.id` from being erroneously merged despite both contacts using `@gmail.com`.
2. **Deterministic Faker Seeding for Idempotent Pipelines:**
   - Unseeded `Faker("id_ID")` calls generate a new email on every run, breaking `ON CONFLICT(work_email)` idempotency. Seeding `Faker` deterministically from `sha256(company_domain:seed_key)` guaranteed identical fallback emails across repeated runs.
3. **HubSpot Search-Indexing Lag & Strict Property Governance:**
   - HubSpot Search API (`POST /crm/v3/objects/{type}/search`) can lag immediately after `POST` creation. Combining an in-memory `_known_ids` session cache with persisted SQLite IDs (`GET` by ID) and v4 Associations eliminated duplicate creations (`0` created, `26` updated on re-run).
   - Validating every outbound payload against the 7 approved custom properties (`clay_row_id`, `signal_type`, `signal_source_url`, `priority_score`, `ai_draft_email`, `is_suppressed`, `reply_intent`) prevented schema drift.
4. **Gemini Free-Tier `503 UNAVAILABLE` Resilience:**
   - During live batch drafting across 26 accounts with `gemini-3.5-flash-lite`, transient `503` high-demand spikes occurred. Enforcing `>= 4.5s` pacing, max 3 bounded retries (`5s` / `10s` backoff), and per-contact draft deferral allowed all 26 Companies, Contacts, and Deals to finish syncing without aborting the batch (deferred drafts cleared across re-runs: `4` → `1` → `0`).
5. **HubSpot as Shared State (Decoupled Webhook & Batch):**
   - Running the FastAPI webhook against an isolated SQLite database (`data/webhook_live.db`) while `outbound_sequencer.py` read from `data/gtm_warehouse.db` proved the Shared State pattern: Step 2 pulled `reply_intent` and `is_suppressed` from HubSpot and logged `skipped_stopped` for all 3 contacted leads without sharing a local database file.
6. **Live HTTPS Webhook Pivot via Cloudflare Quick Tunnel:**
   - Because Render Free, Railway (trial expired), and Hugging Face Spaces Docker (Pro-only) blocked zero-cost Docker hosting without a card or paid upgrade, live HTTPS webhook verification was executed over a temporary Cloudflare Quick Tunnel (`trycloudflare.com`) forwarding to local `uvicorn`. The `Dockerfile` remains portable and ready for any container host.

---

## 4. Methodological Caveats & Non-Overclaiming Boundaries

- **Small Sample Size ($N=30$ raw / $29$ unique / $3$ contacted):** The `--limit 3` sandbox run targeted the top 3 `approved` accounts by `priority_score`, all of which came from `Hiring` (avg `95.0`); `Enterprise_Push` and `Funding_Expansion` have `0` contacted leads. No causal or statistical conversion claims can be made between signal types.
- **Simulated Inbound Replies:** The 3 replies (`evt-sim-positive-001`, `evt-sim-unsubscribe-002`, `evt-sim-objection-003`) were replayed deterministically from `data/fixtures/sample_webhook.json` over HTTPS rather than polled from a live IMAP/MX inbox.
- **Sandbox-Locked Outbound Email:** All Step 1 emails were routed exclusively to `ALLOWED_TEST_RECIPIENTS` with `[SANDBOX -> <prospect_email>]` subject tagging; zero emails were transmitted to real external prospect domains.
- **Labeled Synthetic Contacts:** 8 of 29 contacts lacking verified public emails are explicitly tagged `email_verification_status = "simulated_test"` so they are never confused with real verified contacts.
- **Temporary Live Tunnel Verification:** Live HTTPS webhook validation used local `uvicorn` + Cloudflare Quick Tunnel (`trycloudflare.com`) rather than an always-on cloud host; the `Dockerfile` remains portable for future container deployment.