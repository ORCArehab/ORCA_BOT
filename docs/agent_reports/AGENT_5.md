# Agent 5 — Gmail, Google Chat and Notifications — Report

## Implementation summary

* **GmailSender** (`app/integrations/gmail/`). Sends as `ORCA AI <orcabot@orcarehab.com>` using
  the bot-user token provider (scope `gmail.send` only). It calls `users.messages.send` with
  base64url `raw`. The message is `multipart/alternative` (text then HTML, UTF-8), with an
  RFC 2047 subject via the `email` SMTP policy, `X-ORCA-Idempotency-Key`,
  `Auto-Submitted: auto-generated` and a Message-ID. Right before the HTTP call it does an
  exact-match internal-domain check on To/Reply-To (no request is made otherwise). Error
  mapping:
  * 429 is retried in-process, then `RateLimited`.
  * 5xx and timeouts are **not** resent in-process (Gmail has no idempotency) and raise a
    retryable `DeliveryError`.
  * 401 raises a retryable error and calls `invalidate()` on the credentials.
  * Other 4xx raise `PermanentDeliveryError`.
  * Error text never includes response bodies.
* **GoogleChatSender** (`app/integrations/google_chat/`). Uses the Chat **app** identity
  (`AdcChatAppCredentials`: ADC, scope `chat.bot`, refreshed off the event loop, Clock
  injected).
  * Posting: `spaces.messages.create` with a deterministic UUIDv5 `requestId`,
    `thread.threadKey` in the body plus `REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD` (the deprecated
    query param is not used), `cardsV2`, a 32 KB guard and space-name validation. 5xx is
    retried safely because of `requestId`.
  * `list_member_emails`: `spaces.members.list`, paginated, `member.type = "HUMAN"`,
    `showGroups=true`, JOINED and INVITED members (only NOT_A_MEMBER skipped). It takes `member.email` when present, otherwise asks a
    pluggable resolver (Phase 1 default: `NullMemberEmailResolver`; opt-in
    `DirectoryMemberEmailResolver` via Admin SDK `users.get` `viewType=domain_public`).
    It **fails closed** (`MembershipUnverifiable`) on group
    members, unresolvable users or more than 5,000 members.
* **Mocks**: `MockEmailSender` and `MockChatSender` record messages. They support scriptable
  `fail_next` / `fail_always`, per-space members, unverifiable spaces and Chat requestId dedupe.
* **Templates**: Jinja2 with autoescape on, plus a text variant. Subject is exact. Sections
  1–10 are in order. Section 10 (transcript) appears only per authorized recipient. Footer has
  the AI disclaimer and the confidentiality notice. Branding is neutral **placeholder**
  (`BRAND` in `rendering.py`). Organizer-notice templates explain how to enable
  transcription. Chat output is a short card/text (exec summary, decisions, action-item count,
  recap link placeholder).
* **Untrusted AI output** (`sanitize.py`): NFKC, control/format characters stripped (bidi,
  zero-width), length caps, URL/`www.` defanging, Chat `<…>` neutralized. AI emails are never
  recipients.
* **SummaryDistributionService** and **OrganizerNoticeService**: summary status gate,
  trusted-only candidates, and `authorize_recipients`, which is the single authority for the
  pilot allowlist (lead decision F5; not re-implemented locally). Defence-in-depth checks:
  internal domain, space allowlist, sensitivity, and every space member must be a
  policy-approved recipient. Every denial is audited. Per-recipient delivery rows follow
  get_or_create → claim_for_send → send → mark_*. Retries use backoff (honouring
  Retry-After). Rows end ABANDONED with a `DELIVERY_FAILED` audit. Mode, dry-run, delivery and
  channel gates produce SUPPRESSED rows. Revoked recipients' open rows get suppressed.
  Transient membership errors are deferred.
* **Preview** (`preview.py`): renders email and Chat, and plans recipients without auditing
  or sending.
* **Factory** (`factory.py`): MOCK mode (or `use_real_google` False) uses mocks; other modes
  use the real adapters. It also late-binds `chat.list_member_emails` into A6's
  `attach_space_member_resolver` (duck-typed).
* **Chat commands + `/chat/events`**: intent registry and parsing. Phase 1 replies "not yet
  available". The endpoint verifies the bearer via
  `container.request_verifier.verify_chat_request` (401 on failure), accepts both classic and
  Workspace add-on event envelopes, has a 256 KiB body limit, and never touches org data.

## Files

`app/integrations/gmail/{__init__,mime,sender}.py` ·
`app/integrations/google_chat/{__init__,auth,sender}.py` ·
`app/notifications/{__init__,_http,common,sanitize,rendering,recipients,distribution,organizer,preview,mock,factory,chat_commands}.py` ·
`app/notifications/templates/{recap_email.html.j2,recap_email.txt.j2,organizer_notice.html.j2,organizer_notice.txt.j2}` ·
`app/api/routes/chat_app.py` ·
`tests/unit/notifications/{conftest,notif_fakes,test_notif_rendering,test_notif_gmail,test_notif_google_chat,test_notif_distribution,test_notif_organizer_preview_factory,test_notif_chat_app,test_notif_with_real_policy}.py` ·
`docs/NOTIFICATIONS.md` · `docs/_sections/chat_gmail_setup.md` · this report.

## Tests

* `.venv/bin/python -m pytest tests/unit/notifications -q` → **120 passed, 0 failed, 0 skipped** (Phase D; with tests/acceptance: 209 passed, 1 xfailed)
  (also passes with `.venv/bin/pytest`).
* `.venv/bin/ruff check app/notifications app/integrations/gmail app/integrations/google_chat app/api/routes/chat_app.py tests/unit/notifications` → clean.
* `.venv/bin/mypy --strict app/notifications app/integrations/gmail app/integrations/google_chat app/api/routes/chat_app.py` → no issues (19 files).
* Full suite at time of writing: 684 passed, 14 failed. None of the failures are in
  notifications. The cause is A2's webhook logging (see review).

Coverage includes:
* MIME structure and headers, RFC 2047 subject, external/look-alike domains blocked with no
  HTTP call, retry and error mapping (respx).
* Chat requestId/thread/cards, 5xx retry with the same requestId, members pagination and
  filter, group and unresolvable members failing closed, the directory resolver.
* Subject and timezone, section order, XSS/link/bidi escaping, length limits, transcript-link
  gating.
* Organizer-only default, AI emails ignored, external never, pilot decided by policy, space not
  allowlisted, space with an unauthorized member, department space, sensitive meeting.
* Dedupe, stuck SENDING not resent, partial failure retrying only chat, ABANDONED,
  Retry-After, revoked recipient.
* All mode gates and channel switches, preview, factory.
* `/chat/events` auth, event types and add-on format, intents.
* Compatibility with A6 `DefaultMeetingPolicy`, including the PILOT allowlist fallback.

## Known limitations

* The delivery repository has no "operator review" flag for Gmail rows stuck in SENDING.
  `distribute()` returns False for them, so the job eventually fails. A3's
  `list_stuck_sending` exists; A1 should surface those rows.
* A6's policy catches resolver exceptions and denies the space. A transient Chat 503 during
  the policy's own membership check therefore becomes a permanent denial for that pass, and
  my deferral path only applies to my second check.
* Denials are re-audited on every distribute pass.
* SUPPRESSED is final: recaps suppressed in dry-run are not sent when delivery is enabled
  later.
* Meeting timezone is not stored. The default is `America/Los_Angeles` (constructor
  parameter).
* `zoneinfo` needs a tz database in the container image. It falls back to UTC; consider the
  `tzdata` package.
* `google.auth.transport.requests` (used for ADC refresh) needs `requests`. It is present
  transitively but not declared in `pyproject.toml`.

## Outstanding dependencies / requires live verification

* Admin SDK scope: **not added in Phase 1** (lead decision). The factory uses
  `NullMemberEmailResolver`, so spaces whose members lack `email` in the Chat response are
  denied (fail closed). The opt-in path is documented in `chat_gmail_setup.md` §3.5.
* Whether app-auth `members.list` returns `email` in this tenant. Whether the Cloud Run
  metadata server issues `chat.bot`-scoped tokens. Chat app config (non-add-on, audience).
  Gmail display name.
* A6 `verify_chat_request` accepts only `chat@system.gserviceaccount.com`. Add-on Chat apps
  (the default for new apps) use `service-<PROJECT_NUMBER>@gcp-sa-gsuiteaddons.iam.gserviceaccount.com`.
  Either configure a non-add-on app (documented) or extend the verifier.

## Contract change requests (lead)

1. `DeliveryRepository.mark_failed(next_attempt_at=None)` ⇒ ABANDONED is currently implicit.
   It is implemented that way by A3 and relied on here; please document it in `ports.py` or
   add `mark_abandoned`.
2. Add a meeting timezone: a `meeting_instances.timezone` column populated from the Calendar
   event's `start.timeZone`, or `Settings.display_timezone`.
3. Optional: `Settings.delivery_max_attempts` (today `job_max_attempts` is reused).
   `chat_app_audience` has since been added by the lead.
4. Declare `requests` (and optionally `tzdata`) in `pyproject.toml`.
5. (Resolved by lead: pytest `pythonpath = ["."]`.)

## Integration instructions

* A1 container: already calls `build_notifications(...)`. Optional extra kwarg
  `chat_app_credentials` for tests. The bundle has `email, chat, distributor,
  organizer_notifier`. The factory attaches the Chat member resolver to A6's policy.
* The DISTRIBUTE_SUMMARY job should call `distributor.distribute(summary_id)`: retry when it
  returns False, fail permanently on `PolicyDenied` / `NotFoundError`.
* Organizer notices: `organizer_notifier.notify_organizer(instance_id, "NO_TRANSCRIPT")`.
  Retry on `DeliveryError`.
* Review API: `NotificationPreviewer(settings, capabilities=…, uow_factory=…, policy=…,
  chat=container.chat).preview(summary_id, viewer_email=principal.email).as_dict()`.
* `app.api.routes.chat_app.router` is mounted by `app.main` (already listed).

## Review of Agent 2 (Google Workspace integrations) — findings (not edited)

1. **Bug (high):** `app/webhooks/routes.py:139` and `:226` pass `extra={"created": …}`.
   `created` is a reserved `LogRecord` attribute, which raises
   `KeyError: "Attempt to overwrite 'created' in LogRecord"`. The calendar push and
   workspace-events webhooks return 500 as a result. This causes the current
   `tests/unit/workspace/test_ws_webhooks.py` and acceptance failures. Rename the key (e.g.
   `job_created`).
2. `google_auth/credentials.py`: good. No token logging, refresh-token rotation persisted,
   `invalidate()` after 401 (now also used by `GmailSender`), `invalid_grant` raises
   `CredentialsExpired`, and `token_uri` is restricted to Google.
3. `google_auth/scopes.py`: minimal and justified. It lacks
   `admin.directory.user.readonly`; per lead decision this stays out in Phase 1 (opt-in only).
4. `google_common/client.py`: retries every method, including POST, on transport errors and
   timeouts. Fine for idempotent calls. `workspace_events.create` handles ALREADY_EXISTS, but
   confirm `calendar.watch` retries reuse the same channel id (otherwise there is a risk of
   duplicate channels).
5. `google_calendar/client.py respond`: GET plus a PATCH of the full attendees array with
   `sendUpdates=none` and a 412 retry. This is correct given that `events.patch` replaces
   arrays.

## Lead finding F5 (addressed)

The local PILOT allowlist checks (email recipients and space members) were removed from
`RecipientPlanner`. The policy's decision is authoritative. The external-domain checks in the
planner and in `GmailSender` remain. Tests: `test_pilot_allowlist_is_policy_authority` and
`test_real_policy_pilot_allowlist_fallback`.
Local/test Chat token for manual endpoint checks: `Authorization: Bearer orca-test-chat-token`
(A6 test verifier; local/test environments only).

## Follow-up fixes from Agent 2's review (addressed)

1. **Directory resolver caching.** Only definitive results are cached (200 → email, 404 →
   None). 429, rate-limit 403, 5xx, 401 and transport errors raise a retryable
   `DeliveryError` (or `RateLimited`) and are never cached. A non-definitive 403 (scope not
   granted) returns None uncached. A transient error propagates out of `list_member_emails`
   as retryable, so the planner defers the space for that run (A6's policy denies it for
   that run only). Tests: `test_directory_resolver_caches_only_definitive_results`,
   `test_transient_resolver_error_propagates_retryable`.
2. **Gmail/Chat 403 quota reasons.** 403 with `rateLimitExceeded` / `userRateLimitExceeded` /
   `dailyLimitExceeded` / `quotaExceeded` now maps to retryable `RateLimited`, retried
   in-process like 429. Other 403s stay permanent. Tests:
   `test_403_rate_limit_reasons_are_retryable`, `test_403_other_reason_permanent`.
3. **Adapter-level mode gate.** `GmailSender` and `GoogleChatSender` take required
   `external_delivery` and `delivery_enabled` arguments. They raise `ModeViolation` with no
   HTTP call unless both are true. The factory passes `capabilities.external_delivery` and
   `settings.delivery_enabled`. Tests: `test_adapter_refuses_when_delivery_not_allowed`,
   `test_chat_adapter_refuses_when_delivery_not_allowed`,
   `test_factory_real_adapters_refuse_when_delivery_disabled`.
4. **Admin SDK scope.** Not added (Phase 1). The factory default is `NullMemberEmailResolver`,
   with an optional `member_email_resolver=` kwarg for the opt-in.
   Test: `test_factory_phase1_uses_null_member_resolver`.

## Phase D — security finding M4 (addressed)

* `list_member_emails` now authorization-checks **INVITED** members as well as JOINED ones;
  only `NOT_A_MEMBER` is skipped. An invited member whose email can't be resolved makes the
  space unverifiable, so it is denied.
* Tests: `test_members_paginated_humans_only` (now expects the invited member, excludes
  NOT_A_MEMBER) and `test_invited_member_without_email_makes_space_unverifiable`.
* Docs: `chat_gmail_setup.md` §3.5 (new) says allowlisted spaces must be restricted (not
  discoverable or open to the org), with managed membership and history on (later joiners see
  earlier recaps). DMs or small dedicated spaces are preferred. With app auth,
  `showInvited` is unavailable, so pending invitations may be invisible; this is an
  operational control. `NOTIFICATIONS.md` is updated to match.
