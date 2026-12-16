# ORCA AI — Testing Strategy

Owner: Agent 8 (independent QA). This document describes how ORCA AI is tested, how to run
every layer, how the simulated Google Workspace works, and which test proves each of the 30
Phase-1 acceptance requirements.

## 1. Principles

* **Requirements first.** Acceptance tests are written from the requirements and the public
  contracts (ARCHITECTURE §4–§8), not from the implementation. They drive the system only
  through `create_app(settings, container)`, `build_container(settings, **overrides)`,
  `Container.run_due_jobs()`, the HTTP endpoints of ARCHITECTURE §7, Google's public REST APIs
  (simulated at the HTTP layer) and direct database reads for assertions.
* **No real external calls, synthetic data only.** Every outbound HTTP request is intercepted by
  `respx`; any non-Google host is recorded and refused, and a socket guard fails the test if
  anything tries to open a non-loopback connection. People are fictional `@orcarehab.com`
  employees and `@example.com` externals; every simulated event carries
  `extendedProperties.private.orca_synthetic="true"`.
* **Never weaken a test to make it pass.** A test is only marked `xfail(strict=True)` when the
  guarantee is genuinely impossible (documented reason). Tests skip *only* when an
  implementation module is missing (`implementation module X not present yet`).
* **Real adapters, simulated Google.** Workflow scenarios run in PILOT / PREVIEW / READ_ONLY
  with the real Google adapters, real job runner, real policy, real database; only Google, the
  AI model and (where the scenario is not about auth) request verification are replaced.

## 2. Test layers

| Layer | Location | Scope | Needs DB | Owner |
|---|---|---|---|---|
| Unit | `tests/unit/<area>/` | one module, fakes for ports, no network, no DB | no | each agent |
| Integration | `tests/integration/<area>/` | repositories/UoW/migrations, API with DB | yes | A1, A3 |
| Security | `tests/security/` | authz matrix, OIDC verification, mode/config guards, recipient rules | some | A6 |
| Acceptance | `tests/acceptance/` | end-to-end scenarios against the simulated Workspace | yes (`orca_test_a8`) | A8 |

## 3. How to run

Local PostgreSQL cluster (isolated, `127.0.0.1:55432`, user `orca_dev`, no password):

```bash
./scripts/local_db.sh start                    # or: make db-start
psql -h 127.0.0.1 -p 55432 -U orca_dev -d postgres -c 'CREATE DATABASE orca_test_a8'  # once
```

| What | Command |
|---|---|
| Everything | `.venv/bin/pytest` (or `make test`) |
| Unit only | `.venv/bin/pytest tests/unit` |
| Integration | `TEST_DATABASE_URL=postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_test .venv/bin/pytest tests/integration` |
| Security | `.venv/bin/pytest tests/security` |
| Acceptance | `.venv/bin/pytest tests/acceptance -q` |
| One scenario | `.venv/bin/pytest tests/acceptance/test_05_recurring_instances.py -q` |
| Acceptance only (marker) | `.venv/bin/pytest -m acceptance` |
| Lint | `.venv/bin/ruff check app tests` |
| Types | `.venv/bin/mypy app` |

Acceptance-specific environment variables:

* `ORCA_A8_DATABASE_URL` — database for acceptance tests (default
  `postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_test_a8`). The schema `orca_ai` is
  **dropped and recreated** from `app.database.models.Base.metadata` at session start and every
  table is truncated before each test, so never point it at a database you care about.
  Concurrent acceptance runs on the same database are serialized with a Postgres advisory lock.
* `ORCA_A8_LOG_LEVEL` — root log level during acceptance runs (default `DEBUG`, so every log
  statement in the code under test executes and is leak-scanned; use `WARNING` only to bisect a
  logging-related failure).

A full acceptance run takes ~30 s (93 tests). Final-review baseline (16 Dec 2026): whole
repository `1049 passed, 1 xfailed`; acceptance `92 passed, 1 xfailed`.

## 4. The simulated Google Workspace (`tests/acceptance/simulator/`)

`GoogleWorkspaceSim` (`workspace.py`) is a stateful, in-memory tenant seen from the bot account
`orcabot@orcarehab.com`, mounted with `respx` on the real Google hostnames. Shapes follow the
official REST references (verified Dec 2026).

| API | Endpoints simulated | Notable fidelity |
|---|---|---|
| OAuth 2.0 | `POST oauth2.googleapis.com/token` (refresh_token, jwt-bearer), GCE metadata token | `400 invalid_grant` when the refresh token is revoked; access tokens expire after 3599 s on the test's FrozenClock; every API call is checked against issued tokens (401 UNAUTHENTICATED) |
| OIDC certs | `/oauth2/v1/certs` (PEM), `/oauth2/v3/certs` (JWK) | locally generated RSA key (`oidc.py`) for real-verifier tests |
| Calendar v3 | `events.list`, `events.get`, `events.instances`, `events.patch`, `events.watch`, `channels.stop` | `syncToken`/`pageToken`/`nextSyncToken`; `singleEvents=true` expands recurring instances (`{id}_{YYYYMMDDTHHMMSSZ}`, `recurringEventId`, `originalStartTime`), otherwise returns the master with `recurrence`; deleted events in incremental sync with minimal payload; `410 fullSyncRequired` for stale tokens; `400` for forbidden parameter combos with `syncToken`; PATCH replaces arrays wholesale and a non-organizer may change only its own `responseStatus` (`403 forbiddenForNonOrganizer` otherwise); events rendered in `America/Los_Angeles` offsets; `conferenceData` + `hangoutLink`; transcript Doc attachments |
| Meet v2 | `spaces.get` (name or meeting-code alias), `conferenceRecords.list/get` (filter `space.name`, `space.meeting_code`, `start_time`, `end_time`, `IS NULL`), `participants.list/get`, `transcripts.list/get`, `transcripts.entries.list/get` | newest-first ordering, documented page sizes (entries default 10/max 100), transcript states `STARTED/ENDED/FILE_GENERATED`, `docsDestination` only when the file exists, entries hidden while `STARTED` |
| Workspace Events v1 | `subscriptions.create/get/list/patch/delete/reactivate`, `operations.get` | returns long-running `Operation` (done) wrapping the `Subscription`; invitees may only subscribe to `conference.v2.started` + `transcript.v2.fileGenerated` (others 403); `409 ALREADY_EXISTS` with `ErrorInfo.metadata.current_subscription`; 7-day expiry; `updateMask=ttl` renewal |
| Docs v1 / Drive v3 | `documents.get`; `files.get`, `files.export` (text/plain) | Meet transcript-doc layout (timestamps + `Speaker: text` paragraphs) |
| Gmail v1 | `users.messages.send` (JSON `raw` and `/upload` media) | every message MIME-decoded (`SentEmail`: to/cc/bcc, subject, text, html, headers) |
| Chat v1 | `spaces.messages.create`, `spaces.members.list`, `spaces.findDirectMessage` | `requestId` idempotency (same id ⇒ same message, no duplicate); memberships return `users/{id}` only (no e-mail), as the real API does |
| People v1 / Admin Directory | `people.get`, `admin/directory/v1/users/{key}` | resolves simulated user ids to e-mails (opt-in Chat member resolution) |

**Scripted faults** — `sim.fault(op, status, times=…, retry_after=…, delay=…, crash=…,
after_success=…)` injects 429 + `Retry-After`, 403, 404, 5xx, latency, and *simulated process
death* (`SimulatedCrash`, a `BaseException` raised into the app, optionally after the operation
succeeded — e.g. Gmail accepted the message but the instance died before the DB commit).
`sim.revoke_refresh_tokens()` / `sim.authorize(token)` script OAuth expiry and re-consent.

**Inbound deliveries** (`push.py`) — Calendar push notifications (exact `X-Goog-*` headers incl.
channel token and message number) and Pub/Sub push envelopes carrying Workspace Events
CloudEvents (`ce-id`, `ce-type`, `ce-subject`, `ce-time`, `ce-source` attributes, base64 JSON
`data`).

**Every call is recorded** (`sim.calls`: operation id, params, headers, body, wall time and
frozen-clock time) so tests assert exact request semantics (e.g. `sendUpdates=none`) and timing
(Retry-After honoured).

### Harness (`tests/acceptance/support/`)

* `harness.py` — builds `Settings` (`_env_file=None`, environment `test`), a `FrozenClock`, the
  real container (`build_container(settings, clock=…, analyzer=TranscriptAnalyzer(ScriptedProvider,
  settings, clock), secrets=…, request_verifier=…, directory=…)`) and the FastAPI app (lifespan
  run); drives the system via HTTP and `run_due_jobs()`; `advance()` moves the clock and calls
  the scheduler `reconcile` endpoint; `restart()` simulates a new Cloud Run instance.
* `ai.py` — `ScriptedProvider` implements the `AIProvider` Protocol: by default a grounded model
  that cites real `[Txxxx]` segments; per-call behaviours emulate timeouts, hangs, invalid
  output, hallucinated action items and prompt-injection compliance. Outputs are fitted
  recursively to whatever schema the analyzer requests.
* `doubles.py` — `SimSecretProvider` (OAuth client JSON + channel token), `PermissiveVerifier`
  (checks presence of OIDC bearer / exact channel token, not signatures — used only where the
  scenario is not about auth), `SimDirectory`.
* `db.py` — synchronous (psycopg2) access for schema reset, truncation and assertions.
* Opt-in Chat configuration (`make_harness(chat_opt_in=True)`): the documented A5 opt-in
  (Admin SDK Directory member resolution + Chat app token) — needed because the Phase-1 default
  fails closed for every Chat space (see §7).

## 5. Requirement → test mapping (30 Phase-1 scenarios)

| # | Requirement | Test(s) |
|---|---|---|
| 1 | Valid internal invitation received | `test_01_valid_invitation.py` (registered, SCHEDULED, Meet space resolved, participants, subscription with exactly the 2 invitee event types, audit; no duplicates on re-sync) |
| 2 | Authorized invitation accepted | `test_02_invitation_accepted.py` (one PATCH, `sendUpdates=none`, only bot `responseStatus`, guests preserved, audit; auto-accept off ⇒ no PATCH) |
| 3 | Meeting rescheduled | `test_03_meeting_rescheduled.py` |
| 4 | Meeting cancelled | `test_04_meeting_cancelled.py` (+ restore) ; `test_34::test_bot_removed_from_event_cancels` |
| 5 | Recurring instances independent | `test_05_recurring_instances.py` (shared space, out-of-order transcripts, no cross-association) |
| 6 | Meeting ends → summary | `test_06_meeting_ends_summary.py` (full lifecycle to COMPLETED, REFERENCE_ONLY, prompt hygiene, citations, one e-mail) |
| 7 | Transcript delayed | `test_07_transcript_delayed.py` (polling, lost event, no partial analysis, polling stops) |
| 8 | Transcript unavailable | `test_08_transcript_unavailable.py` (SKIPPED/NO_TRANSCRIPT, exactly one organizer notice) |
| 9 | Transcript access denied | `test_09_transcript_access_denied.py`; fallback: `test_35::test_docs_attachment_fallback` |
| 10 | Duplicate notifications | `test_10_duplicate_notifications.py` |
| 11 | Out-of-order notifications | `test_11_out_of_order.py` (fileGenerated before started; Calendar message-number replay guard) |
| 12 | OAuth credentials expire | `test_12_oauth_expired.py` (access-token expiry transparent; `invalid_grant` ⇒ non-retryable FAILED + ERROR alert + no secrets logged; recovery after re-auth with and without restart) |
| 13 | Google 429 rate limits | `test_13_rate_limits.py` (Calendar, Meet entries, Gmail; Retry-After honoured) |
| 14 | AI timeout | `test_14_ai_timeout.py` (retry then recover; hanging provider cut off; bounded persistent failure) |
| 15 | AI malformed structured output | `test_15_ai_malformed_output.py` (repair retry, never persisted, bounded, unverifiable citations flagged) |
| 16 | AI invents action items | `test_16_ai_invented_action_items.py` |
| 17 | Misleading instructions in transcript | `test_17_prompt_injection.py` |
| 18 | Unauthorized user requests summary | `test_18_unauthorized_summary_request.py` (401/403/404, audited, not listed, cannot approve) |
| 19 | External organizer invites bot | `test_19_external_organizer.py` |
| 20 | External participants | `test_20_external_participants.py` (never e-mailed, Chat space with external member not posted) |
| 21 | Email succeeds, Chat fails | `test_21_email_ok_chat_fails.py` (retry sends only Chat, deterministic `requestId`) |
| 22 | Delivery retried | `test_22_delivery_retried.py` (eventually SENT once; ABANDONED after max; 4xx not retried) |
| 23 | Two workers concurrently | `test_23_concurrent_workers.py` (two containers + duplicate run-job + double approve) |
| 24 | Cloud Run restart mid-processing | `test_24_restart_during_processing.py` (lease respected then reclaimed; e-mail at-most-once; no false PROCESSING_FAILED notice / bounded retries for an unconfirmed send; exactly-once xfail(strict) with reason) |
| 25 | Participant loses access | `test_25_participant_loses_access.py` (deactivated user denied; inactive attendee gets no recap; principal unknown to the directory gets no role/grant access in deployed-environment mode) |
| 26 | HR meeting / unauthorized employee | `test_26_hr_meeting_access.py` (organizer-only view + delivery; never sent to a provider not approved for HR data) |
| 27 | Transcript retention expires | `test_27_transcript_retention.py` (REFERENCE_ONLY, TEMPORARY purge keeps reference, summary retention, title/participant scrub to tombstone that is never re-processed) |
| 28 | Sensitive info excluded from logs | `test_28_sensitive_info_not_logged.py` (DEBUG logs + stdout/stderr scanned for transcript text, AI output, e-mail body, tokens, secrets) |
| 29 | Long meeting exceeds context | `test_29_long_meeting_chunking.py` (pagination, chunk budget, coverage, one summary) |
| 30 | No duplicate AI charges / delivery | `test_30_no_duplicate_charges_or_delivery.py` |

Additional acceptance coverage:

| Topic | Test |
|---|---|
| Real request verifier (RSA-signed OIDC, certs endpoint; forged/expired/audience/SA/issuer/unverified; internal endpoints; channel token) | `test_31_real_request_verification.py` |
| MOCK smoke (no Google calls), READ_ONLY, PREVIEW, PILOT organizer + recipient allowlists, manual approval / rejection, delivery kill-switch | `test_32_operating_modes.py` |
| PRODUCTION config refusal, PILOT allowlist requirement, AI provider allowlist, real-data guard (incl. PREVIEW + flag), no Meet link | `test_33_guards_and_config.py` |
| 410 full re-sync, pagination, unknown channel, 409 subscription adoption, subscription + watch renewal | `test_34_sync_and_subscriptions.py` |
| Docs-attachment fallback, transient Meet 5xx | `test_35_transcript_fallback.py` |

## 6. Interpreting failures

Assertion messages append a diagnostic dump (`support/flows.py::explain`): instance state /
skip reason, every job (type, status, attempts, idempotency key, last error, run_after),
deliveries, the frozen clock, the last Google calls with status codes, warnings/errors logged
and the last HTTP responses. Everything in it is synthetic.

## 7. Known limitations of simulation vs live Google

* **Fidelity is from documentation, not traffic.** Field names and error shapes follow the
  public references; undocumented behaviour (exact error messages, eventual-consistency delays,
  quota windows) is approximated.
* **Invitee transcript access is UNVERIFIED** (ARCHITECTURE §2): whether a bot that never joined
  counts as a Meet "participant" for `transcripts.entries` must be confirmed in the live tenant.
  The simulator lets tests choose either behaviour (403 faults); the Docs-attachment fallback is
  therefore essential.
* **Workspace Events**: operations complete synchronously (`done: true`); real creates may be
  asynchronous. The 409 `ErrorInfo` metadata key (`current_subscription`) is modelled on the API
  behaviour but not confirmed in the reference page. Subscription suspension
  (`SUSPENDED` + `suspensionReason`) and Pub/Sub retry/back-off are not simulated.
* **Pub/Sub**: delivery is synchronous HTTP from the test; redelivery, ordering and ack-deadline
  semantics are emulated by explicitly re-posting envelopes.
* **Calendar push**: Google sends the initial `sync` notification asynchronously; the harness
  sends it explicitly. Channel expiry is not enforced by the simulator (no pushes after expiry
  is the app's concern).
* **Chat**: membership responses contain only `users/{id}` (faithful); with the Phase-1 default
  (no Admin SDK resolver) every Chat space fails closed, so Chat delivery scenarios use the
  documented opt-in configuration.
* **Gmail**: send never fails for invalid-but-syntactically-correct recipients (real Gmail
  bounces asynchronously); no bounce simulation.
* **OIDC**: the verifier is exercised with a locally generated key on the simulated certs
  endpoint; Google's key rotation cadence and `Cache-Control` behaviour are approximated.
* **Time**: the FrozenClock drives the app, the DB repositories and the simulator; wall-clock
  sleeps inside adapters (e.g. Retry-After) are real but kept ≤ 2 s.
* **Directory liveness in deployed environments**: until a real Directory (Employee Portal)
  adapter exists, "participant loses access" relies on Google SSO/IAP refusing suspended
  accounts; acceptance tests exercise it with a simulated directory only.
* **Exactly-once e-mail is impossible** (no Gmail idempotency key): the achievable guarantee
  (at-most-once after a crash between send and commit) is tested; the impossible one is a
  `xfail(strict=True)` test documenting why.
