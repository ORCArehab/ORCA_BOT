# ORCA AI

ORCA AI is ORCA Rehab's internal AI assistant. **Phase 1 is meeting intelligence**: an employee
invites `orcabot@orcarehab.com` to a Google Calendar meeting that uses Google Meet. After the
meeting, ORCA AI:
- retrieves the native Meet transcript it is authorized to read;
- produces a validated, citation-backed structured summary with a configurable AI provider;
- after human review during the pilot, delivers the recap by Gmail, and optionally Google Chat.

It's a stateless FastAPI service on Cloud Run with Cloud SQL Postgres, Cloud Tasks, Pub/Sub and
Cloud Scheduler. It needs no servers or browser automation, and does not use
Recall.ai or the Meet Media API. The optional phone dial-in uses a RingCentral SIP device (or
Twilio's REST API), not a browser.

> **Status:** implemented and tested against mocks and an HTTP-level Google Workspace simulator.
> **Not yet verified against the live orcarehab.com tenant** and **not deployed**. See
> `docs/AGENT_REPORT.md` for exactly what is functional, what is simulated, and what still needs
> live verification. The system is built with HIPAA-oriented controls but is **not** claimed to be
> HIPAA compliant (see `docs/COMPLIANCE_CHECKLIST.md`).

## How it works

```mermaid
sequenceDiagram
  participant O as Organizer
  participant C as Google Calendar
  participant A as ORCA AI (Cloud Run)
  participant M as Meet REST / Docs
  participant L as AI provider
  O->>C: invite orcabot@orcarehab.com
  C-->>A: push → sync → policy checks → accept (bot RSVP only)
  A->>M: Workspace Events subscription (conference started, transcript generated)
  M-->>A: transcript.fileGenerated (Pub/Sub, OIDC)
  A->>M: read transcript entries (fallback: Doc attached to this event)
  A->>L: structured analysis (transcript = untrusted, delimited data; no tools)
  A->>A: deterministic guards → PENDING_REVIEW
  O->>A: approve
  A-->>O: Gmail recap (organizer-only by default) + optional Chat card
```

Details: `docs/ARCHITECTURE.md`.

**Phone dial-in transcription.** ORCA Rehab's Workspace edition (Business Starter) has no Meet
transcripts, so ORCA AI can instead join an invited meeting **by phone**:
1. It dials the Meet number and PIN (or, for a RingCentral Video meeting, the dial-in number,
   meeting ID and phone password), announces that it is recording, and stays silent.
2. The call is placed through RingCentral by a small phone agent (`phone-agent/`) or,
   alternatively, through Twilio, and the audio is recorded.
3. Google Cloud Speech-to-Text transcribes it, with speakers labelled "Speaker 1", "Speaker 2"
   and so on.
4. The transcript goes through the same analysis, review and delivery pipeline.

This is off by default (`ORCA_PHONE_DIALIN_ENABLED`). Setup, safety controls, consent and the
live verification checklist are in `docs/PHONE_DIALIN.md`.

## Quick start (local, MOCK mode: no Google, no AI, no email)

```bash
python3.13 -m venv .venv
.venv/bin/pip install -e ".[dev,all-providers]"
cp .env.example .env                          # safe defaults: MOCK, delivery disabled
./scripts/local_db.sh start                   # isolated Postgres on 127.0.0.1:55432
.venv/bin/alembic upgrade head                # local database only
.venv/bin/python scripts/mock_demo.py         # full synthetic meeting → COMPLETED
make run-local                                # API on http://localhost:8080 (MOCK)
```

Alternatively, use Docker: `docker compose up --build`, which runs Postgres 16 on port 5433, migrations and the app in MOCK mode.

## Tests and checks

```bash
.venv/bin/pytest                  # everything: unit, integration, security, acceptance
make test-unit | test-integration | test-acceptance
.venv/bin/ruff check . && .venv/bin/mypy app
make tf-validate                  # terraform fmt/validate, no cloud access
```

The tests never touch the network. A session-wide guard blocks non-local DNS, and Google
is simulated at the HTTP layer. See `docs/TESTING.md`.

## Operating modes

| Mode | Google | AI | Calendar changes | Delivery | Approval |
|---|---|---|---|---|---|
| **MOCK** (default) | in-memory mocks | mock provider | mock | never | optional |
| READ_ONLY | real, read | none | none | none | n/a |
| PREVIEW | real | real (allowlisted) | none | none (preview only) | required |
| PILOT | real | real (allowlisted) | yes | organizer allowlist + recipient policy | required |
| PRODUCTION | real | real (allowlisted) | yes | policy | configurable |

Additional safeguards:
- PRODUCTION requires `ORCA_ENVIRONMENT=production` and `ORCA_PRODUCTION_ENABLED=true`.
- Outside PRODUCTION, only meetings marked synthetic are processed, unless PILOT is combined with `ORCA_ALLOW_REAL_MEETING_DATA=true`.
- `ORCA_DELIVERY_ENABLED=false` is a master kill switch for all delivery.

## Repository layout

```
app/
  api/            routes (health, /api/v1 review API, /internal tasks+scheduler, chat app), errors
  core/           config, logging, exceptions, clock, request context
  domain/         SHARED CONTRACTS: enums, boundary models, ports, lifecycle, mode matrix
  integrations/   google_common, google_auth, google_calendar, google_meet, google_docs,
                  gmail, google_chat, mock_workspace, transcripts.py, factory.py
  intelligence/   providers (openai, vertex_gemini, anthropic, mock), prompts, schemas,
                  analyzer/summarizer, action_items (guards), injection, pricing
  meetings/       orchestration + job handlers for the lifecycle
  notifications/  templates, rendering, distribution, organizer notices, preview, chat commands
  permissions/    directory, RBAC, meeting policy
  security/       auth, request verification, redaction, secrets, config guard
  audit/          audit service
  database/       ORM models, session/UoW, repositories, retention
  workers/        job runner, dispatchers (Cloud Tasks / inline), registry
  webhooks/       Calendar push + Workspace Events (Pub/Sub) receivers
  container.py    dependency-injection container
  main.py         create_app()
migrations/       Alembic (async) + least-privilege SQL
infrastructure/   terraform (modules + envs/staging, envs/production), cloudrun
scripts/          authorize_bot.py, mock_demo.py, local_db.sh, local_dev.sh, deploy/*
tests/            unit, integration, security, acceptance (Google simulator), fixtures
docs/             see below
```

## Documentation

| Document | Contents |
|---|---|
| `docs/ARCHITECTURE.md` | Contracts, lifecycle, modes, jobs/idempotency, HTTP surface, verified Google facts |
| `docs/GOOGLE_WORKSPACE_SETUP.md` | Bot account, OAuth, APIs, Meet transcription, Chat app, Gmail, subscriptions |
| `docs/OAUTH_SCOPES.md` | Every scope, why it's needed, and the scopes deliberately not requested |
| `docs/GOOGLE_CLOUD_SETUP.md` | Project, IAM, secrets, Pub/Sub, Tasks, Scheduler, shared Cloud SQL |
| `docs/DATABASE.md` | Schema, concurrency model, retention, least privilege, pgvector plan |
| `docs/API.md` | Endpoints, auth, error format |
| `docs/AI_PROVIDERS.md` | Providers, structured output, guardrails, chunking, cost tracking |
| `docs/NOTIFICATIONS.md` | Email/Chat templates, recipient policy, delivery semantics |
| `docs/SECURITY.md` / `docs/COMPLIANCE_CHECKLIST.md` | Threat model and controls / HIPAA readiness items |
| `docs/DEPLOYMENT.md` | Local dev, staging/production deploys, rollback, runbook |
| `docs/COST_ESTIMATE.md` | Incremental monthly cost for 25–250 meeting-hours |
| `docs/TESTING.md` | Test strategy, Google simulator, mapping of the 30 required scenarios to tests |
| `docs/AGENT_REPORT.md` | Consolidated development report |
