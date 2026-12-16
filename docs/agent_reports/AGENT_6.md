# Agent 6 — Security, Privacy & Compliance — Report

## 1. Implementation summary

| File | What |
|---|---|
| `app/security/redaction.py` | `redact(value, *, mask_emails=True)` total/recursive (dict/list/tuple/set/pydantic/dataclass/bytes/exceptions/unknown objects, cycle + depth safe, never raises, never mutates); key-based redaction (credentials + content keys) and pattern scrubbing (Bearer/Basic, JWT, `ya29.`, `1//`, `GOCSPX-`, `sk-*`, `AIza*`, PEM private keys, credential query params, SSN, US phone, labelled DOB/MRN/patient id, partial email masking). `Redactor` (port), `RedactingFilter` (logging filter), `scrub_text`, `is_sensitive_key`. |
| `app/security/secrets.py` | `SecretManagerProvider` (async client via ADC, lazily created, 60 s TTL cache, lock, `set_secret` adds a version and invalidates cache, errors translated without values). `LocalSecretProvider` (`ORCA_LOCAL_SECRET__<SECRET_ID>` env or seeded dict; raises `ConfigurationError` outside local/test). `parse_secret_name`, `local_env_var_for`. |
| `app/security/verification.py` | `GoogleRequestVerifier` (Google OIDC: RS256 + certs cache honoring max-age, rotation-aware kid refresh, iss/aud/exp/iat/nbf ±30 s, lifetime ≤ 1 h, `email_verified`, SA allowlist, empty allowlist rejected outside local/test, alg allowlist blocks `none`/HS256); calendar channel token constant-time (multi-token rotation); Chat verification in both documented modes (project number → self-signed JWT by `chat@system.gserviceaccount.com`, Chat x509 certs; endpoint URL → Google OIDC with `email == chat@…`, `aud = {public_base_url}/chat/events`) — verified against current Chat docs 2026-12-16; `verify_user_id_token` (`hd` enforced) and `verify_iap_assertion` (ES256, JWK). `check_event_freshness`, `parse_rfc3339`, `constant_time_match`. `StaticTestVerifier` (fake tokens `orca-test-oidc-token[:sa]`, `orca-test-chat-token`; refuses construction outside local/test). |
| `app/security/auth.py` | `get_principal` dependency (container from `request.app.state.container`): debug header (local/test only; **401 elsewhere**) → IAP assertion → Google ID token; `hd` = org domain; roles from Directory; inactive → 401; unknown org user → EMPLOYEE. |
| `app/security/config_guard.py` | `validate_runtime_security(settings, environ=None) -> list[str]`, `enforce_runtime_security(...)` (raises in staging/production, warns in local/test). |
| `app/security/factory.py` | `build_security(settings, *, uow_factory, clock, http) -> SecurityBundle` (exact six attributes). Local/test: LocalSecretProvider (seeded channel token `local-test-channel-token`) + StaticTestVerifier + synthetic MockDirectory. Staging/prod: SecretManagerProvider + GoogleRequestVerifier + **empty** directory. |
| `app/permissions/directory.py` | `MockDirectory` (synthetic users, programmable: add/set_active/set_roles/remove) + Employee-Portal adapter rules. |
| `app/permissions/rbac.py` | `has_any_role`, `is_operator`, `require_roles`, `parse_roles`; role-capability table. |
| `app/permissions/policy.py` | `DefaultMeetingPolicy` (is_internal, classify_sensitivity, evaluate_invitation, authorize_recipients, check_meeting_access, `attach_space_member_resolver`). Grants via `uow.meetings.list_explicit_permissions` or injected `grants_lookup`. |
| `app/audit/service.py` | `AuditService` (drop content keys → `_removed_keys`, redact (emails kept), cap 8 KiB, own transaction, `orca.audit` log line, request id from `app.core.request_context`, never raises, ERROR on failure). |
| `docs/SECURITY.md`, `docs/COMPLIANCE_CHECKLIST.md` | Threat model + controls; HIPAA readiness checklist. |

Authorization decisions (see SECURITY.md §4): organizer → all; explicit grant → that permission;
internal attendee → VIEW_SUMMARY on STANDARD/CONFIDENTIAL; ADMIN → MANAGE everywhere +
VIEW/APPROVE on STANDARD only; IT → MANAGE only; HR role → nothing automatic; VIEW_TRANSCRIPT
organizer/grant only; inactive/external/bot → deny everything (even organizer).

## 2. Tests

Command (project root): `.venv/bin/python -m pytest tests/unit/security tests/security -q -p no:cacheprovider`
Result: **385 passed, 0 failed, 0 skipped** (≈1 s, no network, no DB).
(Note: plain `.venv/bin/pytest` cannot import `app` because the project is not installed and
`pythonpath` is not configured in pyproject — use `python -m pytest`; lead may add
`pythonpath = ["."]`.)

`ruff check app/security app/permissions app/audit tests/security tests/unit/security` → clean.
`mypy --strict app/security app/permissions app/audit` → no issues (13 files).

Coverage of required scenarios: full authorization matrix (9 principals × 4 sensitivities × 4
permissions = 144 cases), HR meeting vs unauthorized employee/HR/ADMIN/IT, participant
deactivated in directory, inactive organizer, external organizer/recipients, lookalike domains
(incl. Cyrillic homograph, subdomains, `.evil.com` suffix), AI-provided recipients ignored,
HR/CLINICAL organizer-only, pilot allowlists, Chat space allowlist + per-member authorization +
resolver failure fails closed, redaction (tokens, transcript records, PHI-like patterns, any
type, logging filter), OIDC (valid, expired, leeway, wrong aud/iss/SA, unverified email, future
iat, long lifetime, wrong key, unknown kid, `alg=none`, HS256 confusion, tampered payload,
malformed headers, cert endpoint 503, cache), Chat (both modes), IAP, ID token `hd`,
channel token + rotation, freshness window, StaticTestVerifier/LocalSecretProvider/debug
header refused in staging/production, exact mode capability matrix, Settings invariants,
config guard findings, factory selection.

Full repo run (excluding `tests/integration`): 701 passed, 13 failed — all 13 failures are
caused by A2's webhook (see finding F1), none by A6 code.

## 3. Known limitations

* Directory is a mock. In staging/production it is intentionally **empty** (a real employee
  whose address collides with a synthetic one must not gain ADMIN). Consequence: no ADMIN/IT
  roles and no `active` enforcement in deployed environments until a real adapter exists.
* IAP audience / principal audience / transcript-persistence approval flag are read via
  `getattr(settings, …)` + env fallback (`ORCA_IAP_AUDIENCE`, `ORCA_PRINCIPAL_AUDIENCE`)
  because they are not Settings fields yet (see contract requests).
* Regex PHI scrubbing is a safety net only.
* Key-based redaction also redacts count-valued extras whose key is a content word (e.g. A2's
  `extra={"segments": 12}` logs as `[REDACTED]`) — rename such keys to `segment_count`.
* OpenAI/Anthropic BAA status not verified (vendor pages not fetched); marked Unverified.

## 4. Outstanding dependencies

* A1: call `enforce_runtime_security(settings)` in `create_app` (not wired — finding F2);
  wire `policy.attach_space_member_resolver(chat.list_member_emails)` (A5's factory already
  does this via `getattr` — confirmed).
* A2: call `check_event_freshness(event.time, clock.now())` in the workspace-events webhook.
* Real Directory adapter (Employee Portal / Admin SDK) — future.

## 5. Contract change requests (lead)

1. `Settings.iap_audience: str = ""` and `Settings.principal_audience: str = ""` — explicit
   audiences for human tokens (today default = `public_base_url`). Rationale: audience binding
   must be explicit per deployment.
2. `Settings.transcript_persistence_approved: bool = False` — required by the config guard
   for `PERSISTENT` (HIPAA minimum-necessary approval evidence).
3. `Settings.chat_app_audience: str = ""` (optional) — override endpoint-URL Chat audience
   when the Chat app URL differs from `{public_base_url}/chat/events`.
4. `pyproject.toml`: `[tool.pytest.ini_options] pythonpath = ["."]` so `.venv/bin/pytest` works.
5. Consider a `Directory` port note: lookup failure must raise, not return `None`.

## 6. Integration instructions

* Container: `bundle = build_security(settings, uow_factory=uow_factory, clock=clock, http=http)`
  (already done in `app/container.py`).
* Startup: `from app.security.config_guard import enforce_runtime_security;
  enforce_runtime_security(settings)` at the top of `create_app` (fatal in staging/prod).
* Logging: `app.security.redaction.redact` (already used by `app/core/logging.py`);
  optional `RedactingFilter` on handlers.
* Local/test webhooks: `Authorization: Bearer orca-test-oidc-token` (or
  `orca-test-oidc-token:<sa-email>`), Chat `Bearer orca-test-chat-token`, calendar
  `X-Goog-Channel-Token: local-test-channel-token` (or set
  `ORCA_LOCAL_SECRET__ORCA_AI_CALENDAR_CHANNEL_TOKEN`).
* API tests: `X-Orca-Debug-User: alex.rivera@orcarehab.com;ADMIN` (local/test only).

## 7. Early review findings (Phase D preview; other agents' files not edited)

| ID | Sev | Owner | Finding | Recommendation |
|---|---|---|---|---|
| F1 | High (functional) | A2 | `app/webhooks/routes.py` logs `extra={"created": created}` — `created` is a reserved `LogRecord` attribute → `KeyError` → 500 **after** the job was enqueued/committed on both calendar and workspace-events webhooks. Breaks 13 tests (4 webhook unit, 9 acceptance). Google will retry → noisy but idempotent. | Rename to `job_created`. |
| F2 | High | A1 | `create_app` never calls `enforce_runtime_security`; staging/prod can start with empty OIDC allowlists, delivery outside PILOT, PERSISTENT transcripts, etc. (verifier still fails closed on empty allowlists). | Call it in `create_app` before building the container. |
| F3 | Medium | A2 | Workspace-events webhook does not bound `ce-time`/`publishTime` (replay window). Idempotency keys mitigate duplicates. | `check_event_freshness(event.time, c.clock.now())` → 204+audit if stale. |
| F4 | Medium (functional) | A1 | `meetings.service.authorize` requires VIEW_SUMMARY before any other permission, so ADMIN/IT get 404 on retry/status of HR/CLINICAL/CONFIDENTIAL meetings (policy grants MANAGE without content); `list_meetings` likewise hides them from IT. | Gate on "VIEW_SUMMARY OR requested permission"; return a content-free view for MANAGE-only principals. |
| F5 | Low | A5 | `RecipientPlanner` PILOT check uses only `pilot_recipient_allowlist` (empty ⇒ all denied) whereas the policy falls back to the organizer allowlist. Fail-closed, but inconsistent. | Align (or document). |
| F6 | Info | A5 | Rendering uses Jinja2 autoescape + `html.escape` for Chat, AI links defanged — good. | — |
| F7 | Info | A2 | Calendar webhook verifies the channel token before channel lookup and enforces resource-id match + monotonic message number — good. | Rate-limit `WEBHOOK_REJECTED` audits per channel to avoid audit flooding. |

Full Phase D review of A1–A5/A7 remains to be done when requested.

---

# Phase D review (integrated application, 2026-12-16)

## A. Changes made in A6 paths during Phase D

| Change | Files |
|---|---|
| **F6 fix:** `build_security(..., directory: Directory | None = None)` — the given directory is used for BOTH the policy and the bundle (→ `get_principal`). A1 now passes the container override (`app/container.py:190-197`). Repro `tests/acceptance/test_25_participant_loses_access.py` → 2 passed. | `app/security/factory.py` |
| **F10 (lead decision) implemented — fail closed for unknown principals outside local/test:** `DefaultMeetingPolicy(strict_unknown_principals=None)` defaults to strict when `environment ∉ {local,test}`. A principal not present in the Directory gets **no role-based access (ADMIN/IT/HR) and no explicit-grant access**; only the organizer and calendar-participant paths remain (backed by Google Calendar data + Google SSO, which refuses suspended accounts). Organizer-only email delivery and organizer approval keep working with the empty deployed directory. Recipients/invitations are unchanged (unknown ⇒ allowed, inactive ⇒ denied). | `app/permissions/policy.py`, tests in `tests/security/test_sec_authz_matrix.py` |
| **Traceback data scrubbing:** redaction now removes pydantic `input_value=…` and SQLAlchemy `[parameters: …]` from any string (covers `logger.exception` / `exc_info` paths, e.g. `app/workers/dispatchers.py:75`, `app/notifications/distribution.py:229`). | `app/security/redaction.py`, `tests/unit/security/test_sec_redaction.py` |

Verified fixed by owners since my early review: F1 (A2 `created` log key), F2 (A1 now calls
`enforce_runtime_security` in `create_app`, `app/main.py:69-71`), F3 (A2 freshness check,
`app/webhooks/routes.py:222-226`), F4 (A1 `authorize` accepts ANY of the requested
permissions, `app/meetings/service.py:224-250`).

## B. Route-by-route authn/authz

| Route | Authn | Authz | Verdict |
|---|---|---|---|
| `GET /healthz`, `/readyz` | none | details only in local/test (`health.py:32`) | OK |
| `/api/v1/meetings*` | `get_principal` (`routes/meetings.py:26`) | `service.authorize` → `check_meeting_access`; 404 on no relationship; drafts need APPROVE_SUMMARY; retry needs ADMIN/IT + MANAGE | OK (see M2, L1) |
| `/internal/tasks/run-job` | OIDC, tasks SA allowlist (`deps.py`) | job id only | OK |
| `/internal/scheduler/*` | OIDC, scheduler SA allowlist | — | OK |
| `/webhooks/calendar` | channel token before lookup; channel id + resource id + monotonic message number | — | OK |
| `/webhooks/workspace-events` | OIDC push SA; ce-time + publishTime freshness; idempotent job key | — | OK |
| `/chat/events` | `verify_chat_request` before body parse; 256 KiB cap | Phase 1 returns no org data | OK (see M3) |

Debug auth exists only in `app/security/auth.py` (refused outside local/test); no other
environment-gated bypass found (`grep` over `app/`). OpenAPI/docs disabled in staging/prod.

## C. Findings

| ID | Sev | File:line | Finding | Concrete fix |
|---|---|---|---|---|
| M1 | Medium | `app/meetings/calendar_handlers.py:121-126` | Policy-**denied** invitations (EXTERNAL_ORGANIZER, REAL_DATA_BLOCKED, NOT_IN_PILOT_ALLOWLIST) are still upserted with title + full attendee list before being SKIPPED. Outside PRODUCTION this persists real meeting metadata (titles can contain PHI, e.g. "Patient X follow-up") that the real-data guard is meant to keep out. | When `decision.allowed` is False and no instance exists, store a minimal row (event id, organizer domain only, skip_reason; `title=None`, no participants) or do not persist at all; for existing rows, null the title and delete participants on SKIPPED-by-policy. |
| M2 | Medium | `app/database/retention.py:100-175` | Retention deletes transcripts, summaries, deliveries, jobs and audit, but **meeting/meeting_instance titles and `meeting_participants` are kept forever**. Titles/attendee lists of HR/CLINICAL meetings are PHI/HR data. | Add a step: instances whose summaries were deleted (or SKIPPED/CANCELLED older than `summary_retention_days`) → delete participants and null `title`/`meet_uri`, or delete the instance (audit has no FK). Document in DATABASE.md. |
| M3 | Medium (availability) | `app/security/verification.py` (`verify_chat_request`) vs `app/api/routes/chat_app.py:13-15` | The Chat route accepts **Workspace add-on** Chat events, but add-on requests are signed with an ID token whose `email` is the add-on service agent (`service-{PROJECT_NUMBER}@gcp-sa-gsuiteaddons.iam.gserviceaccount.com`), not `chat@system.gserviceaccount.com`. My verifier rejects them (fails closed ⇒ app unusable, not insecure). Unverified against live tenant. | Contract request: `Settings.chat_app_auth_mode` ∈ {`project_number`,`endpoint_url`,`addon`} + `chat_addon_service_account`; A6 will accept exactly that email in `addon` mode. |
| M4 | Medium | `app/integrations/google_chat/sender.py:244-245` | Memberships not in state JOINED (e.g. INVITED) are skipped, so an invited-but-not-joined user is not checked; if space history is on they can read the recap after joining. Members joining later are a residual risk of any space. | Treat any non-JOINED human membership as requiring authorization (include INVITED in the check); document that allowlisted spaces must be closed, admin-managed, history-off. |
| L1 | Low | `app/meetings/service.py:280-283` | `GET /api/v1/meetings/{id}` returns the **title** to MANAGE-only principals (ADMIN/IT) of HR/CLINICAL meetings; titles may reveal the subject ("Termination – J. Doe"). Same in list view. | For principals lacking VIEW_SUMMARY, return `title=None` (or "[restricted]"). |
| L2 | Low | `app/database/repositories/meetings.py:58,128` | Sensitivity is recomputed on every calendar update; an organizer renaming "HR review" → "Sync" after the meeting downgrades an HR meeting to STANDARD (widening attendee access to an existing HR summary). | Make sensitivity monotonic once the instance has left PRE_MEETING_STATES (never downgrade automatically). |
| L3 | Low | `app/meetings/service.py:261-275` | `list_meetings` scans up to 1000 rows and runs policy checks per row (N+1 queries) for any authenticated employee — DoS amplification and incomplete results. | Pre-filter in SQL by organizer/participant/grant for the principal; operators paginate. |
| L4 | Low | `infrastructure/terraform/modules/iam/main.tf:40-42, 85-92` | Deployer has project-wide `roles/run.developer` + actAs the runtime SA ⇒ CI can run arbitrary code with PHI/secrets access. Mitigated by WIF condition (repo + GitHub Environment) and required reviewers. | Keep GitHub Environment protection mandatory (required reviewers, no self-approval, protected branches); consider resource-level `run.developer` on the service + migration job only. |
| L5 | Low | `infrastructure/terraform/modules/iam/main.tf:26` | `cloudsql.client` granted project-wide (shared instance project too, `stack/main.tf:142`). | Add an IAM condition restricting to the ORCA instance (`resource.name`), and rely on per-DB IAM user grants. |
| I1 | Info | `infrastructure/terraform/modules/service/main.tf:22,140-148` | `INGRESS_TRAFFIC_ALL` + `allUsers` invoker is required for Calendar push / Chat; every route has app-level auth (verified above). | Optionally front with Cloud Armor rate limits on `/webhooks/*` and `/chat/events`. |
| I2 | Info | `app/core/logging.py:199-201` | httpx/httpcore/google.auth/sqlalchemy loggers set to WARNING ⇒ request URLs and SQL parameters are not logged; all records pass through `redact` incl. `exception` text. | — |
| I3 | Info | `.github/workflows/*.yml` | Actions pinned by SHA, WIF (no keys), `workflow_dispatch` inputs passed via `env` (no script injection), environments gate deploys, `.dockerignore` allowlist excludes `.env*`/tests/state, container runs as UID 10001. | — |
| I4 | Info | prompt-injection path | Recipients built from DB participants (`notifications/recipients.py`), `assignee_email` computed by the app (`intelligence/action_items.py:303-370`), subject built from the trusted calendar title with `header_safe` (`rendering.py:130`), MIME SMTP policy blocks CR/LF, Jinja autoescape + link defanging; provider has no tools. | — |
| I5 | Info | mode gates | Calendar respond/watch (`google_calendar/client.py:139,182`), subscriptions (`workspace_events.py:75,122`), AI (`providers/registry.py:56,137`), Gmail/Chat (`sender.py` `_may_send = external_delivery and delivery_enabled`, plus `notifications/common.py:32-36` dry-run) — all gated. Real-data guard enforced at `calendar_handlers.py:121`. | — |

No Critical or High findings remain open.

## D. F10 decision record (lead)

Safest Phase-1 default implemented: **outside local/test, the empty MockDirectory confers no
roles and no grants**; human access is limited to organizers and calendar participants of the
specific meeting (Google SSO enforces account liveness at token issuance, ≤ 1 h). Consequences:
no ADMIN/IT operator access (retry, status of others' meetings) in staging/production until a
real Directory adapter exists; operator actions must be done by the organizer or via DB/ops
runbook. `active=False` revocation within the 1 h token lifetime also requires the real
adapter. This keeps organizer-only delivery, organizer approval and attendee viewing working.

## E. Verification

* `.venv/bin/python -m pytest tests/unit/security tests/security -q -p no:cacheprovider` → **388 passed**.
* Full suite `.venv/bin/pytest -q -p no:cacheprovider` → **1026 passed, 1 xfailed, 0 failed** (72.7 s). The xfail is
  `tests/acceptance/test_24_restart_during_processing.py::test_crash_after_email_accepted_exactly_once_recorded_sent`
  (documented Gmail at-most-once limitation).
* `ruff check` (A6 paths + tests) clean; `mypy --strict app/security app/permissions app/audit` clean.

## Phase D addendum — Chat authentication modes (M3 resolved)

* `GoogleRequestVerifier.verify_chat_request` now follows `settings.chat_app_auth_mode`:
  `project_number` (iss `chat@system.gserviceaccount.com`, aud = project number, Chat x509 certs),
  `endpoint_url` (Google OIDC, aud = `chat_app_audience` or `{public_base_url}/chat/events`,
  email `chat@system.gserviceaccount.com`), `addon` (Google OIDC, aud = `chat_app_audience`,
  email = `chat_addon_service_account`, case-insensitive). Unknown mode / missing project
  number / missing add-on SA ⇒ `WebhookVerificationError` (fail closed).
* Docs checked 2026-12-16: Chat "Verify requests from Google Chat" (both classic modes) and
  Workspace add-ons "alternate runtimes" (ID token for the add-on's service account; `email`
  must equal the Service Account Email shown in the HTTP deployment; audience = endpoint URL).
  Limitation: add-ons may instead put the token in the body
  (`authorizationEventObject.systemIdToken`); only the `Authorization` header is verified —
  if the live tenant sends only the body token, A5 must pass it as the bearer value.
* Config guard: unknown mode is a finding everywhere; in staging/prod `project_number` needs a
  numeric project number, `addon` needs the add-on SA email and an https `chat_app_audience`,
  and any configured `chat_app_audience` must be https.
* Tests: `test_chat_addon_mode`, `test_chat_misconfiguration_fails_closed` (3 cases),
  `test_guard_chat_auth_mode` (5 cases), `test_guard_chat_addon_complete_is_clean`.
  `tests/unit/security tests/security` → 398 passed.
