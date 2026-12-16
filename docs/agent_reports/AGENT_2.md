# Agent 2 — Google Workspace and meeting integrations: report

## Implementation summary

All Google access is plain `httpx` against documented REST endpoints, routed through one shared client.

| Area | Module | Notes |
|---|---|---|
| Shared client | `app/integrations/google_common/{client,errors,guards,timeutil}.py` | Sends the bearer token and sets timeouts. Retries 429, 5xx, rate-limit 403s and transport errors with exponential backoff plus jitter, honouring `Retry-After` (seconds or HTTP-date). On 401 it drops the cached token, refreshes once, then raises `CredentialsExpired`. Errors are translated to shared exceptions: 400 `GoogleBadRequest`, 403 `GooglePermissionDenied` (an `AuthorizationError`), 404 `GoogleNotFound` (a `NotFoundError`), 409 `GoogleConflict`, 410 `GoogleGone`, 412 `GooglePreconditionFailed`. It never logs bodies, tokens or query strings. `guards.require()` raises `ModeViolation`. |
| Bot OAuth | `google_auth/credentials.py`, `scopes.py` | `BotCredentialsProvider` reads a JSON secret from `SecretProvider` and refreshes through `oauth2.googleapis.com/token`. It keeps the token in memory only and refreshes 5 minutes before expiry; an asyncio lock stops parallel refreshes. `invalid_grant` becomes `CredentialsExpired`; `invalid_client` becomes `ConfigurationError`. A rotated refresh token is saved with `set_secret`. `invalidate()` drops the cache. `BOT_SCOPES` is the single list of scopes. |
| Calendar | `google_calendar/{client,normalize}.py` | `sync` uses a syncToken with `singleEvents=true` and pages through results. A full sync uses `timeMin` = now − 7 days. A 410 triggers a full resync and sets `full_sync_performed`. Normalization covers: recurring ids, `originalStartTime`, all-day events, attendees (including self and resources), organizer, Meet `conferenceData` and `hangoutLink` (code, URI, conferenceId; non-Meet conferencing is ignored), attachments, `sequence`, `updated`, and `orca_synthetic`. `respond` does a GET, copies the attendees array verbatim and changes only the bot's entry, then PATCHes with `sendUpdates=none` and `If-Match: etag`, retrying once on 412; it does nothing if the status is already set. `watch` requires HTTPS. `stop_channel` ignores 404. |
| Meet | `google_meet/client.py` | `resolve_space` (by meeting code). `list_conference_records` filters with `space.name="…" AND start_time>=… AND start_time<=…`; inputs are validated against regexes so the filter cannot be injected. Also `get`, `transcripts.list`, and `entries.list` (pageSize 100, paginated). Segments get stable refs `T0001…`. Speaker names come from `participants.get` (signed-in, anonymous or phone user), cached per call; a 403 or 404 gives an unknown speaker. |
| Workspace Events | `google_meet/workspace_events.py` | `create` sets `includeResource=false` and handles the long-running operation: completed, polled until done, or failed with a google.rpc code (6 means already exists). On 409 or ALREADY_EXISTS it lists subscriptions filtered by `event_types:"…" AND target_resource="…"`. `renew` PATCHes `updateMask=ttl {"ttl":"0s"}`. `delete` ignores 404. |
| Event parser | `google_meet/events.py` | `parse_workspace_event` handles conference started and ended (`conferenceRecord.name`) and transcript fileGenerated (`transcript.name`). It reads the space from `ce-subject`. It never raises: unknown or malformed events become `OTHER`. |
| Docs | `google_docs/{client,parser}.py` | Calls `documents.get?includeTabsContent=true` and reads tabs, the legacy body and tables. The parser handles the header, a `Transcript` marker, `HH:MM:SS` timestamp lines, `Speaker: text` lines, continuation lines and footers. `google_drive/` was not needed (no Drive scope). |
| Transcript service | `app/integrations/transcripts.py` | See the association rules below. |
| Mock workspace | `mock_workspace/workspace.py` | One `MockWorkspace` implements all five ports. Helpers: add, update or cancel events; recurring series sharing one space; external organizers; synthetic flag; start and end conferences; publish transcripts (Meet entries, a Doc copy and an optional Calendar attachment); emitted `WorkspaceEvent`s plus `pubsub_envelope()`. Failure injection: `deny_access(service or resource)`, `expire_credentials`, `inject_rate_limit(op, times, retry_after)`, `invalidate_sync_tokens` (simulates 410). `calls` records every call. |
| Factory | `app/integrations/factory.py` | `build_workspace(settings, *, secrets, clock, http) -> WorkspaceBundle` with `credentials, calendar, meet, docs, workspace_events, transcripts, mock`. MOCK mode uses `MockWorkspace` and makes no network calls. Other modes build real clients with `capabilities_for(mode)` guards; the factory rejects the placeholder secret name. |
| Webhooks | `app/webhooks/routes.py` (exports `router`, `parse_pubsub_envelope`) | Details below. |
| Script | `scripts/authorize_bot.py` | Details below. |

### Transcript association rules (`DefaultTranscriptService`)

* **Which conference record:** if `instance.conference_record_name` is already bound, exactly that record is used, and it is rejected if its space differs from the instance's. Otherwise it is the record whose start falls in `[start − 30 min, end + 60 min]` and is closest to the scheduled start. The window is applied in the API filter and checked again locally. A shared space is never enough on its own.
* **Which transcript:** `FILE_GENERATED` is used. `ENDED` is used only 3 hours after its end time, as a safety net if the file is never generated; acceptance test 7 relies on this. `STARTED` is never used, so the AI never sees partial content.
* **Fallback:** the attachment on this instance's own Calendar event (Docs mime type, title contains "transcript").
* **Access denied:** `TranscriptAccessDenied` is raised when Meet returns 403 and either the Calendar lookup is also denied or no transcript attachment has appeared within 2 hours after the scheduled end. Before that it returns `None`.
* **`fetch(ref, *, instance=None)`** (Phase D fix F9):
  * Meet entries return 403 or 404, or are empty although FILE_GENERATED → try Docs in order: (1) the Doc linked from the Meet transcript (`docsDestination`), then (2) if `instance` is given, the transcript attachment on **that instance's own** Calendar event (`calendar.get_event(instance.calendar_event_id)`).
  * Content read from a Doc is returned with `ref.source=DOCS_ATTACHMENT` and that `docs_document_id`. The Meet `conference_record_name` and `transcript_name` are kept for provenance.
  * If neither Doc yields content, it raises `TranscriptAccessDenied` if any step was denied, otherwise `TranscriptUnavailable` or `TranscriptNotReady`.
  * Without `instance` there is no Calendar lookup, so a ref built from a fileGenerated event (no Doc id) still ends in `TranscriptAccessDenied` on a Meet 403.
  * Empty and not yet generated → `TranscriptNotReady`.

### Webhooks (`app/webhooks/routes.py`)

* **`/webhooks/calendar`**
  * Bad channel token → 401 and a `WEBHOOK_REJECTED` audit record.
  * Missing headers or non-numeric message number → 400.
  * Unknown, inactive or non-CALENDAR_WATCH channel, or resource-id mismatch → audited, then 204 (avoids retry storms).
  * Repeated message number (replay guard) → 204, nothing enqueued.
  * `sync` handshake → 204.
  * Otherwise it enqueues `CALENDAR_SYNC` with key `calendar-sync:push:{ch}:{n}` and dispatches only if the job was newly created.
* **`/webhooks/workspace-events`**
  * OIDC is checked against `[settings.pubsub_push_service_account]`; failure → 401 and an audit record.
  * Body over 256 KB → 413. Not JSON, or not a Pub/Sub envelope → 400 and an audit record.
  * Envelope is authenticated but the CloudEvent is unusable (missing `ce-id`/`ce-type`, bad base64, or data that is not an object) → audited and acknowledged with 204.
  * `ce-time` or `publishTime` outside A6's `check_event_freshness` window → audited and acknowledged with 204 (lead finding F3).
  * Otherwise it enqueues `HANDLE_MEET_EVENT` with key `meet-event:{ce-id}`. The payload is `WorkspaceEvent.model_dump(mode="json")`; the worker rebuilds it with `WorkspaceEvent.model_validate(job.payload)`.
* Lead finding F1 is fixed: the reserved LogRecord key `created` became `job_created`, and log counts use `segment_count`. A regression test runs both handlers with DEBUG logging, and an AST scan found no other reserved `extra` keys in my modules.

### `scripts/authorize_bot.py`

* Loopback flow with PKCE S256, `access_type=offline`, `prompt=consent`, `login_hint`, and a constant-time state check.
* Checks the ID token: `email` equals the bot email, `email_verified`, `hd` equals the domain, `aud` equals the client id, and the issuer. Also checks that every scope was granted.
* Writes nothing to disk. The secret JSON goes to stdout only when stdout is piped (into `gcloud secrets versions add … --data-file=-`). It refuses to print to a terminal before the flow starts unless `--print-to-terminal` is passed.
* Writing to Secret Manager is an explicit opt-in (`--write-secret-manager`), uses the google-cloud-secret-manager library, and never shells out to gcloud.

## Files

* Code: `app/integrations/__init__.py`, `app/integrations/factory.py`, `app/integrations/transcripts.py`, `app/integrations/google_common/*`, `google_auth/*`, `google_calendar/*`, `google_meet/*`, `google_docs/*`, `mock_workspace/*`, `app/webhooks/*`, `scripts/authorize_bot.py`
* Tests in `tests/unit/workspace/`: `conftest.py`, `test_ws_google_common.py`, `test_ws_credentials.py`, `test_ws_calendar.py`, `test_ws_meet.py`, `test_ws_workspace_events.py`, `test_ws_docs.py`, `test_ws_transcripts.py`, `test_ws_mock_and_factory.py`, `test_ws_webhooks.py`, `test_ws_authorize_bot.py`
* Docs: `docs/GOOGLE_WORKSPACE_SETUP.md`, `docs/OAUTH_SCOPES.md`

## Automated tests

* `.venv/bin/python -m pytest tests/unit/workspace -q -p no:cacheprovider` → **153 passed, 0 failed, 0 skipped** (7 new F9 tests). The earlier 146 also passed with `-o log_level=DEBUG`.
* QA `tests/acceptance/test_35_transcript_fallback.py` in the real tree: **1 passed, 1 failed** (`test_docs_attachment_fallback`). It fails because A1's handler still calls `fetch(ref)` without the instance. In a scratch copy of the repo with the two-line A1 change below applied, test 35 and test 07 together gave **3 passed**.
* `.venv/bin/ruff check <my paths> tests/unit/workspace` → clean. `.venv/bin/mypy <my paths>` (strict, from pyproject) → no issues in 26 files.
* What the tests cover:
  * Google HTTP mocked with respx: pagination, 410 resync, 429 with Retry-After, 5xx backoff, rate-limit 403, 401 refresh, `invalid_grant`, 403, 412 retry, transport errors, no secrets in logs.
  * Mode guards in READ_ONLY and PREVIEW.
  * Recurring-meeting isolation: one space, three occurrences, and a transcript only ever returned for its own occurrence.
  * Ad-hoc reuse of a Meet link outside the window, and binding to an exact conference record.
  * Docs fallback and both access-denied paths.
  * Webhook replay, sync handshake, bad auth, malformed input, and stale or future events.
  * A full synthetic MOCK workflow, asserting zero HTTP calls.
* Full repository run, for information only:
  * Acceptance test 07 (delayed transcript) now passes after the FILE_GENERATED readiness change. Test 08 passed when run alone; it had failed once in a full run while other agents were editing.
  * Remaining failures belong to other agents: 13 (Gmail 429: `NotFoundError job … not found` in `app/database/repositories/jobs.py`), and 14 and 15 (AI timeout / malformed output).

## Known limitations

1. Each start of transcription creates a separate transcript. `TranscriptRef` holds one, so the earliest `FILE_GENERATED` one is used and later ones are ignored. Contract change request 1 below would fix this.
2. The Docs transcript format is undocumented, so the parser is based on the layout I observed. Docs-path segments have no `start_time`, because `get_document_segments(document_id)` has no base-time parameter.
3. When Meet is denied, the access-denied decision waits for a grace period: the Docs attachment can appear late, so the service returns `None` until 2 hours after the scheduled end.
4. Unknown Calendar channels get a 204 (audited) rather than an error, so stale channels do not cause retry storms.
5. httpx logs full URLs, including sync and page tokens, at INFO. **Agent 1 must set the `httpx` and `httpcore` loggers to WARNING.**
6. `GoogleApiClient` also retries POSTs on 5xx. That is safe for `watch` (same channel id) and `subscriptions.create` (409 is handled). Notifications use their own client.
7. The full-sync lookback (7 days) and the windows (30, 60 and 120 minutes, 3 hours) are constructor defaults, not Settings fields.

## Outstanding dependencies

* **A1:**
  * Mount `app.webhooks.router`.
  * Provide `app.state.container` with `settings, clock, uow_factory, audit, dispatcher, request_verifier`.
  * In the HANDLE_MEET_EVENT worker, rebuild `WorkspaceEvent` from `job.payload`, then call `parse_workspace_event`.
  * Use `bundle.mock` for MOCK scenarios.
  * Raise the `httpx` log level.
  * Bind `ref.conference_record_name` to the instance after `find_transcript` (UNIQUE constraint).
* **A1 (required for F9 / acceptance test 35):** in `app/meetings/transcript_handlers.py` (`handle_analyze_meeting`), replace `transcript = await c.transcripts.fetch(ref)` with:
  ```python
  transcript = await c.transcripts.fetch(ref, instance=snapshot)
  ref = transcript.ref   # persist the source actually read (DOCS_ATTACHMENT on fallback)
  ```
  Until the lead adds `instance` to the Protocol (contract change request 5), this needs `# type: ignore[call-arg]` or `getattr`.
* **A3:** `subscriptions.get_by_external_id` / `record_message_number`, `jobs.enqueue` returning `(job, created)`, and the `kind="CALENDAR_WATCH"` value.
* **A6:** `verify_calendar_channel_token`, `verify_google_oidc`, and `check_event_freshness` (imported from `app.security.verification`). `SecretProvider.set_secret` receives the configured `…/versions/latest` name; A6's `parse_secret_name` must strip the version.

## Contract change requests

1. Allow multiple transcripts per instance: either `TranscriptRef.transcript_names: tuple[str, ...]`, or `TranscriptService.find_transcripts` returning a sequence.
2. Add an optional `base_time` to `DocsClient.get_document_segments`, so Docs-path segments get timestamps.
3. Add Settings fields for the association window, the ENDED and Docs grace periods, and the full-sync lookback.
5. `TranscriptService.fetch(self, ref: TranscriptRef, *, instance: MeetingInstance | None = None) -> Transcript`. Needed so the Calendar-attachment fallback can work for refs that carry no Doc id (F9). The change is backward compatible.
4. Decide whether to add `admin.directory.user.readonly` to `BOT_SCOPES` (see the A5 review). Today it is deliberately **not** requested; it is marked "pending lead decision" in `docs/OAUTH_SCOPES.md`.

## Review of Agent 5 notifications (read-only; no edits)

* **Scope mismatch (Medium):** `DirectoryMemberEmailResolver` (`google_chat/sender.py`) calls the Admin SDK with the bot token and needs `admin.directory.user.readonly`, which is not in `BOT_SCOPES`. When the Chat API omits a member's email, it gets a 403 and the space is denied. This fails closed, so it is safe, but allowlisted spaces will not work. Needs a lead decision (contract change request 4).
* **Resolver caching (Low):** it caches `None` for any non-200 response, including 5xx and 429. One transient error makes a space unauthorized until the process restarts. It should cache only 200 and 404 responses.
* **Gmail retries (Low):** Gmail's `request_with_retries` treats a 403 with `userRateLimitExceeded` or `dailyLimitExceeded` as a permanent error. Gmail sometimes reports quota problems as 403; these could map to `RateLimited`.
* **Defence in depth (Low):** `GmailSender` and `GoogleChatSender` do not check `capabilities.external_delivery` or `delivery_enabled` themselves; only the distributor does. Consider the same adapter-level guard pattern used in `google_common/guards.py`.
* **Good:**
  * Senders accept only internal recipients, with exact domain matching, checked right before sending.
  * The Chat `requestId` is a deterministic UUID5.
  * Gmail is not retried on 5xx or timeouts (send is not idempotent).
  * 401 calls `invalidate()` on my provider (duck-typed, which matches `RefreshableCredentials`).
  * Response bodies are never logged.
  * The Chat app identity is separate from the bot user.

## Integration instructions

```python
from app.integrations.factory import build_workspace
ws = build_workspace(settings, secrets=security.secrets, clock=clock, http=http_client)
container.google_credentials, container.calendar, container.meet = ws.credentials, ws.calendar, ws.meet
container.docs, container.workspace_events, container.transcripts = ws.docs, ws.workspace_events, ws.transcripts
app.include_router(app.webhooks.router)   # /webhooks/calendar, /webhooks/workspace-events
```

* Event types for Meet subscriptions: `app.integrations.google_meet.MEET_EVENT_TYPES`.
* Subscription target: `f"//meet.googleapis.com/{space_name}"`.
* Pub/Sub topic: `settings.workspace_events_topic`.
* Calendar watch: `calendar.watch(channel_id, token=<channel token secret>, address=f"{settings.public_base_url}/webhooks/calendar", ttl_seconds=settings.calendar_watch_ttl_seconds)`. Store the result as `workspace_subscriptions(kind="CALENDAR_WATCH", external_id=channel_id, resource_id=...)`.
* For tests and MOCK mode, drive scenarios with `ws.mock` (`add_event`, `start_conference`, `publish_transcript`, `published_events`, `pubsub_envelope`).
* Run the tests with `.venv/bin/python -m pytest` (or rely on the new `pythonpath=["."]`).
