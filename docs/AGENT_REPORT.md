# ORCA AI Phase 1: consolidated development report

Date: 2026-12-16. Lead orchestrator plus 8 specialized agents. Each agent's detailed report is in
`docs/agent_reports/AGENT_1.md` … `AGENT_8.md`.

Status labels used throughout:
- **Functional**: implemented and exercised end-to-end locally.
- **Simulated**: tested only against mocks or the HTTP-level Google simulator.
- **Unverified**: needs the live orcarehab.com tenant or GCP project.

**Nothing has been deployed.** No real Google, AI, email or Chat call was made on purpose. One
incident happened: an early AI unit-test run sent placeholder-key requests to the public
OpenAI/Anthropic endpoints. They were rejected with HTTP 401 and carried no real data. A
project-wide network guard now prevents this (see §6).

## 1. What each agent implemented

| Agent | Delivered |
|---|---|
| Lead | Phase A discovery and Google API research. Shared contracts: `app/domain/*`, config, exceptions, ORM schema draft, `docs/ARCHITECTURE.md`. Ownership boundaries, the 10 contract change rounds, integration, the test network guard, `scripts/mock_demo.py`, README/CLAUDE.md, this report |
| 1 Backend | App factory and lifespan, DI container, JSON logging with redaction and trace correlation, error handling, health/readiness, durable job runner (leases + heartbeat, backoff, idempotency, permanent vs retryable), Cloud Tasks and inline dispatchers. Meeting orchestration for all 9 job types (calendar sync, invitation policy/accept, reschedule/cancel, Meet events, transcript polling, analysis, review, distribution, renewals, retention, reconcile with orphan sweep). `/api/v1` review API, internal endpoints, `docs/API.md` |
| 2 Workspace | Google HTTP core (retry/backoff, 401 refresh, error mapping). Bot OAuth credential provider. Calendar (incremental sync, 410 resync, bot-only RSVP), Meet REST, Workspace Events, Docs clients. Meet event parser. Transcript service with per-instance time-window association and a Docs-attachment fallback. `MockWorkspace`. Calendar and Pub/Sub webhooks with replay/freshness checks. `scripts/authorize_bot.py`, `GOOGLE_WORKSPACE_SETUP.md`, `OAUTH_SCOPES.md` |
| 3 Database | Async engine and UoW, 7 repositories (atomic job claim/lease, optimistic locking, delivery CAS, replay guard), retention and deletion (transcripts, summaries, titles/participants, audit), Alembic migration plus production guard, least-privilege SQL roles, synthetic fixtures, `DATABASE.md` (incl. pgvector plan) |
| 4 AI | Provider interface. OpenAI (Responses + strict schema), Vertex Gemini (google-genai), Anthropic (structured output), deterministic mock. Allowlist registry (explicit fallback only; sensitive-meeting gate). Versioned prompt with randomized delimiters. Token-aware chunking and merge, repair attempt, cost tracking. Deterministic guards for citations, invented items, assignees, dates and dedupe. Prompt-injection detection forcing review. `AI_PROVIDERS.md` |
| 5 Notifications | Gmail sender (bot identity, send-only), Google Chat sender (app identity, idempotent `requestId`), mocks. Branded HTML and text templates with the exact subject format and 10 sections, escaped AI content. Distribution service (approved only, trusted recipients, per-recipient delivery rows, partial-failure retry, suppression modes). Organizer notices. Preview. Chat event endpoint and command interface (Phase-1 stub). `NOTIFICATIONS.md` + setup section |
| 6 Security | Redaction (incl. traceback data). Secret Manager and local secret providers. OIDC, channel-token and Chat request verification (3 modes). Principal auth (ID token / IAP, debug header local-only). Meeting policy (internal-only, pilot, real-data guard, sensitivity, recipient and access matrix, unknown-user strictness). Audit service. Runtime config guard. `SECURITY.md`, `COMPLIANCE_CHECKLIST.md`. Cross-reviews |
| 7 Infra | Multi-stage non-root Dockerfile, docker-compose, Makefile, local DB/dev scripts. Terraform modules (services, IAM with WIF and scoped bindings, secrets containers, Cloud Run v2, Tasks, Scheduler, migration job, Pub/Sub plus DLQ, monitoring/alerts) and staging/production envs. CI and manual, approval-gated deploy workflows. Dry-run deploy/rollback scripts. `GOOGLE_CLOUD_SETUP.md`, `DEPLOYMENT.md`, `COST_ESTIMATE.md` |
| 8 QA | HTTP-level Google Workspace simulator (OAuth, Calendar, Meet, Events, Docs, Drive, Gmail, Chat, Admin) with fault injection and crash simulation. 93 acceptance tests covering all 30 required scenarios plus modes, config refusal, real-data guard and real token verification. Independent findings F1–F10 and R1–R4. `TESTING.md` |

## 2. Repository structure

```
app/{api/routes, audit, core, database/repositories, domain, integrations/{gmail, google_auth,
     google_calendar, google_chat, google_common, google_docs, google_meet, mock_workspace},
     intelligence/{prompts, providers, schemas}, meetings, notifications/templates, permissions,
     security, webhooks, workers}, container.py, main.py
migrations/{env.py, versions/0001_*, sql/least_privilege.sql}
infrastructure/{terraform/{modules/*, envs/{staging, production}}, cloudrun}
scripts/{authorize_bot.py, mock_demo.py, local_db.sh, local_dev.sh, deploy/*}
tests/{unit/{backend, database, intelligence, notifications, security, workspace},
       integration/{backend, database}, security, acceptance/{simulator, support},
       fixtures/{synthetic, transcripts}}
.github/workflows/{ci.yml, deploy-staging.yml, deploy-production.yml}
docs/ (15 documents + agent_reports/)
Dockerfile, docker-compose.yml, Makefile, pyproject.toml, alembic.ini, .env.example
```

Size: about 18.4k lines of application code in 130 modules, and about 18.4k lines of tests.

## 3. Architecture overview

Stateless FastAPI on Cloud Run (scales to zero), backed by a dedicated `orca_ai` schema on the
existing Cloud SQL instance. Event sources:
- Calendar push (channel-token verified) → incremental sync.
- Workspace Events (Meet `conference.started`, `transcript.fileGenerated`) → Pub/Sub OIDC push.
- Cloud Scheduler (reconcile, renew, retention).

The `processing_jobs` table is the source of truth, and Cloud Tasks only triggers runs.
Leases, heartbeats and idempotency keys make retries and crashes safe. Each meeting instance
follows the lifecycle in `app/domain/lifecycle.py`, with optimistic locking. Every side effect is
gated by the mode capability matrix (`app/domain/modes.py`).

Diagrams: `docs/ARCHITECTURE.md` (component, sequence, state), `docs/SECURITY.md` (data
flow and trust boundaries), `docs/DATABASE.md` (ER), `docs/AI_PROVIDERS.md`.

## 4. Implemented features and their status

| Feature | Status |
|---|---|
| Invitation detection, policy (internal organizer, pilot allowlist, Meet link, real-data guard), bot-only accept, reschedule/cancel/recurring | Functional (MOCK) · Simulated (real adapters) · **Unverified live** |
| Per-instance conference/transcript association (reused Meet URLs) | Simulated |
| Workspace Events subscription per Meet space, renewal, Calendar watch renewal | Simulated · **Unverified live** (invitee event delivery) |
| Transcript retrieval via Meet REST, fallback to the Calendar-attached Doc, polling with deadline, NO_TRANSCRIPT / ACCESS_DENIED organizer notice | Simulated · **Unverified live** (non-joining invitee access) |
| AI analysis with 4 providers, structured output, chunking, guards, injection handling, cost tracking | Mock provider functional; real providers tested with mocked SDK transports only · **Unverified live** |
| Review workflow (PENDING_REVIEW → approve/reject), preview rendering | Functional (MOCK + API) |
| Gmail recap (organizer-only default), idempotent delivery rows, partial-failure retry, suppression modes | Simulated · **Unverified live** |
| Google Chat card delivery | Simulated with an opt-in resolver. **Fails closed by default** (see §7) |
| RBAC and per-meeting authorization, HR/clinical restrictions, audit, redaction, retention/deletion | Functional (tested against Postgres) |
| Durable jobs, crash/lease recovery, duplicate/out-of-order event handling, rate limits, credential expiry | Functional (Postgres) + Simulated |
| Infrastructure (Terraform, CI/CD, Docker) | Validated locally · **Not applied** |
| **Phone dial-in transcription** (RingCentral phone agent by default, or Twilio; Google Speech-to-Text; for Business Starter, which has no Meet transcripts) — `docs/PHONE_DIALIN.md` | Functional (MOCK) · adapters tested with mocked HTTP · phone agent tested with a fake SDK session · **Unverified live** · off by default |

## 5. Test results (final run, 2026-12-16, lead-verified, after adding phone dial-in)

| Suite | Passed | Failed | Skipped | xfail |
|---|---|---|---|---|
| Unit (`tests/unit`) | 609 | 0 | 0 | 0 |
| Integration, real Postgres (`tests/integration`) | 72 | 0 | 0 | 0 |
| Security regression (`tests/security`) | 313 | 0 | 0 | 0 |
| Acceptance, Google simulator (`tests/acceptance`) | 111 | 0 | 0 | 1 (strict) |
| **Total `pytest`** | **1105** | **0** | **0** | **1** |
| Phone agent (`phone-agent`, `node --test`) | 14 | 0 | 0 | 0 |

Phone dial-in added 42 tests:
- 32 unit tests for the Twilio adapter, signatures, TwiML/DTMF, Speech-to-Text parsing,
  dial-in extraction and settings;
- 10 acceptance tests: end to end, signature rejection, five gating cases, reschedule,
  retry versus no-redial on an unknown outcome, and a cancelled meeting.

The xfail is `test_24::…exactly_once_recorded_sent`. Gmail has no idempotency key, so
exactly-once email after a crash between Gmail accepting a message and the database commit is
impossible. The achievable at-most-once guarantee is tested and passes.

Other checks:
- `ruff check .` is clean, `mypy --strict app` is clean (142 files), and `tsc --noEmit` is clean for the phone agent.
- The phone-agent image builds (367 MB) and refuses to start without configuration.
- Alembic upgrade → downgrade → upgrade (0001 ↔ 0002) passes.
- `docker build` succeeds (389 MB, uid 10001), `/healthz` returns 200, and `/readyz` returns 503 with no DB.
- `terraform fmt -check` passes and `validate` succeeds for staging and production.
- `scripts/mock_demo.py` reaches COMPLETED.

**Not run:** `terraform plan/apply`, GitHub Actions, live Google/AI calls, load tests.

## 6. Security review findings

Agent 6 reviewed independently, Agents 2–5 and 7 cross-reviewed, and Agent 8 did a final review.
All Critical and High findings are closed.

- **Closed:** both webhooks returned 500 after committing (reserved log key). The startup security guard was never invoked. There was no event freshness check. ADMIN/IT got 404 on manage-only endpoints. The Docs fallback was missing. The directory override didn't reach the policy. A false failure notice followed an unconfirmed send. Lease loss and missing heartbeat could duplicate AI calls. Rejected invitations stored metadata. HR titles were visible to ADMIN/IT. Retention left titles and participants. Renaming a meeting could downgrade its sensitivity. Chat add-on auth was unsupported. Invited Chat members were unchecked. Deployer and Cloud SQL IAM were project-wide. Gmail quota 403s were treated as permanent. Transient Chat lookups were cached as negative.
- **Incident:** an AI test run reached `api.openai.com` and `api.anthropic.com` with the placeholder key `test-api-key-not-real`. The requests were rejected with 401 and contained no transcript, personal data or real credentials. Root cause: the SDKs use an HTTP stack that respx does not intercept. Fixed with injected transports plus a session-wide DNS guard (`tests/conftest.py`), which was verified to block external hosts.
- **Open (accepted for pilot, must be resolved before broad production):**
  - **R1 (Medium):** the staging/production directory is empty. Suspended or departed employees still on an invite are not filtered from recap recipients, and ADMIN/IT role access is unavailable. Mitigation for now: organizer-only recipient policy plus a PILOT organizer allowlist.
  - **L3:** the meeting list filters in Python, with no pagination.
  - The Workspace add-on body-token variant is unhandled.

## 7. Remaining technical limitations

1. **Live Google behaviour is unverified.** That covers:
   - whether a non-joining invited bot can read `transcripts.entries` (the Docs fallback covers a 403);
   - whether invitee subscriptions deliver both event types;
   - the transcript Doc layout the parser assumes;
   - whether Chat member listings return `email`.
2. **Google Chat recaps fail closed by default.** Enabling them requires the `admin.directory.user.readonly` scope plus the opt-in resolver.
3. Only the earliest transcript per meeting is used when transcription is restarted. Docs-sourced segments have no timestamps.
4. A delivery stuck in SENDING after a crash needs an operator. There is no API yet to mark it SENT or ABANDONED.
5. The directory adapter for the Employee Portal or Admin SDK is not implemented (mock only).
6. Token counting is approximate. Injection detection is an English heuristic. Assignee matching is name-based.
7. Retention runs as a single transaction without batching.

## 8. Required Google Workspace configuration (see `docs/GOOGLE_WORKSPACE_SETUP.md`)

- Bot account `orcabot@orcarehab.com`: a licence on an edition with Meet transcripts, and Calendar set to auto-add invitations.
- Meet transcription enabled in the Admin console (Apps → Google Workspace → Google Meet → Meet video settings → Meeting transcripts). Organizers must turn it on per meeting; inviting the bot does not.
- OAuth consent screen with user type Internal, plus a Desktop OAuth client. Run `scripts/authorize_bot.py` as the bot.
- Bot scopes (`docs/OAUTH_SCOPES.md`): `calendar.events`, `meetings.space.readonly`, `documents.readonly`, `gmail.send`, `userinfo.email`.
- Google Chat app (Chat API configuration): HTTP endpoint `/chat/events`, visibility restricted to orcarehab.com, non-add-on auth (`chat_app_auth_mode=project_number`).
- Admin approvals: app access controls trusting the OAuth client and the Chat app, plus the optional Admin SDK scope decision.

## 9. Required Google Cloud configuration (see `docs/GOOGLE_CLOUD_SETUP.md`)

APIs to enable:
- Calendar, Meet, Workspace Events, Docs, Gmail, Chat
- Pub/Sub, Cloud Tasks, Scheduler, Secret Manager, Run, SQL Admin, Artifact Registry
- Vertex AI (optional)

Then `terraform plan` and apply by the project owner. It creates:
- 6 service accounts and Workload Identity Federation for GitHub;
- the queue, scheduler jobs, topic plus DLQ, alerts and secret containers.

Also required:
- **Pub/Sub:** `meet-api-event-push@system.gserviceaccount.com` publisher on the topic.
- **Database:** the DBA creates the `orca_ai` database or schema on the existing instance, with migrator and runtime roles (`migrations/sql/least_privilege.sql`).
- **Org policy:** a Domain Restricted Sharing exception is needed for the public invoker binding (Calendar push and the Chat endpoint).

## 10. Required credentials and secrets (values added by an admin; never in git or Terraform)

- `orca-ai-{stg|prd}-bot-oauth`: OAuth client plus refresh token JSON, from `authorize_bot.py`.
- `…-calendar-channel-token`: a random value of at least 32 bytes.
- `…-database-url` and `…-migrations-database-url`.
- `…-openai-api-key` / `…-anthropic-api-key`, only if those providers are approved. Vertex uses the runtime SA, so it needs no key.
- GitHub: WIF provider and service-account variables, plus Environment reviewers.

## 11. Estimated monthly operating cost (incremental; see `docs/COST_ESTIMATE.md`)

| Meeting-hours/month | 25 | 50 | 100 | 250 |
|---|---|---|---|---|
| GCP infrastructure, per environment, no free tier | ≈ $0.97 | ≈ $1.06 | ≈ $1.25 | ≈ $1.82 |
| AI, cheapest tier (e.g. Claude Haiku 5.5 / gpt-6-luna) | $0.17 | $0.33 | $0.66 | $1.65 |
| AI, mid tier (Claude Sonnet 5.5 / gpt-6.2-sol) | $3.30 | $6.60 | $13.20 | $33.00 |

**Existing costs, not counted here:** Workspace licences (including the bot seat if it is already licensed) and the shared Cloud SQL instance.

**Basis:** prices were read on 2026-12-16 and should be re-confirmed before budgeting.

**Usage assumptions:** about 36k input and 6k output tokens per meeting-hour.

## 12. Local development commands

```bash
python3.13 -m venv .venv && .venv/bin/pip install -e ".[dev,all-providers]"
cp .env.example .env
./scripts/local_db.sh start
.venv/bin/alembic upgrade head
.venv/bin/python scripts/mock_demo.py
make run-local                 # http://localhost:8080, MOCK mode
.venv/bin/pytest               # full suite
.venv/bin/ruff check . && .venv/bin/mypy app && make tf-validate
docker compose up --build      # alternative all-in-Docker
```

## 13. Staging deployment commands (after §8–§10 are complete)

```bash
cd infrastructure/terraform/envs/staging
cp backend.hcl.example backend.hcl && cp staging.tfvars.example staging.tfvars   # no secrets
gcloud auth application-default login
terraform init -backend-config=backend.hcl
terraform plan -var-file=staging.tfvars -out=staging.plan    # review with project owner, then apply
# add secret versions (gcloud secrets versions add … --data-file=-)
# then GitHub → Actions → deploy-staging → Run workflow (build, migrate, --no-traffic deploy, smoke, shift)
# operator fallback:
scripts/deploy/deploy_staging.sh            # dry run
scripts/deploy/deploy_staging.sh --execute
scripts/deploy/rollback.sh --env=staging --revision=<previous-rev> --execute
```

Start staging in `ORCA_MODE=READ_ONLY`, then PREVIEW, then PILOT with an organizer allowlist.

## 14. Manual steps required from you

1. Decide whether to commit and push this code. The GitHub repo `ORCArehab/ORCA_BOT` is **public**: consider making it private first. No secrets are in the tree.
2. Workspace admin: license and configure the bot, trust the OAuth client and the Chat app, and decide on `admin.directory.user.readonly` (Chat delivery and R1).
   - **Business Starter has no Meet transcripts** (checked in the Admin console on 2026-12-16), so use the phone dial-in (`docs/PHONE_DIALIN.md`).
   - ORCA Rehab chose **RingCentral**. That needs one more RingEX license for a bot extension with an "Existing Phone" SIP device, the phone-agent image, `enable_phone_dialin = true` and `phone_agent_image` in Terraform, the SIP credentials in Secret Manager, written BAA confirmation, counsel approval of the announcement, and the live checklist in `docs/PHONE_DIALIN.md`.
3. Verify BAAs and coverage (`docs/COMPLIANCE_CHECKLIST.md`):
   - Google Workspace, including Meet transcripts;
   - Google Cloud, including Vertex/"Gemini platform";
   - OpenAI and Anthropic before allowlisting them.

   Then set `ORCA_AI_PROVIDER_ALLOWLIST` and `ORCA_AI_SENSITIVE_PROVIDER_ALLOWLIST`.
4. Project owner: review and apply the Terraform plan. DBA: create the schema and roles. Admin: add the secret versions.
5. Run `scripts/authorize_bot.py` as the bot, then the live verification checklist in `docs/GOOGLE_WORKSPACE_SETUP.md`, with a synthetic test meeting.
6. Approve the pilot: organizer allowlist, workforce notice and consent for transcription, retention periods.

## 15. Recommended next phase

1. **Live tenant verification** in READ_ONLY, then PREVIEW: settle every Unverified item in §7.1 and calibrate the transcript Doc parser.
2. **Real directory adapter** (Employee Portal or Admin SDK). This closes R1, enables ADMIN/IT roles, and enables Chat member resolution.
3. An operator API/UI for review and unconfirmed deliveries, plus pagination and SQL filtering for meeting lists.
4. Multi-transcript meetings, and Doc timestamps.
5. Then the Phase-2 modules on the same ports:
   - employee action-item tracking and reminders;
   - the conversational Chat assistant (permission-scoped);
   - pgvector meeting search.
