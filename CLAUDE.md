# CLAUDE.md — working on ORCA AI

ORCA AI is ORCA Rehab's internal AI assistant (Phase 1: meeting intelligence). It's a healthcare
context: treat all meeting content as potentially containing PHI/PII/HR data.

## Read first
- `docs/ARCHITECTURE.md`: contracts, lifecycle, modes, idempotency, HTTP surface, ownership.
- `app/domain/` holds the shared contracts: enums, boundary models, ports (Protocols), lifecycle, mode matrix.
  Change these deliberately. Every adapter and test depends on them.

## Commands
```bash
python3.13 -m venv .venv && .venv/bin/pip install -e ".[dev,all-providers]"
./scripts/local_db.sh start            # isolated Postgres on 127.0.0.1:55432 (user orca_dev)
.venv/bin/alembic upgrade head         # local DB only
make run-local                         # uvicorn in MOCK mode on :8080
.venv/bin/pytest                       # all tests (unit + integration + security + acceptance)
.venv/bin/ruff check . && .venv/bin/mypy app
```

## Non-negotiable rules
- Default mode is **MOCK**. Never point local runs or tests at real Google/AI/email endpoints.
  Tests mock HTTP with `respx`, and unmocked hosts must fail.
- Never commit secrets. Secret Manager *resource names* go in config, never values.
- Never log transcript text, prompts, AI output, email bodies, tokens or secrets. Logging goes
  through `app.security.redaction`.
- Never trust AI output for recipients, permissions or actions. The model has no tools.
  Recipients come only from trusted calendar/directory data via `MeetingPolicy.authorize_recipients`.
- Transcripts are untrusted input. Keep them delimited in prompts.
- Every side effect checks `app.domain.modes.capabilities_for(settings.mode)`.
- Every state change goes through `app/domain/lifecycle.py`, with optimistic locking.
- Jobs must be idempotent: the DB `processing_jobs` row is the source of truth, and Cloud Tasks only triggers it.
- Process transcripts per **meeting instance**. Associate them by conference-record time window,
  never by Meet space alone.
- Never run migrations or Terraform against production from a dev machine. No `terraform apply` by agents.
- Do not claim HIPAA compliance. See `docs/COMPLIANCE_CHECKLIST.md`.

## Layout
`app/api` HTTP · `app/webhooks` Google push receivers · `app/workers` job runner ·
`app/meetings` orchestration · `app/integrations` Google adapters (+ `mock_workspace`) ·
`app/intelligence` AI providers/prompts/guards · `app/notifications` Gmail/Chat/templates ·
`app/security` `app/permissions` `app/audit` · `app/database` ORM/repos/UoW/retention ·
`migrations/` Alembic · `infrastructure/terraform` · `tests/{unit,integration,security,acceptance}`.
