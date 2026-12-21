# ORCA AI — Security Design & Threat Model

> Owner: Agent 6 (Security). Scope: Phase 1 (meeting intelligence). ORCA Rehab handles PHI,
> PII, HR and confidential business data; every control below assumes meeting content may
> contain any of them. This document describes controls **implemented in code** (with file
> references) and controls that are **operational** (deployment / process).

## 1. Assets

| Asset | Where | Sensitivity |
|---|---|---|
| Meeting transcripts | Google Meet / Docs (authoritative); app memory during analysis; DB only if `TRANSCRIPT_PERSISTENCE != REFERENCE_ONLY` | PHI / HR / confidential |
| Summaries, decisions, action items | `meeting_summaries`, `meeting_decisions`, `action_items` | Derived PHI / HR |
| Bot OAuth refresh token | Secret Manager (`google_oauth_secret_name`) | Credential — full access to the bot's Calendar/Meet/Docs/Gmail scopes |
| AI provider API keys | Secret Manager | Credential |
| Calendar channel token | Secret Manager | Webhook authenticator |
| Audit trail | `audit_events` (no content) | Accountability record (6 y) |
| Directory data (roles, active) | Directory adapter (Mock now; Employee Portal later) | PII |

## 2. Data flow and trust boundaries

```mermaid
flowchart LR
  subgraph TB1[Trust boundary: Google Workspace tenant]
    CAL[Calendar] ; MEET[Meet REST / Docs] ; GM[Gmail] ; CH[Chat]
    WEV[Workspace Events]
  end
  subgraph TB2[Trust boundary: GCP project]
    PS[(Pub/Sub)] ; CT[Cloud Tasks] ; SCH[Scheduler] ; SM[Secret Manager]
    subgraph TB3[Trust boundary: Cloud Run service orca-ai]
      WH[/webhooks/*/] ; INT[/internal/*/] ; API[/api/v1/*/] ; CHATEP[/chat/events/]
      CORE[meetings + workers]
      SEC[security / permissions / audit]
    end
    SQL[(Cloud SQL orca_ai schema)]
  end
  subgraph TB4[Trust boundary: AI provider - BAA required]
    LLM[(LLM endpoint)]
  end
  USER((Employee browser / portal))
  CAL -- "push + X-Goog-Channel-Token" --> WH
  WEV --> PS -- "OIDC bearer (push SA)" --> WH
  CT -- "OIDC bearer (tasks SA)" --> INT
  SCH -- "OIDC bearer (scheduler SA)" --> INT
  CH -- "Chat-signed bearer" --> CHATEP
  USER -- "Google ID token / IAP JWT (hd=org)" --> API
  CORE -- "bot OAuth (refresh token from SM)" --> CAL & MEET & GM & CH
  CORE -- "delimited untrusted transcript, no tools" --> LLM
  CORE --> SQL
  SEC --> SM
```

Every arrow crossing into TB3 is authenticated by `app/security/verification.py` or
`app/security/auth.py`. Data leaving TB3 to TB4 is the only place transcript text leaves
Google; it requires an allowlisted provider (Settings + config guard) and a signed BAA.

## 3. Threats and controls

| # | Threat (STRIDE) | Control | Where |
|---|---|---|---|
| T1 | Spoofed Pub/Sub / Cloud Tasks / Scheduler call (S) | RS256 signature vs Google certs (cached, rotation-aware), `iss`, `aud == push_auth_audience`, `exp/iat` ±30 s, lifetime ≤ 1 h, `email_verified`, SA allowlist; **empty allowlist rejected outside local/test**; `alg` allowlist blocks `none`/HS256 confusion | `verification.GoogleRequestVerifier.verify_google_oidc`, `verify_jwt` |
| T2 | Forged Calendar push (S) | Channel token constant-time compare (supports current+previous token for rotation); channel id lookup + monotonic `X-Goog-Message-Number` (A2) | `verify_calendar_channel_token`; `SubscriptionRepository.record_message_number` |
| T3 | Forged Chat interaction (S) | `settings.chat_app_auth_mode` (config-guard validated; unknown/missing values fail closed): **project_number** — JWT self-signed by `chat@system.gserviceaccount.com` (`iss`), `aud` = project number, certs from the Chat x509 endpoint; **endpoint_url** — Google OIDC ID token, `email == chat@system.gserviceaccount.com` (verified), `aud` = `chat_app_audience` (default `{public_base_url}/chat/events`); **addon** — Google OIDC ID token for the Workspace add-on service account, `email == chat_addon_service_account` (verified), `aud` = `chat_app_audience`. Verified against Google Chat "Verify requests" and Workspace add-on HTTP runtime docs (2026-12-16) | `verify_chat_request` |
| T4 | Replay of captured pushes (S/T) | Short-lived audience-bound tokens; `check_event_freshness` (publishTime/ce-time window, default 7 d back / 5 min ahead); job idempotency keys (`meet-event:{ce_id}`, `calendar-sync:push:{channel}:{n}`) make duplicates no-ops | `verification.check_event_freshness`; ARCHITECTURE §6 |
| T5 | Debug/test auth reachable in prod (E) | `X-Orca-Debug-User` honoured only in `local`/`test`, **refused with 401** elsewhere; `StaticTestVerifier` and `LocalSecretProvider` raise `ConfigurationError` if constructed outside local/test; factory never selects them there; config guard fails startup | `auth.py`, `verification.StaticTestVerifier`, `secrets.LocalSecretProvider`, `config_guard.py` |
| T6 | Non-org user calls API (S) | ID token/IAP JWT verified; `hd` must equal `org_domain` (personal accounts and service-account tokens have no `hd`); inactive directory users rejected | `auth.get_principal` |
| T7 | Cross-meeting disclosure (I) | Per-meeting authorization (`check_meeting_access`) for every read; transcript ↔ instance binding via conference-record time window and UNIQUE `conference_record_name` (A2/A3) | `permissions/policy.py` |
| T8 | Over-broad distribution (I) | Organizer-only by default; never external; candidates must be organizer/participants from trusted calendar data; HR/CLINICAL → organizer only (no Chat spaces); PILOT recipient allowlist; Chat spaces allowlisted **and** every member individually authorized; resolver failure ⇒ deny | `DefaultMeetingPolicy.authorize_recipients` |
| T9 | Prompt injection in transcript (T/E) | AI provider has **no tools and no side effects** (port contract); transcript delimited as untrusted data; output schema-validated; recipients, assignee emails and permissions are **never** taken from AI output (policy only receives app-built candidates); human approval in PREVIEW/PILOT | `ports.AIProvider`, A4 analyzer, policy tests `test_ai_provided_recipients_ignored` |
| T10 | Lookalike / subdomain domains (S) | Exact, case-insensitive domain match; ASCII-only (blocks IDN homographs); subdomains external unless listed | `DefaultMeetingPolicy.is_internal` |
| T11 | Secrets in logs / errors (I) | Recursive key + pattern redaction on every log record (A1 formatter) and audit detail; exception messages never contain values; Secret Manager provider never logs payloads | `redaction.py`, `secrets.py` |
| T12 | PHI in logs (I) | Content keys (`transcript`, `text`, `body`, `prompt`, `summary`, …) dropped; SSN/phone/labelled DOB/MRN scrubbed; emails partially masked in logs | `redaction.py` |
| T13 | Audit tampering / loss (R) | Append-only table, own transaction, mirrored to Cloud Logging (`orca.audit`); failures logged at ERROR; no content in audit | `audit/service.py` |
| T14 | Accidental real-data processing in dev (I) | Real-data guard: outside PRODUCTION only `orca_synthetic=true` (shared or private extended property) events, unless `allow_real_meeting_data` AND PILOT | `evaluate_invitation` |
| T15 | Accidental external sends (I) | Mode matrix (regression-tested) + `delivery_enabled` kill switch + config guard (delivery outside PILOT/PRODUCTION is a fatal finding) | `domain/modes.py`, `config_guard.py` |
| T16 | Terminated employee retains access (E) | Directory `active=False` denies API auth, meeting access (even organizer), recipients, invitations | policy + auth |
| T17 | Privileged role overreach (E) | ADMIN/IT get MANAGE (status/retry) only; ADMIN may view/approve STANDARD summaries only; HR role grants nothing automatically | `check_meeting_access`, `rbac.py` |
| T18 | Signing-key fetch DoS / amplification (D) | Cert cache honours `max-age` (≤ 24 h); unknown-kid refresh at most every 30 s; stale keys kept on fetch failure; token length cap 8 KiB | `CertificateCache` |

## 4. Authorization model

### 4.1 Per-meeting access (`check_meeting_access`)

| Principal | STANDARD | CONFIDENTIAL | HR / CLINICAL |
|---|---|---|---|
| Organizer (active, internal) | all | all | all |
| Explicit grant (`meeting_permissions`) | granted permission | granted permission | granted permission |
| Internal attendee | VIEW_SUMMARY | VIEW_SUMMARY | — |
| ADMIN | MANAGE, VIEW_SUMMARY, APPROVE_SUMMARY | MANAGE | MANAGE |
| IT | MANAGE | MANAGE | MANAGE |
| HR role (not organizer/grantee) | as employee | as employee | — |
| Other employee | — | — | — |
| Inactive / external / bot account | — | — | — |

`VIEW_TRANSCRIPT` is organizer / explicit grant only. Resources (rooms) are never principals.
Grants are permission-specific (a VIEW_SUMMARY grant does not imply VIEW_TRANSCRIPT).

### 4.2 Recipients (`authorize_recipients`)

1. EMAIL: internal, not the bot, active, organizer **or** (policy
   `ORGANIZER_AND_INTERNAL_ATTENDEES` **and** sensitivity ∈ {STANDARD, CONFIDENTIAL} **and**
   listed participant); PILOT ⇒ in `pilot_recipient_allowlist` (falls back to the organizer
   allowlist when empty).
2. CHAT: `spaces/{id}` format; never for HR/CLINICAL; in `chat_space_allowlist`; membership
   resolved via `ChatSender.list_member_emails` (wired with
   `policy.attach_space_member_resolver`) and **every** member must pass rule 1.
3. Unknown `recipient_policy` values fall back to ORGANIZER_ONLY (and are a config-guard
   finding). Duplicates are denied. Any exception ⇒ deny with reason.

### 4.3 Invitations (`evaluate_invitation`)

Bot must be an attendee → organizer internal (else `EXTERNAL_ORGANIZER`) and not the bot →
organizer not inactive → real-data guard (`REAL_DATA_BLOCKED`) → PILOT organizer allowlist
(`NOT_IN_PILOT_ALLOWLIST`) → Meet conference present (`NO_CONFERENCE`).

## 5. Identities and least privilege

| Identity | Purpose | Minimum permissions |
|---|---|---|
| `orca-ai-run` (Cloud Run runtime SA) | App runtime | `secretmanager.secretAccessor` on the specific secrets; `secretmanager.secretVersionAdder` **only** on the bot OAuth secret; `cloudsql.client` + IAM DB user; `cloudtasks.enqueuer` on the queue; `iam.serviceAccountUser` on the tasks-invoker SA (to mint OIDC for tasks); logging writer. No project-level Editor. |
| Pub/Sub push SA | Push to `/webhooks/workspace-events` | `run.invoker` on the service; listed in `ORCA_PUBSUB_PUSH_SERVICE_ACCOUNT` |
| Cloud Tasks invoker SA | Call `/internal/tasks/run-job` | `run.invoker`; listed in `ORCA_TASKS_INVOKER_SERVICE_ACCOUNT` |
| Scheduler SA | Call `/internal/scheduler/*` | `run.invoker`; listed in `ORCA_SCHEDULER_SERVICE_ACCOUNT` |
| `meet-api-event-push@system.gserviceaccount.com` | Publish Meet events | `pubsub.publisher` on the topic only |
| `orcabot@orcarehab.com` (Workspace user) | Calendar/Meet/Docs/Gmail | Only the scopes in `docs/OAUTH_SCOPES.md` (A2); no admin roles; MFA-protected account; refresh token only in Secret Manager |
| Chat app (GCP project identity) | Post cards | Chat API app auth, no user data scopes |

Webhook routes should still be `--no-allow-unauthenticated` where Google supports it
(Pub/Sub, Tasks, Scheduler mint OIDC); Calendar push and Chat cannot present Cloud Run IAM
tokens, so the app-level verification above is mandatory for them.

## 6. OAuth token handling

* The bot's refresh token lives only in Secret Manager; it is read via
  `SecretManagerProvider` (60 s cache, memory only) and rotated by adding a new version
  (`set_secret`). Access tokens are kept in memory only (A2).
* Never logged: key-based redaction (`refresh_token`, `access_token`, `authorization`, …) and
  pattern scrubbing (`ya29.`, `1//`, JWTs, `Bearer`) apply to every log record.
* Revocation (`CredentialsExpired`) is non-retryable and requires operator re-authorization
  (`scripts/authorize_bot.py`, A2).
* Recommended: disable old secret versions after rotation; alert on
  `secretmanager.versions.access` by unexpected principals.

## 7. Webhook verification summary

| Route | Verification |
|---|---|
| `POST /webhooks/calendar` | `verify_calendar_channel_token(X-Goog-Channel-Token)` + known channel id + message-number replay guard |
| `POST /webhooks/workspace-events` | `verify_google_oidc(Authorization, allowed=[pubsub_push_service_account])` + `check_event_freshness(publishTime)` |
| `POST /internal/tasks/run-job` | `verify_google_oidc(..., allowed=[tasks_invoker_service_account])` |
| `POST /internal/scheduler/*` | `verify_google_oidc(..., allowed=[scheduler_service_account])` |
| `POST /chat/events` | `verify_chat_request(Authorization)` per `chat_app_auth_mode` (add-on mode: the token is read from the `Authorization` header; add-ons may alternatively carry it in `authorizationEventObject.systemIdToken` — not accepted) |
| `/api/v1/*` | `get_principal` + `check_meeting_access` per meeting |

Failures raise `WebhookVerificationError` (HTTP 401) and should be audited as
`WEBHOOK_REJECTED` with **no** token material (rate-limit audit writes per source to avoid
audit-table flooding).

## 8. Prompt-injection defences

Transcripts are attacker-controllable (any participant can speak text). Defences:
1. The AI provider port has no tools, no network, no side effects; output is data only.
2. Transcript is delimited as untrusted content; system prompt states instructions inside it
   must be ignored (A4).
3. Output is schema-validated (`MeetingAnalysis`), length-capped, and citations are checked.
4. Everything security-relevant — recipients, assignee emails, permissions, sensitivity —
   is computed by the application from trusted calendar/directory data, never from model
   output (`ActionItem.assignee_email` is resolved by the app).
5. Human approval before any distribution in PREVIEW/PILOT.
6. Rendered summaries must be HTML-escaped in email/Chat (A5) — model text may contain
   markup or links.

## 9. Logging and redaction

`app.security.redaction.redact` is applied by A1's JSON/text formatter to every record;
`RedactingFilter` is available as a handler filter. Rules: credential & content keys →
`[REDACTED]`; strings scrubbed for bearer/JWT/Google tokens/API keys/PEM keys/credential
query params/SSN/phone/labelled DOB & MRN; e-mails masked to `a***@domain` in logs (kept in
audit details for accountability). Pattern scrubbing is a safety net only — free-text PHI
(names, diagnoses) cannot be reliably detected, so **never log content**.

## 10. Retention and deletion

Defaults (ARCHITECTURE §11): transcripts not stored (`REFERENCE_ONLY`); `TEMPORARY` purged
after 7 days (config guard caps at 30 in deployed envs); `PERSISTENT` requires an explicit
approval flag (contract change request); summaries 365 days; audit 6 years without content.
Google deletes Meet transcript entries 30 days after the conference; transcript Docs in the
organizer's Drive follow Workspace retention (Vault) — outside this service's control.
Deletion of a meeting sets `deleted_at`; access checks deny deleted meetings.

## 11. Incident notes

* **Suspected token leak (bot refresh token):** revoke at Google Account → Security, add new
  secret version via re-authorization, disable old versions, review Calendar/Gmail activity
  of the bot in Workspace audit logs, review `audit_events` for the window.
* **Mis-delivery of a summary:** set `ORCA_DELIVERY_ENABLED=false` (kill switch), identify
  rows in `notification_deliveries`, request recall/deletion, follow the breach procedure
  (COMPLIANCE_CHECKLIST §7) — a mis-delivered PHI summary is a potential HIPAA breach.
* **Webhook abuse:** `WEBHOOK_REJECTED` audit spikes; Cloud Armor / ingress restrictions.
* **AI provider incident:** switch `ORCA_AI_PROVIDER` to another allowlisted provider or
  set mode READ_ONLY (no AI processing).

## 12. Residual risks

| Risk | Status |
|---|---|
| Directory is a mock: in staging/production it is **empty**, so all users are EMPLOYEE (no ADMIN/IT) and `active` cannot be enforced until the Employee Portal / Admin SDK adapter exists | Open — blocks PILOT role-based operations |
| Regex PHI scrubbing misses free-text PHI | Accepted (content is never logged by design) |
| Invitee-as-participant transcript access unverified (ARCHITECTURE §2) | Open — Docs fallback path |
| Gmail has no idempotency: at-most-once window may drop a recap | Accepted (ARCHITECTURE §6) |
| Transcript Docs remain in organizer Drive outside our retention | Accepted — Workspace retention policy |
| Calendar title keyword classification can miss sensitive meetings | Partially mitigated: default organizer-only distribution; explicit sensitivity override recommended (future) |
| Chat space membership may change between authorization and send | Low — check performed right before send by A5 |
| State recording-consent obligations | Process control (COMPLIANCE_CHECKLIST §6) |
