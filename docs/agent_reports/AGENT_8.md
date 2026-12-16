# Agent 8 — Independent QA & Acceptance Testing: report

## Delivered

| Path | Content |
|---|---|
| `tests/acceptance/simulator/workspace.py` | Stateful simulated Google Workspace on respx: OAuth token (+ `invalid_grant`), GCE metadata, OIDC certs, Calendar v3, Meet v2, Workspace Events v1, Docs v1, Drive v3, Gmail v1 (MIME decoded), Chat v1 (`requestId` idempotency), People / Admin Directory; access-token validation on every call; scripted faults (429 + Retry-After, 4xx, 5xx, delays, simulated process death before/after a successful call) |
| `tests/acceptance/simulator/push.py` | Calendar push headers, Pub/Sub push envelopes with CloudEvent `ce-*` attributes |
| `tests/acceptance/simulator/oidc.py` | Local RSA key published as Google certs (v1 PEM / v3 JWK); RS256 ID-token minting |
| `tests/acceptance/support/` | harness (real `create_app` + `build_container`, FrozenClock, restart, drain, reconcile), `ScriptedProvider` (AIProvider Protocol), test doubles, DB helper, diagnostics |
| `tests/acceptance/test_01…test_35_*.py` | 90 tests: all 30 required scenarios + real verifier, modes, config/real-data guards, sync/subscription resilience, transcript fallback |
| `docs/TESTING.md` | strategy, layers, exact commands, local Postgres, simulator design, requirement→test table, simulation limitations |

Run: `.venv/bin/pytest tests/acceptance -q` (~30 s, DB `orca_test_a8`, schema recreated per
session, runs serialized with an advisory lock). Lint: `ruff check tests/acceptance` clean
(`tests/acceptance/ruff.toml` extends the project config, ignores PT018 only).

## Current status (16 Dec 2026, 12:04)

`87 passed, 2 failed, 1 xfailed (strict)` — stable across 3 consecutive runs, DEBUG logging, no
workarounds.

* `test_25_participant_loses_access.py::test_inactive_attendee_gets_no_recap` — F6
* `test_35_transcript_fallback.py::test_docs_attachment_fallback` — F9
* xfail(strict): `test_24::test_crash_after_email_accepted_exactly_once_recorded_sent` —
  impossible guarantee (Gmail has no idempotency key; ORCA chooses at-most-once).

## Findings (severity, owner, evidence)

| ID | Sev | Owner | Finding | Status |
|---|---|---|---|---|
| F9 | **High** | A2 | Docs-attachment fallback is not used when Meet denies transcripts: the ref built from the `fileGenerated` event / list has no `docs_document_id`, `_fetch_meet` only falls back when it does, and the Calendar attachment (already fetched via events.get) is never consulted ⇒ SKIPPED/TRANSCRIPT_ACCESS_DENIED although the attached Doc is readable. This is exactly the UNVERIFIED invitee case of ARCHITECTURE §2. Repro: `test_35::test_docs_attachment_fallback` (observed: `meet.entries.list 403`, no `docs.documents.get`, skip_reason TRANSCRIPT_ACCESS_DENIED). | open |
| F10 | **High** (requirement gap, deployed envs) | A6 | Outside local/test the Directory is `MockDirectory(users=())` and recipient authorization treats unknown users (`get_user → None`) as active ⇒ requirement 25 (participant loses access) cannot be enforced in staging/production until a real Directory adapter exists. Documented by A6 as a limitation; must be a go-live blocker or explicitly accepted risk. | open (design) |
| F6 | Medium | A1/A6 | `build_container(directory=…)` reaches principal authentication (`container.directory`) but NOT `MeetingPolicy` (built inside `build_security` with its own directory) ⇒ two directories disagree; a deactivated attendee still receives the recap. Repro: `test_25::test_inactive_attendee_gets_no_recap` (sam.patel deactivated, still in recipients). Policy logic itself checks `active` correctly. | open |
| F8 | Medium (design) | A5/lead | Phase-1 default Chat configuration can never deliver to a space: Chat `members.list` returns `users/{id}` only and the default `NullMemberEmailResolver` fails closed. Chat works only with the opt-in Admin SDK resolver (scope `admin.directory.user.readonly`). Scenarios 21/28/30 use that opt-in (`make_harness(chat_opt_in=True)`). | accepted? (lead decision) |
| F7 | Low | A1/A5 | After a crash post-Gmail-accept the SUMMARY delivery correctly stays SENDING (no resend), but DISTRIBUTE_SUMMARY retries 6× then FAILS and a PROCESSING_FAILED notice is e-mailed to the organizer although the recap was delivered (misleading). Repro: `test_24::test_crash_after_email_accepted_never_double_sends` (2 e-mails: recap + PROCESSING_FAILED). | open |
| F4 | Low | A1/A4/lead | `AIOutputValidationError` is `retryable=True` in the exceptions contract, but the ANALYZE job fails permanently on attempt 1. Decide which is intended and align contract/docs. | open |
| F1 | High | A2 | `/webhooks/calendar` returned 500 whenever INFO logging was enabled: `logger.info(extra={"created": …})` collides with a LogRecord attribute. | **fixed** upstream (verified) |
| F2 | Medium | A1 | Container did not pass its clock to `create_uow_factory` ⇒ job due-ness used wall time, polling/backoff never became due under the injected clock. | **fixed** upstream (verified) |
| F5 | Medium | A4/A1 | A hanging provider (ignoring its HTTP timeout) blocked the worker beyond `ai_timeout_seconds`. | **fixed** (worker budget; `test_14::test_hanging_provider_is_cut_off` passes) |
| F3 | — | A1 | `JobRepository.complete → NotFoundError` escaping `run_due_jobs` observed once during the F2 workaround run; not reproducible after F2/F5 fixes. | closed (not reproducible) |

Other observations (no test failure): the app analyses a Meet transcript in state `ENDED`
(before `FILE_GENERATED`) when entries are present — acceptable, but entries may still be
incomplete at that point; consider waiting for `FILE_GENERATED` or a grace period. Makefile
`test-acceptance` help text says "MOCK" but acceptance runs PILOT/PREVIEW/READ_ONLY with real
adapters and uses `orca_test_a8` (A7 file).

## Limitations / how to extend

See `docs/TESTING.md` §7 (simulation fidelity, UNVERIFIED invitee transcript access,
synchronous Workspace Events operations, no Pub/Sub redelivery engine, Gmail bounces). Add a
scenario by creating `tests/acceptance/test_NN_*.py`, using `make_harness(mode, **settings)`,
`support.flows` steps, `sim.fault(...)` for failures and DB/simulator assertions.

## Final review (16 Dec 2026, Phase D/E)

### Regression status

| Run | Result |
|---|---|
| Whole repository `.venv/bin/pytest -q` | **1049 passed, 1 xfailed** (1046 + 3 new acceptance tests) |
| Acceptance `.venv/bin/pytest tests/acceptance -q` (×3) | **92 passed, 1 xfailed**, identical each run |
| `ruff check app tests` / `mypy app` (strict) | clean / no issues in 130 files |

The single xfail is `test_24::test_crash_after_email_accepted_exactly_once_recorded_sent`
(strict; impossible guarantee, see below).

### Previous findings: re-verification

| ID | Status | Evidence |
|---|---|---|
| F1 | closed | no `extra={"created": ...}` left in `app/`; all webhook tests run at DEBUG logging |
| F2 | closed | `app/container.py:183` `create_uow_factory(settings, clock=clock)`; scenarios 07/08/14/15 pass without the diagnostic switch (removed from the harness) |
| F3 | closed | not reproducible in ≥6 full runs since F2/F5 |
| F4 | closed | `AIOutputValidationError.retryable = False` (`app/core/exceptions.py:124`), matching the behaviour; `test_15::*` pass |
| F5 | closed | `test_14::test_hanging_provider_is_cut_off` passes (cut off < 4 s with a 0.3 s budget) |
| F6 | closed | `build_security(directory=...)` feeds policy + principal auth; `test_25::test_inactive_attendee_gets_no_recap` passes |
| F7 | closed | new `test_24::test_unconfirmed_delivery_does_not_raise_false_failure_notice`: after a crash post-Gmail-accept, 6 h of reconcile → exactly 1 e-mail, no PROCESSING_FAILED notice, ≤ 3 DISTRIBUTE attempts |
| F8 | open, accepted design (Low) | default `NullMemberEmailResolver` still fails closed for every Chat space; Chat needs the opt-in Admin SDK resolver. Safe; functional gap only |
| F9 | closed | `test_35::test_docs_attachment_fallback` passes (Meet 403 → Calendar attachment → Docs, source DOCS_ATTACHMENT, 1 analysis) |
| F10 | mitigated; residual Medium | `strict_unknown_principals` (on outside local/test) gives unknown principals no role/grant access. New `test_25::test_unknown_principal_gets_no_role_access_when_strict` (self-claimed ADMIN denied all 4 permissions). Residual below (R1) |

New acceptance test for M2: `test_27::test_summary_retention_scrubs_meeting_metadata`
(title and participants scrubbed, the title canary is gone from every table, a re-sync does
not re-accept or re-analyse). Passes.

### Remaining findings

No Critical or High findings remain.

| ID | Sev | Finding / evidence |
|---|---|---|
| R1 | Medium | **Recipient liveness in deployed environments.** Outside local/test the Directory is still `MockDirectory(users=())`, and `_authorize_person` denies only when `user is not None and not user.active` (`app/permissions/policy.py:284-286`). A suspended or departed employee who is still on the calendar invite keeps receiving recaps at the organisation's own mailbox. Viewing is protected by SSO/IAP plus F10. To close it, ship the Employee Portal / Admin SDK Directory adapter before broad production use, or accept the risk explicitly for PILOT. |
| R2 | Low | F8 (Chat default fails closed): document it in the runbook so PILOT operators enable the Admin SDK resolver deliberately. |
| R3 | Low | The app analyses Meet transcripts in state `ENDED` when entries exist, before `FILE_GENERATED`; entries could still be incomplete. Consider a short grace period. |
| R4 | Low (A7) | The Makefile `test-acceptance` help text says "MOCK"; acceptance uses PILOT/PREVIEW/READ_ONLY with real adapters and DB `orca_test_a8`. |

Requirements coverage: all 30 scenarios have passing acceptance tests (`docs/TESTING.md` §5).
Covered as well:
- all 5 modes, with the capability matrix checked through behaviour;
- PRODUCTION refuses to start without both flags;
- the real-data guard;
- the real OIDC verifier, which rejects 8 kinds of invalid token;
- external organizers and participants are excluded;
- HR data never goes to a non-approved AI provider;
- no transcript, AI output, token or e-mail body appears in logs;
- extensibility: the AI provider is a plug-in at the `AIProvider` port, the tests run against `ScriptedProvider`, and the Directory and Chat resolvers are ports too.

### Guarantees that external behaviour makes impossible

1. **Exactly-once e-mail.** Gmail `messages.send` has no idempotency key. A crash between Gmail accepting the message and the DB commit leaves the outcome unknown. ORCA chooses at-most-once (SENDING plus operator review). Covered by the strict xfail.
2. **Exactly-once Chat across a lost `requestId` record.** Chat de-duplication works only if the same `requestId` is reused, and the reuse window is undocumented.
3. **Transcript availability or completeness.** Bot-invitee access to Meet transcripts is unverified (ARCHITECTURE §2). Transcripts may never be generated or may arrive late, and entries expire after 30 days. Pub/Sub and Workspace Events can lose, reorder or delay deliveries, so polling is the backstop and timing guarantees can only be best effort.
4. **AI determinism and accuracy.** Grounding checks remove or flag unverifiable content but cannot prove the summary is correct. Provider latency and cost are bounded by timeouts and budgets, not guaranteed.
5. **Revocation latency.** Directory or SSO changes propagate on Google's schedule. An e-mail that was already delivered cannot be recalled.
6. **Rate limits.** Retry-After is honoured, but throughput under shared Google quotas cannot be guaranteed.
7. **Simulator fidelity.** Everything above was verified against a documentation-based simulator. A live-tenant pilot is still required (see `docs/TESTING.md` §7).
