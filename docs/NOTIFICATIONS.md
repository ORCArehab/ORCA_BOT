# Notifications (Gmail, Google Chat, organizer notices)

Owner: Agent 5. Setup of the Google side: [`docs/_sections/chat_gmail_setup.md`](_sections/chat_gmail_setup.md).

## Modules

| Path | Purpose |
|---|---|
| `app/integrations/gmail/` | `GmailSender` (EmailSender), MIME builder, internal-domain guard |
| `app/integrations/google_chat/` | `GoogleChatSender` (ChatSender), `AdcChatAppCredentials` (chat.bot), member email resolvers |
| `app/notifications/sanitize.py` | Neutralizes untrusted AI text (controls, bidi, length, URL defanging, Chat markup) |
| `app/notifications/rendering.py` + `templates/` | Recap email (HTML+text), Chat card/text, organizer notices. **Branding is placeholder** (`BRAND`) |
| `app/notifications/recipients.py` | Candidate building (trusted data only) + layered authorization |
| `app/notifications/distribution.py` | `SummaryDistributionService` (SummaryDistributor) |
| `app/notifications/organizer.py` | `OrganizerNoticeService` (OrganizerNotifier) |
| `app/notifications/preview.py` | `NotificationPreviewer.preview(summary_id, viewer_email=…)`. Renders only, never sends |
| `app/notifications/mock.py` | `MockEmailSender`, `MockChatSender` (record, scriptable failures) |
| `app/notifications/factory.py` | `build_notifications(...) -> NotificationBundle` |
| `app/notifications/chat_commands.py` | Future conversational interface (registry + intent parsing; Phase 1 replies "not yet available") |
| `app/api/routes/chat_app.py` | `POST /chat/events` |

## Recap content

Subject (exact): `ORCA AI | Meeting Recap — {Meeting Title} — {Date}`. The date is formatted
like `Dec 16, 2026` in the meeting timezone (default `America/Los_Angeles`). The title comes
from the calendar (trusted), never from the AI.

Body sections, in order: 1 Meeting information · 2 Executive summary · 3 Key discussion
points · 4 Confirmed decisions (inferred ones flagged; "raised but not confirmed" listed
separately) · 5 Action items table · 6 Assigned individuals · 7 Deadlines · 8 Outstanding
questions (+ AI uncertainties) · 9 Follow-up recommendations · 10 Transcript link (only if
**this recipient** passes `check_meeting_access(VIEW_TRANSCRIPT)` and the link is a
`docs.google.com`/`drive.google.com` URL). Footer: AI-generated disclaimer ("review before
relying") and confidentiality notice.

Each email recipient gets an individual message (one delivery row each). Chat gets a short
summary: executive summary, up to 5 decisions, action-item count, and a "full recap" link to
`{ORCA_PUBLIC_BASE_URL}/api/v1/meetings/{id}/summary`. That link is a **placeholder** for the
Employee Portal; the API enforces per-meeting authorization. Chat never includes the
transcript link.

### Untrusted AI output

Every AI string goes through `sanitize.clean_text`: NFKC normalization, control/format
characters removed (bidi overrides, zero-width), whitespace collapsed, per-field length caps
(lists ≤ 50 items), and URL schemes/`www.` defanged (`https[:]//`, `www[.]`). Then Jinja2
autoescapes it (HTML) or `html.escape` (Chat card widgets). In Chat text, `<`/`>` are
replaced so `<users/all>` mentions and `<url|label>` links are impossible. The only links in
any message are application-built (recap URL, authorized transcript URL). AI-provided
`assignee_email` is displayed as text and **never** used as a recipient.

## Recipient authorization (`RecipientPlanner`)

1. Candidates come only from trusted data: the organizer (calendar). If
   `ORCA_RECIPIENT_POLICY=ORGANIZER_AND_INTERNAL_ATTENDEES`, also internal, non-declined,
   non-resource attendees (not the bot). Chat spaces come only from `ORCA_CHAT_SPACE_ALLOWLIST`.
2. `MeetingPolicy.authorize_recipients` (A6). Missing decision ⇒ deny.
3. Local defence in depth: internal domain, and the space must be in the settings
   allowlist. The PILOT recipient allowlist is **not** re-implemented here. Per lead decision
   F5, `authorize_recipients` is the single authority, including its fallback to
   `pilot_organizer_allowlist` when the recipient allowlist is empty. The Gmail adapter still
   enforces the internal domain right before send.
4. Chat: sensitivity must be STANDARD. `list_member_emails` must succeed. Every human member
   must be an already-authorized (policy-approved) email recipient, or the bot, so the pilot
   rules apply to members too. A department space is therefore never used just because one
   participant is in it. Members in state **JOINED and INVITED** are checked; only
   `NOT_A_MEMBER` is ignored (finding M4). Unverifiable membership, including an invited
   member without a resolvable email, ⇒ deny. A transient error ⇒ *deferred*
   (distribution reports incomplete and the job retries).

**Allowlisted spaces must be restricted spaces** (not discoverable or joinable by the org),
with admin- or owner-managed membership. Space history means later joiners see earlier
recaps, and app auth cannot list pending invitations. The membership check is a snapshot
per distribution pass, so these operational controls are required. See
`_sections/chat_gmail_setup.md` §3.5.

Every denial is audited as `RECIPIENT_DENIED` (target, channel, reason; no content). The
factory also late-binds `chat.list_member_emails` into A6's
`DefaultMeetingPolicy.attach_space_member_resolver`, so the policy layer verifies membership
too.

## Delivery state machine (per recipient)

```
get_or_create ─► final (SENT/SUPPRESSED/ABANDONED)? ─► skip
              └► gate suppressed? ─► mark_suppressed + DELIVERY_SUPPRESSED audit
              └► claim_for_send (CAS PENDING|FAILED(due) → SENDING, attempts+1) ─► commit
                 send (outside transaction)
                   ok         ─► mark_sent + DELIVERY_SENT
                   retryable  ─► mark_failed(next_attempt_at = now + min(base·2^(n-1), max), ≥ Retry-After)
                   permanent / attempts ≥ max ─► mark_failed(None) = ABANDONED + DELIVERY_FAILED
```

* `distribute(summary_id)` returns True only when every row is final and no space was
  deferred. The DISTRIBUTE_SUMMARY job retries until then.
* Duplicates are impossible: SENT rows are never re-claimed, and a SENDING row is not resent.
  For Chat, the deterministic `requestId` makes even a crash-resend idempotent. For Gmail,
  stuck SENDING rows need operator review (ARCHITECTURE §6).
* Partial failure: e.g. email SENT and chat FAILED. The retry only touches the chat row.
* Recipients authorized on an earlier pass but no longer authorized get their open rows
  finalized as SUPPRESSED ("recipient no longer authorized").
* Summary status: APPROVED is required. PENDING_REVIEW is allowed only when neither
  `capabilities.require_approval` nor `ORCA_REQUIRE_MANUAL_APPROVAL` is set. DRAFT and REJECTED
  raise `PolicyDenied`.
* Defaults: `max_attempts = ORCA_JOB_MAX_ATTEMPTS`, backoff from `ORCA_JOB_BACKOFF_*`.

## Mode gates (any one suppresses; rows become SUPPRESSED, preview still available)

| Condition | Reason recorded |
|---|---|
| `capabilities.external_delivery` False (MOCK, READ_ONLY, PREVIEW) | `mode X does not allow external delivery` |
| `ORCA_DELIVERY_ENABLED=false` (default) | `delivery disabled` |
| `ORCA_DRY_RUN=true` | `dry run` |
| `ORCA_EMAIL_ENABLED=false` / `ORCA_CHAT_ENABLED=false` | channel disabled |

SUPPRESSED is final. Re-enabling delivery does not retro-send already suppressed recaps
(deliberate). An operator can re-run distribution only after resetting the rows.

## Organizer notices

`notify_organizer(instance_id, kind)` with kind in `NO_TRANSCRIPT` (explains how to turn on
transcription in Meet/Calendar), `TRANSCRIPT_ACCESS_DENIED`, `PROCESSING_FAILED`. Email only,
organizer only (`recipient_policy` is ignored), same policy decisions (incl. pilot) and mode gates, and
idempotent per (instance, kind). A retryable failure raises `DeliveryError` so the caller's
job retries. After max attempts the row is ABANDONED and audited.

## Adapters, errors, retries

| Status | Gmail | Chat |
|---|---|---|
| 429, or 403 with reason rateLimitExceeded / userRateLimitExceeded / dailyLimitExceeded / quotaExceeded | retried in-process (≤ 2) honouring Retry-After, then retryable `RateLimited` | retried (≤ 3), then `RateLimited` |
| 5xx / timeout | **not** resent in-process (may have been accepted): retryable `DeliveryError` | retried in-process (requestId ⇒ idempotent) |
| connect error | retried | retried |
| 401 | retryable `DeliveryError`; cached token invalidated | retryable `DeliveryError` |
| other 4xx | `PermanentDeliveryError` | `PermanentDeliveryError` |

Both real adapters also refuse to send (`ModeViolation`, no HTTP call) unless
`capabilities.external_delivery` and `ORCA_DELIVERY_ENABLED` are both true. This is defence in
depth beneath the distributor's mode gates.

Error messages carry only the HTTP status and Google `status`/`reason` codes, never response
bodies. Logs carry counts, ids and error codes only. Email bodies, summary text and tokens are
never logged.

## Preview

`NotificationPreviewer(settings, capabilities=…, uow_factory=…, policy=…, chat=…)`.
`await previewer.preview(summary_id, viewer_email=principal.email)` returns subject, HTML,
text, Chat text/card and the planned recipients (allowed/denied + reason). It sends nothing,
writes no rows or audit, and shows the transcript link only if the viewer may see the
transcript. `.as_dict()` is JSON-ready for the review API (A1).

## Future conversational interface

`chat_commands.py`: an `Intent` enum, `parse_intent` (deterministic keyword parsing:
action items / summarize / decisions, plus period yesterday/today/this week/last week), a
`ChatCommand` protocol and `ChatCommandRegistry`. Phase 2 handlers must authorize **per
asking user** via `check_meeting_access` and answer in DMs only. Phase 1 registers
`NotYetAvailableCommand` for every intent.

## Status

| Item | Status |
|---|---|
| Gmail send, MIME, headers, internal-only guard, error mapping | Implemented · Tested with mocks · Requires live verification (bot scope grant, display name) |
| Chat post (requestId, thread, cardsV2), members.list pagination, fail-closed membership | Implemented · Tested with mocks · Requires live verification (ADC chat.bot token, `email` presence with app auth) |
| Directory member resolver | Implemented · Tested with mocks · **Not enabled in Phase 1** (lead decision). Opt-in needs bot scope `admin.directory.user.readonly` + admin approval. Without it, spaces whose members lack `email` fail closed |
| Templates, escaping, subject, sections, transcript gating | Implemented · Tested |
| Distribution, dedupe, partial failure, retries/ABANDONED, mode gates, policy layering | Implemented · Tested with in-memory UoW (+ compatibility test with A6 `DefaultMeetingPolicy`) |
| Organizer notices | Implemented · Tested |
| `/chat/events` | Implemented · Tested with a fake verifier · Requires live verification (token audience) |
| Branding (colours, logo) | **Placeholder**: replace `BRAND` in `rendering.py` with approved assets |

Tests: `.venv/bin/python -m pytest tests/unit/notifications`.
