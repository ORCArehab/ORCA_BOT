# ORCA AI — incremental monthly cost estimate

> **These are ESTIMATES**, not quotes. They are built from the assumptions below and from list
> prices read from official pricing pages on **2026-12-16**. All amounts are USD per month,
> before taxes and before any negotiated discount. Region: `us-central1` (Cloud Run Tier 1).
> Re-check the prices before budgeting. AI model prices in particular change often; the table
> includes two price changes that take effect Dec 2026 / Jan 2027.

## 1. What is existing and what is incremental

| Category | Item | Treated as |
|---|---|---|
| **Existing** | Google Workspace licences for employees | existing, not counted |
| **Existing** | The bot user seat `orcabot@orcarehab.com` | **existing/separately budgeted**. If the seat is a *new* licence, add one seat of the Workspace edition that supports Meet transcripts (edition pricing not verified here) |
| **Existing** | The shared Cloud SQL instance (vCPU, RAM, HA, backups) | existing. ORCA AI adds only a small amount of **storage** and a few connections |
| **Existing** | Google Meet REST API and Calendar API usage | no charge. The Meet API page states "All use of the Google Meet API is available at no additional cost"; Calendar is free within quota |
| **Incremental** | Cloud Run, Cloud Tasks, Pub/Sub, Cloud Scheduler, Secret Manager, Cloud Logging, Artifact Registry, Cloud SQL storage, AI tokens | counted below |

## 2. Assumptions

| # | Assumption | Value |
|---|---|---|
| A1 | Speech rate in meetings | 9,000–12,000 words per meeting-hour. We use **10,000** |
| A2 | Tokens per word (English, modern tokenizers) | ≈ 1.33 → **~13.3k tokens**/hour, plus ~15% for speaker labels and timestamps → **~15k transcript tokens per meeting-hour** |
| A3 | Prompt overhead | `ORCA_AI_CHUNK_TOKENS = 12000` gives ~2 chunk calls plus 1 merge call per hour, each with ~3k tokens of system prompt and schema |
| A4 | AI **input** per meeting-hour | 15k + 3×3k + ~3k merge input ≈ 30k, **+20% margin** for validation repairs and retries → **36,000 input tokens** |
| A5 | AI **output** per meeting-hour | ~1.5k per chunk + ~2k final structured summary ≈ 5k, +20% → **6,000 output tokens** |
| A6 | Average meeting length | 45 min, so 25/50/100/250 meeting-hours ≈ 33/67/133/333 meetings |
| A7 | HTTP requests per meeting | ~25 (Calendar push, 2 Meet events, ~10 Cloud Tasks job runs, a few reviewer API calls) |
| A8 | Fixed background traffic per environment | Scheduler: reconcile every 10 min (4,320/mo), renew every 6 h (120), retention daily (30) ≈ 4,500 requests and **~6,000 instance-seconds**/month, including cold starts |
| A9 | Cloud Run billed time per meeting-hour | **~150 instance-seconds**. The AI call wall time is billed because CPU is allocated during requests. The service has 1 vCPU and 0.5 GiB, and min instances = 0 |
| A10 | Transcript storage | `REFERENCE_ONLY` (default): no transcript text is stored. Summaries, actions and audit come to ~15–20 KB per meeting |
| A11 | Logs | < 1 GiB/month per environment (no transcript content is logged) |
| A12 | Images | ~15 retained versions. Layers are shared, so ≈ 1 GiB in Artifact Registry. The local build is 385 MB uncompressed |
| A13 | Secrets | 5 active versions per environment (4 base secrets + 1 AI key). The app caches secret reads, so access operations stay under 10k per month |

## 3. Unit prices used (verified 2026-12-16)

| Service | Price | Free tier | Source |
|---|---|---|---|
| Cloud Run (request-based) | $0.000024 per vCPU-s, $0.0000025 per GiB-s, $0.40 per 1M requests | 180,000 vCPU-s, 360,000 GiB-s and 2M requests per month, **per billing account** | https://cloud.google.com/run/pricing |
| Cloud Run Jobs | $0.000018 per vCPU-s, $0.000002 per GiB-s, 1 min minimum | 240k vCPU-s and 450k GiB-s | same |
| Cloud Tasks | $0.40 per 1M billable operations | first 1M per month | https://cloud.google.com/tasks/pricing |
| Pub/Sub | $40 per TiB throughput, 1 KB minimum per request | first 10 GiB per month | https://cloud.google.com/pubsub/pricing |
| Cloud Scheduler | $0.10 per job per month | **3 jobs per billing account** | https://cloud.google.com/scheduler/pricing |
| Secret Manager | $0.06 per active version per month; $0.03 per 10k accesses | 6 versions and 10k accesses per billing account | https://cloud.google.com/secret-manager/pricing |
| Cloud Logging | $0.50 per GiB ingested (includes 30-day retention) | 50 GiB per project per month | https://cloud.google.com/stackdriver/pricing |
| Artifact Registry | ≈ $0.10 per GiB-month | 0.5 GiB per billing account | https://cloud.google.com/artifact-registry/pricing |
| Cloud SQL SSD storage | ≈ $0.17 per GiB-month (derived from $0.000232877 per GiB-hour) | none | https://cloud.google.com/sql/pricing |
| Meet REST API | no charge | | https://developers.google.com/workspace/meet/api/guides/limits |
| Workspace Events API | no price is listed; delivery is billed as Pub/Sub. **No-charge status UNVERIFIED** | | https://developers.google.com/workspace/events/guides/limits |
| Cloud Monitoring alert policies and uptime checks | **UNVERIFIED** (not researched). Expected to be cents per month for 4 conditions | | https://cloud.google.com/stackdriver/pricing |

**Free tiers are pooled per billing account.** If other workloads on the same billing account
already use up the Cloud Run, Scheduler or Secret Manager free tiers, the "no free tier" column
applies. The tables below show both columns.

## 4. Infrastructure cost per environment (excluding AI)

Production environment. Staging is shown separately in §6.

| Item | 25 h | 50 h | 100 h | 250 h |
|---|---|---|---|---|
| Cloud Run (A8 + A9; 9.75k / 13.5k / 21k / 43.5k instance-s) | $0.25 | $0.34 | $0.53 | $1.10 |
| Cloud Tasks (< 10k ops) | $0.00 | $0.00 | $0.00 | $0.00 |
| Pub/Sub (< 1 MB) | $0.00 | $0.00 | $0.00 | $0.00 |
| Cloud Scheduler (3 jobs) | $0.30 | $0.30 | $0.30 | $0.30 |
| Secret Manager (5 versions) | $0.30 | $0.30 | $0.30 | $0.30 |
| Cloud Logging (< 1 GiB, inside the 50 GiB free allotment) | $0.00 | $0.00 | $0.00 | $0.00 |
| Artifact Registry (~1 GiB) | $0.10 | $0.10 | $0.10 | $0.10 |
| Cloud SQL incremental storage (< 0.1 GiB in year 1) | $0.02 | $0.02 | $0.02 | $0.02 |
| Migration job runs (~4/month × 1 min, inside free tier) | $0.00 | $0.00 | $0.00 | $0.00 |
| **Infra subtotal, no free tier** | **≈ $0.97** | **≈ $1.06** | **≈ $1.25** | **≈ $1.82** |
| **Infra subtotal, free tiers available** | ≈ $0.10–0.40 | ≈ $0.10–0.40 | ≈ $0.10–0.40 | ≈ $0.10–0.40 |

Notes:
* Cloud Run stays far below the free tier (43.5k of 180k vCPU-s at 250 h). Keeping
  `min_instances = 0` matters most here. Each always-on instance would add about
  $6.6/month idle (2.6M s × $0.0000025 for CPU, plus memory).
* Pub/Sub and Cloud Tasks volumes are tiny: a few messages per meeting.

## 5. AI token cost (incremental, by provider and model tier)

Per meeting-hour: **36k input + 6k output tokens** (A4/A5). These are standard list prices;
batch, caching and regional surcharges are not applied.

| Model (as named on the pricing page) | $ per 1M in / out | $ per meeting-hour | 25 h | 50 h | 100 h | 250 h |
|---|---|---|---|---|---|---|
| OpenAI gpt-6-luna | $0.10 / $0.50 | $0.0066 | $0.17 | $0.33 | $0.66 | $1.65 |
| Anthropic Claude Haiku 5.5 (prompt ≤ 100K) | $0.10 / $0.50 | $0.0066 | $0.17 | $0.33 | $0.66 | $1.65 |
| Gemini 3.1 Flash-Lite (Vertex) | $0.25 / $1.50 | $0.0180 | $0.45 | $0.90 | $1.80 | $4.50 |
| Gemini 3.5 Flash-Lite (Vertex) | $0.30 / $2.50 | $0.0258 | $0.64 | $1.29 | $2.58 | $6.45 |
| Gemini 4 Hydrogen (Vertex) | $1.50 / $7.50 | $0.0990 | $2.47 | $4.95 | $9.90 | $24.75 |
| Gemini 3.8 Flash (Vertex), price **from 2027-01-01** | $1.50 / $7.50 | $0.0990 | $2.47 | $4.95 | $9.90 | $24.75 |
| OpenAI gpt-6.2-sol | $2 / $10 | $0.1320 | $3.30 | $6.60 | $13.20 | $33.00 |
| Anthropic Claude Sonnet 5.5 | $2 / $10 | $0.1320 | $3.30 | $6.60 | $13.20 | $33.00 |
| Gemini 4 Neon (Vertex) | $3 / $15 | $0.1980 | $4.95 | $9.90 | $19.80 | $49.50 |
| Anthropic Claude Opus 5.5 | $4 / $20 | $0.2640 | $6.60 | $13.20 | $26.40 | $66.00 |
| OpenAI gpt-6.3-astra | $8 / $40 | $0.5280 | $13.20 | $26.40 | $52.80 | $132.00 |

Sources and caveats:
* Sources, all read 2026-12-16:
  * OpenAI: https://developers.openai.com/api/docs/pricing (short-context prices).
  * Vertex AI: https://cloud.google.com/vertex-ai/generative-ai/pricing (global endpoint;
    **regional endpoints cost about 10% more**).
  * Anthropic: https://platform.claude.com/docs/en/about-claude/pricing.
* The Google and OpenAI pages were read through a summarising fetch tool, not as raw HTML.
  Re-confirm the figures before committing a budget.
* Anthropic: models from Claude 4.7 onward produce about **30% more tokens** for the same text,
  so scale the Claude rows by about 1.3. US-only inference routing (`inference_geo: "us"`)
  adds 10%. The Batch API halves prices, but it does not fit the near-real-time flow.
* Vertex: the promotional Gemini 3.x Flash price ($0.75 / $3.75) ends 2026-12-31. Gemini 4
  Carbon and Argon rose to $4 / $20 on 2026-12-01.
* Only providers with a signed BAA/DPA may be allowlisted (`ORCA_AI_PROVIDER_ALLOWLIST`). Cost
  does not justify choosing a provider; compliance comes first (`docs/AI_PROVIDERS.md`).

## 6. Totals (production + staging)

Staging is assumed to process ~10 synthetic meeting-hours per month with a cheap model. Its
fixed cost is about **$0.90/month** without free tiers (reconcile traffic, 3 scheduler jobs,
5 secret versions, a small image repository) and about $0 with free tiers.

| Scenario (production meeting-hours/month) | 25 h | 50 h | 100 h | 250 h |
|---|---|---|---|---|
| Infra prod + staging, no free tier | ≈ $1.9 | ≈ $2.0 | ≈ $2.2 | ≈ $2.7 |
| + AI, cheapest tier (gpt-6-luna / Haiku 5.5) | ≈ $2.0 | ≈ $2.3 | ≈ $2.8 | ≈ $4.4 |
| + AI, mid tier (Sonnet 5.5 / gpt-6.2-sol) | ≈ $5.2 | ≈ $8.6 | ≈ $15.4 | ≈ $35.7 |
| + AI, mid tier with Claude tokenizer ×1.3 (Sonnet 5.5) | ≈ $6.2 | ≈ $10.6 | ≈ $19.4 | ≈ $45.6 |
| + AI, top tier (Opus 5.5) | ≈ $8.5 | ≈ $15.2 | ≈ $28.6 | ≈ $68.7 |

**Conclusion.** Incremental Google Cloud infrastructure costs **about $1–3/month** at every
scenario. Cost is driven almost entirely by the **AI model choice**: from under $2/month with a
small model up to about $130/month with the most expensive tier at 250 meeting-hours. Neither
the existing Workspace licences nor the shared Cloud SQL instance changes materially.

## 7. What would change these numbers

* Long transcripts beyond `ORCA_AI_MAX_INPUT_TOKENS`, or more chunking, raise input tokens
  roughly linearly.
* Setting `min_instances ≥ 1` adds about $7/month per instance.
* `TEMPORARY` or `PERSISTENT` transcript storage adds about 80 KB per meeting-hour of Cloud SQL
  storage, which is still under $0.10/month at 250 h.
* High log verbosity (DEBUG) in production could exceed the 50 GiB free allotment. Keep INFO.
* A new Workspace seat for the bot, if not already budgeted (see §1).
