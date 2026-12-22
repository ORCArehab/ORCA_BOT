# ORCA AI — Google Workspace setup

> Owner: Agent 2 (Workspace). Audience: Workspace super admin + GCP project owner.
> Facts verified against Google documentation in Dec 2026 (links inline). Menu labels in the
> Admin console change occasionally — confirm in your console.
>
> Status legend for every item:
> **[Implemented]** code exists · **[Tested with mocks]** covered by `tests/unit/workspace`
> (respx/fakes, no network) · **[Requires live verification]** must be confirmed in the real
> tenant before PILOT (collected in §12).

GCP project, Cloud Run, Cloud SQL, Cloud Tasks and Scheduler infrastructure are covered in
`docs/GOOGLE_CLOUD_SETUP.md` (Agent 7). This document covers the Workspace side and the
Google APIs used by `app/integrations/`.

---

## 1. Bot account `orcabot@orcarehab.com`

1. **Create the user** (Admin console → Directory → Users → Add new user). Name "ORCA AI".
   Use a long random password stored in the IT password vault; enforce 2-Step Verification
   with a hardware key/vault-held TOTP held by IT. **[Requires live verification]**
2. **License**: assign a Workspace edition that includes Calendar, Meet, Docs and Gmail, and
   in which **Meet transcripts** are available: Business Standard, Business Plus, Enterprise
   Standard/Plus or Education Plus
   ([Admin Help](https://knowledge.workspace.google.com/admin/meet/turn-meeting-transcription-on-or-off)).
   The bot itself never transcribes, but it must be in an OU where Calendar/Meet/Docs are
   on. **[Requires live verification]**
3. **Org unit**: put the bot in a dedicated OU (e.g. `/Service Accounts/ORCA AI`) so policy
   can be tuned without affecting employees (e.g. disable Drive sharing outside the domain,
   disable YouTube, etc.).
4. **Calendar settings** (sign in as the bot → Calendar → Settings → General → Event
   settings → *Add invitations to my calendar*): choose **From everyone** or **Only if the
   sender is known** (internal senders are known). Invitations must land on the bot calendar
   for `events.list` to see them. **[Requires live verification]**
5. Do **not** enable auto-accept on the calendar: ORCA accepts only after policy checks
   (`CalendarClient.respond`, mode-gated). **[Implemented] [Tested with mocks]**

## 2. Enable Google APIs (GCP project hosting ORCA AI)

```bash
gcloud services enable \
  calendar-json.googleapis.com meet.googleapis.com workspaceevents.googleapis.com \
  docs.googleapis.com drive.googleapis.com gmail.googleapis.com chat.googleapis.com \
  pubsub.googleapis.com secretmanager.googleapis.com --project=PROJECT_ID
```

Drive API is enabled only because the Docs/Meet consoles reference it; ORCA does **not**
request a Drive scope (see `docs/OAUTH_SCOPES.md`).

## 3. OAuth consent screen (Google Auth Platform)

Cloud console → Google Auth Platform → Branding / Audience / Data access:

* **User type: Internal** (only `orcarehab.com` accounts can authorize; no Google app
  verification needed for sensitive scopes).
* App name "ORCA AI", support email = IT group, developer contact = IT group.
* Data access: add exactly the scopes in `docs/OAUTH_SCOPES.md` → "Scopes requested".

## 4. OAuth client + one-time bot authorization **[Implemented] [Tested with mocks]**

1. Google Auth Platform → Clients → Create client → **Application type: Desktop app**, name
   `orca-ai-bot-authorizer`. Download the JSON (`client_secret_*.json`, key `installed`).
   Keep it out of the repository.
2. On an admin workstation (not Cloud Run):

   ```bash
   .venv/bin/python scripts/authorize_bot.py \
     --client-secrets ~/Downloads/client_secret_XXXX.json \
     | gcloud secrets versions add orca-ai-bot-oauth --data-file=- --project=PROJECT_ID
   ```

   * Loopback redirect `http://127.0.0.1:<ephemeral port>`, PKCE S256, `access_type=offline`,
     `prompt=consent`, `login_hint=orcabot@orcarehab.com`.
   * The browser opens; **sign in as the bot** and approve.
   * The script verifies the ID token (`email == orcabot@orcarehab.com`, `email_verified`,
     `hd == orcarehab.com`, audience = client id) and that every scope was granted; otherwise
     it exits non-zero and outputs nothing.
   * The secret JSON goes **only to stdout** and only when stdout is a pipe (or
     `--print-to-terminal`); nothing is written to disk. Alternative explicit opt-in:
     `--write-secret-manager projects/PROJECT_ID/secrets/orca-ai-bot-oauth` (uses your ADC).
3. Create the secret first if needed (once):
   `gcloud secrets create orca-ai-bot-oauth --replication-policy=automatic --project=PROJECT_ID`
4. Grant the Cloud Run runtime SA `roles/secretmanager.secretAccessor` on the secret, and
   `roles/secretmanager.secretVersionAdder` **only if** you want refresh-token rotation to be
   persisted automatically (Google rarely rotates; `BotCredentialsProvider` handles it).
5. Configure `ORCA_GOOGLE_OAUTH_SECRET_NAME=projects/PROJECT_ID/secrets/orca-ai-bot-oauth/versions/latest`.

Secret JSON format (consumed by `BotCredentialsProvider`):
`{"client_id","client_secret","refresh_token","token_uri","bot_email","scopes"}`.

**Re-authorization**: if the token is revoked (password reset of the bot with "sign out of
all sessions", admin revocation, scope change) every Google call fails with
`CredentialsExpired` (`invalid_grant`). Re-run step 2; disable older secret versions.

## 5. Calendar push channel **[Implemented] [Tested with mocks]**

* Endpoint: `POST https://<service-url>/webhooks/calendar` (public HTTPS, valid certificate).
* Channel token: random ≥ 32 bytes in secret `orca-ai-calendar-channel-token`
  (`ORCA_CALENDAR_CHANNEL_TOKEN_SECRET_NAME`); compared in constant time by the A6 verifier.
* Creation/renewal is done by the backend (`CalendarClient.watch` with
  `ttl=ORCA_CALENDAR_WATCH_TTL_SECONDS`, default 6 days; Calendar channels **do not renew
  automatically** — the `renew-subscriptions` scheduler job re-creates them and calls
  `channels.stop` on the old one). Watch creation is refused in READ_ONLY/PREVIEW
  (`modify_calendar=false` → `ModeViolation`); in those modes the scheduled
  `calendar-sync:sched:*` job is the only sync trigger.
* Handler behaviour: verify token → look up channel id in `workspace_subscriptions`
  (`kind=CALENDAR_WATCH`, active, resource id matches) → monotonic `X-Goog-Message-Number`
  replay guard → ignore `X-Goog-Resource-State: sync` → enqueue `CALENDAR_SYNC`
  (`calendar-sync:push:{channel}:{n}`) → 204.
* Whether Google still requires domain verification for the webhook host:
  **[Requires live verification]** (current Calendar push guide does not list it).

## 6. Meet transcription (organizer-side; ORCA cannot turn it on)

* Admin console → Menu → Apps → Google Workspace → Google Meet → **Meet video settings** →
  **Meeting transcripts**: allow transcripts for the OUs of employees who organize meetings
  ([Admin Help](https://knowledge.workspace.google.com/admin/meet/turn-meeting-transcription-on-or-off)).
* Optional org default: Meet video settings → **Automatic transcription** → *Meetings are
  transcribed by default* (applies to new meetings only; not to recurring meetings created
  before the change; starts when host/co-host joins)
  ([Admin Help](https://knowledge.workspace.google.com/admin/meet/choose-automatic-meeting-artifact-settings-for-your-organization)).
* Organizer how-to (per event): Calendar event → *Video call options* (gear) → *Meeting
  records* → **Transcribe the meeting**. Or in the call: Activities → Transcripts → Start.
  If *Host management* is on, only host/co-hosts can start transcripts
  ([Meet Help](https://support.google.com/meet/answer/12849897)).
* **Inviting the bot does NOT enable transcription.** If no transcript appears within
  `ORCA_TRANSCRIPT_WAIT_MAX_HOURS`, the instance ends `SKIPPED/NO_TRANSCRIPT` and the
  organizer gets a controlled notice (Agent 5).
* Where the transcript goes: organizer's Drive ("Google Meet" folder); linked on the
  Calendar event if the meeting happens at the scheduled time; all invitees in the host org
  can open it unless there are > 200 invitees; **each start of Transcripts creates a separate
  file/transcript resource** (ORCA currently uses one — see limitations in
  `docs/agent_reports/AGENT_2.md`).
* Meet REST transcript entries are deleted **30 days after the conference**; ORCA must
  process within that window (Docs fallback after that, if still shared).

## 7. Workspace Events (Meet) + Pub/Sub **[Implemented] [Tested with mocks]**

1. Topic: `gcloud pubsub topics create orca-ai-workspace-events --project=PROJECT_ID`
2. Allow Meet to publish:

   ```bash
   gcloud pubsub topics add-iam-policy-binding orca-ai-workspace-events \
     --member=serviceAccount:meet-api-event-push@system.gserviceaccount.com \
     --role=roles/pubsub.publisher --project=PROJECT_ID
   ```
3. Push subscription to Cloud Run with OIDC:

   ```bash
   gcloud pubsub subscriptions create orca-ai-workspace-events-push \
     --topic=orca-ai-workspace-events \
     --push-endpoint=https://SERVICE_URL/webhooks/workspace-events \
     --push-auth-service-account=orca-pubsub-push@PROJECT_ID.iam.gserviceaccount.com \
     --push-auth-token-audience=AUDIENCE --ack-deadline=30 \
     --dead-letter-topic=orca-ai-workspace-events-dlq --max-delivery-attempts=10 \
     --project=PROJECT_ID
   ```
   Set `ORCA_PUBSUB_PUSH_SERVICE_ACCOUNT` to that SA email and `ORCA_PUSH_AUTH_AUDIENCE` to
   `AUDIENCE`; set `ORCA_WORKSPACE_EVENTS_TOPIC=projects/PROJECT_ID/topics/orca-ai-workspace-events`.
4. Per-meeting subscriptions are created by the backend (`ENSURE_MEET_SUBSCRIPTION`):
   target `//meet.googleapis.com/spaces/{space}`, event types
   `google.workspace.meet.conference.v2.started` and
   `google.workspace.meet.transcript.v2.fileGenerated` (the only two delivered to Calendar
   invitees), `payloadOptions.includeResource=false`. `409 ALREADY_EXISTS` → the existing
   subscription is looked up. Renewal = `PATCH ?updateMask=ttl {"ttl":"0s"}` (max expiry).
5. Delivery format: Pub/Sub message attributes `ce-id`, `ce-type`, `ce-source`
   (subscription), `ce-subject` (`//meet.googleapis.com/spaces/S`), `ce-time`,
   `ce-specversion`, `ce-datacontenttype`; `data` = base64 JSON containing only the resource
   name (`{"conferenceRecord":{"name":...}}` / `{"transcript":{"name":...}}`)
   ([Workspace Events structure](https://developers.google.com/workspace/events/guides#structure),
   [Meet events](https://developers.google.com/workspace/events/guides/events-meet)).
6. Webhook replies: auth failure → 401 (+ `WEBHOOK_REJECTED` audit); not a Pub/Sub envelope →
   400; authenticated but unusable CloudEvent → audited and **ACKed 204** (no infinite
   redelivery); success → 204 after enqueueing `HANDLE_MEET_EVENT` (`meet-event:{ce-id}`).
7. Invitee subscription support and delivery: **[Requires live verification]**.

## 8. Required admin permissions

| Task | Role |
|---|---|
| Create bot user, assign license, OU | Workspace Super Admin or User Management Admin + License Admin |
| Meet transcript / automatic transcription settings | Google Meet administrator privilege |
| OAuth consent screen + OAuth client | GCP `roles/oauthconfig.editor` (or Owner) on the project |
| Enable APIs | `roles/serviceusage.serviceUsageAdmin` |
| Secret creation / version add | `roles/secretmanager.admin` (setup), runtime SA: `secretAccessor` |
| Pub/Sub topic + IAM | `roles/pubsub.admin` |
| Signing in as the bot for consent | IT staff holding the bot credentials (two-person rule recommended) |

## 9. Operating modes vs Google side effects **[Implemented] [Tested with mocks]**

| Mode | Google calls | RSVP / watch channels | Subscriptions |
|---|---|---|---|
| MOCK | none (`MockWorkspace`) | simulated | simulated |
| READ_ONLY / PREVIEW | real (read) | **refused** (`ModeViolation`) | allowed |
| PILOT / PRODUCTION | real | allowed | allowed |

The adapters enforce this themselves (defence in depth) in addition to the orchestration layer.

## 10. Logging and data handling **[Implemented]**

* Adapters never log request/response bodies, tokens, transcript text, or query strings.
* **httpx logs full request URLs at INFO** (including `syncToken`/`pageToken`): the
  application logging config must set the `httpx`/`httpcore` loggers to WARNING (Agent 1).

## 11. Chat app and Gmail setup

<!-- BEGIN merged from docs/_sections/chat_gmail_setup.md (Agent 5) -->
# Gmail and Google Chat setup (ORCA AI)

> Owner: Agent 5 (notifications). Facts checked against developers.google.com on 2026-12-16.
> Status legend: **[Implemented]** code exists · **[Tested with mocks]** covered by
> `tests/unit/notifications` with respx/in-memory fakes · **[Requires live verification]**
> must be confirmed in the orcarehab.com tenant before the pilot.

## 1. Two separate identities

| | Workspace **user** `orcabot@orcarehab.com` | Google Chat **app** "ORCA AI" |
|---|---|---|
| What it is | A licensed Workspace user with a mailbox and calendar | A Chat app configured in the GCP project's Chat API settings |
| Auth | User OAuth (refresh token in Secret Manager, A2 `BotCredentialsProvider`) | *App authentication*: service account access token, scope `https://www.googleapis.com/auth/chat.bot` (ADC on Cloud Run) |
| Used for | Calendar, Meet, Docs reads (A2) and **sending email** (`gmail.send`) | **Posting to Chat spaces** and listing space members |
| Never used for | Chat posting | Email, calendar, transcripts |

The two never share credentials. `GmailSender` only receives the bot-user token provider;
`GoogleChatSender` only receives the Chat-app token source (`AdcChatAppCredentials`).

## 2. Gmail (bot user)

1. **Gmail API enabled** in the GCP project (`gmail.googleapis.com`). [Requires live verification]
2. **Scope** `https://www.googleapis.com/auth/gmail.send` is in A2's `BOT_SCOPES`
   (`app/integrations/google_auth/scopes.py`) and is granted once by running
   `scripts/authorize_bot.py` as orcabot@. `gmail.send` is sufficient for
   `users.messages.send`; no read access to the mailbox is requested. [Implemented]
3. **Display name.** The app sets `From: ORCA AI <orcabot@orcarehab.com>` (from
   `ORCA_BOT_DISPLAY_NAME` / `ORCA_BOT_EMAIL`). Sending from the user's primary address needs
   no "Send mail as" configuration. Also set the user's name to "ORCA AI" in the Admin console
   so directory lookups and replies show the same name. A **Send-as alias** is only needed if
   a different From address is wanted; it must then be added and verified under Gmail
   Settings → Accounts → "Send mail as". [Requires live verification]
4. **Call.** `POST https://gmail.googleapis.com/gmail/v1/users/me/messages/send`, body
   `{"raw": "<base64url RFC 2822 message>"}`; response is a Message (`id`, `threadId`, …).
   [Implemented][Tested with mocks]
5. **Message format.** `multipart/alternative` (text/plain then text/html, UTF-8), subject RFC
   2047-encoded (the em-dash is non-ASCII), `Auto-Submitted: auto-generated` (suppresses
   vacation auto-replies), `X-ORCA-Idempotency-Key: <delivery key>`. [Tested with mocks]
6. **Adapter-level mode gate.** `GmailSender` and `GoogleChatSender` raise `ModeViolation`
   and make no HTTP call unless `capabilities.external_delivery` **and**
   `ORCA_DELIVERY_ENABLED` are true. This sits on top of the distributor's suppression.
   [Tested with mocks]
7. **Internal-only.** Right before the HTTP call, every To/Reply-To address must have an
   exact domain match with `ORCA_ORG_DOMAIN` / `ORCA_INTERNAL_DOMAINS`, otherwise
   `PermanentDeliveryError` and no request. [Tested with mocks] Recommended extra guard
   (Admin console, optional): a Gmail compliance rule restricting orcabot@ to internal
   recipients. [Requires live verification]
8. **Limits.** Workspace sending limits apply to orcabot@ (about 2,000 messages/user/day;
   see Google's "Gmail sending limits in Google Workspace"). Phase 1 volumes are far below.

## 3. Google Chat app

### 3.1 Cloud project

1. Enable the **Google Chat API** (`chat.googleapis.com`) in the same project that runs
   Cloud Run. The OAuth consent screen must be configured (Internal). [Requires live verification]
2. App authentication uses the **Cloud Run runtime service account** through ADC with scope
   `chat.bot`. No IAM role and no admin approval is needed for `chat.bot`. Do not create
   service account keys. The app can only post into spaces it has been added to.
   [Implemented][Requires live verification: that the metadata server issues `chat.bot`-scoped
   tokens for the runtime SA. Fallback: impersonate a dedicated SA via IAM Credentials.]

### 3.2 Chat API → Configuration page

| Field | Value |
|---|---|
| Build this Chat app as a Google Workspace add-on | **Unchecked** (see note) |
| App name | `ORCA AI` (≤ 25 characters) |
| Avatar URL | HTTPS URL of a square PNG/JPEG, ≥ 256×256, hosted on an approved domain. **PLACEHOLDER — use the approved ORCA asset.** |
| Description | `Meeting recaps for ORCA Rehab` (≤ 40 characters) |
| Interactive features | Enabled |
| Functionality | "Join spaces and group conversations" — enabled (required to post in spaces). "Support App Home" — off in Phase 1 |
| Connection settings | **HTTP endpoint URL** = `https://<cloud-run-host>/chat/events` |
| Triggers | Use the same HTTP endpoint for Added to space, Message, Removed from space |
| Authentication audience | **HTTP endpoint URL** (default; verifier expects `ORCA_PUBLIC_BASE_URL + /chat/events`) — or **Project number**, then set `ORCA_CHAT_APP_PROJECT_NUMBER` |
| Visibility | "Make this Chat app available to specific people and groups in orcarehab.com" → the pilot Google Group only |
| Logs | "Log errors to Logging" on |

Note on the add-on checkbox: apps built as Workspace add-ons (the default for new apps since
mid-2025) send tokens whose email is
`service-<PROJECT_NUMBER>@gcp-sa-gsuiteaddons.iam.gserviceaccount.com` and use a different event
envelope. `/chat/events` parses both envelopes, but A6's verifier currently accepts only
`chat@system.gserviceaccount.com`, so configure a **non-add-on** app (or ask A6 to extend the
verifier first). [Requires live verification]

### 3.3 Admin console

* Apps → Google Workspace → Google Chat → **Chat apps**: allow users to install Chat apps (or
  allowlist ORCA AI only, if the tenant uses a Chat-apps allowlist).
  [Requires live verification — exact menu labels vary by edition]

### 3.4 Adding the app to a space and allowlisting it

1. In Google Chat, open the space → space name → **Apps & integrations** → **Add apps** →
   "ORCA AI". (In a DM: search "ORCA AI" under "New chat" → Apps.)
2. The space's resource name is `spaces/<ID>`; `<ID>` is the last path segment of the space
   URL (`https://mail.google.com/chat/u/0/#chat/space/<ID>`).
3. Add `spaces/<ID>` to `ORCA_CHAT_SPACE_ALLOWLIST` (comma-separated). Spaces that are not
   allowlisted are never posted to.
4. Even when allowlisted, a recap is posted only if **every human member** of the space is an
   authorized recipient of that meeting. Under the default `ORGANIZER_ONLY` policy that means
   in practice a DM or a space whose only human member is the organizer. HR/CLINICAL/
   CONFIDENTIAL meetings never go to Chat.

### 3.5 Requirements for allowlisted spaces (security-critical)

The membership check is a point-in-time snapshot taken at every distribution pass. Anyone
who joins later can read the space history, and the Chat app cannot see pending invitations.
So a space may be added to `ORCA_CHAT_SPACE_ALLOWLIST` **only if**:

* it is a **restricted** space: not discoverable, not open to the whole organization
  (Space settings → Access: "Restricted"; no audience or "anyone in orcarehab.com can find
  and join");
* membership is managed by the space owner or an admin, and adding people is limited to
  managers;
* the owner accepts that **history is on**: new members will see earlier recaps. Prefer a
  1:1 DM with ORCA AI, or a small dedicated space per team or meeting series. Never use
  department-wide or announcement spaces;
* it is reviewed when membership changes. Remove it from the allowlist if it becomes open.

[Requires live verification / operational control — the app cannot enforce space access
settings]

### 3.6 Member listing (security-critical)

`GET https://chat.googleapis.com/v1/spaces/{id}/members?filter=member.type = "HUMAN"&pageSize=1000&showGroups=true`
(paginated by `nextPageToken`). With app authentication:

* Chat-app memberships (including ORCA AI's own) are excluded. `showInvited` is unavailable
  with app auth, so pending invitations **may not be listed at all**.
* Every listed membership except `NOT_A_MEMBER` is authorization-checked: **JOINED and
  INVITED**, because an invitee sees the message once they join (security finding M4). An
  invited member whose email cannot be resolved makes the space unverifiable, so it is
  denied.
* `member.name` is `users/{id}`. That id is the same as the Admin SDK Directory / People API
  id. `displayName` is populated. Google documents `email` as populated for
  **user-authenticated** calls; it does **not** promise `email` for app authentication.
* **Phase 1 behaviour (lead decision, least privilege):** the adapter uses `member.email`
  when the Chat API returns it. There is **no** Directory lookup. A space with any human
  member whose email is not in the response (or any Google Group member, or more than 5,000
  members) raises `MembershipUnverifiable`, so the space is **denied and audited**
  (`RECIPIENT_DENIED`). Recaps still go to authorized individuals by email.
* **Opt-in path (later, if Chat spaces are needed and `email` is not returned):**
  1. Add the bot scope `https://www.googleapis.com/auth/admin.directory.user.readonly`
     (A2 `BOT_SCOPES` + `docs/OAUTH_SCOPES.md`).
  2. Get Workspace admin approval, re-run `scripts/authorize_bot.py`, and enable the Admin
     SDK API.
  3. Pass `member_email_resolver=DirectoryMemberEmailResolver(http, google_credentials)` to
     `build_notifications`.

  The resolver calls `users.get?viewType=domain_public`. It caches only definitive results
  (200, 404). 429, rate-limit 403, 5xx, 401 and transport errors raise a retryable
  `DeliveryError`; they are never cached, and the space is skipped only for that run.
* [Implemented][Tested with mocks][Requires live verification: whether `email` is returned
  with app auth in this tenant — this decides whether Chat spaces work at all in Phase 1]

### 3.7 Posting

`POST https://chat.googleapis.com/v1/spaces/{id}/messages?requestId=<uuid>&messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD`
with body `{"text": …, "cardsV2": [...], "thread": {"threadKey": "orca-recap-<instance>"}}`.
`requestId` is a UUIDv5 of the delivery idempotency key. Repeating it returns the original
message and does not create a duplicate, so 5xx and timeouts are retried safely. The
deprecated `threadKey` query parameter is not used. Messages over 32,000 bytes are refused
locally. [Implemented][Tested with mocks]

### 3.8 Interaction endpoint `/chat/events`

Every request's `Authorization: Bearer` token is verified by A6
(`request_verifier.verify_chat_request`) before the body is read. Failure returns 401.
Phase 1 handles ADDED_TO_SPACE (welcome text), MESSAGE/APP_COMMAND ("not yet available" /
help) and REMOVED_FROM_SPACE (`{}`), and never reads organization data. The body limit is
256 KiB. [Implemented][Tested with mocks]
<!-- END merged section -->

## 12. Live verification checklist (run in PILOT tenant with synthetic meetings)

Use meetings titled "ORCA synthetic test …" with the **shared** extended property
`orca_synthetic=true` and synthetic content only.

| # | Check | How | Expected / fallback |
|---|---|---|---|
| 1 | Invitations reach the bot calendar | Invite the bot from an employee account | Event visible via `events.list` |
| 2 | RSVP patch keeps other attendees intact | PILOT: accept; inspect event as organizer | Only bot status changes; no emails sent |
| 3 | `spaces.get` by meeting code as invitee | Run `CALENDAR_SYNC` + `ENSURE_MEET_SUBSCRIPTION` | `spaces/…` returned |
| 4 | Invitee subscription create + delivery | Join meeting with organizer, start transcript | `conference.v2.started` and `transcript.v2.fileGenerated` arrive at the webhook |
| 5 | **Invitee (never joined) can list transcripts / entries** | After meeting, `CHECK_TRANSCRIPT` | Success, or 403 → Docs fallback used |
| 6 | `conferenceRecords.list` filtered by space for invitee | as above | Record in window found |
| 7 | Docs fallback | Deny/skip Meet path; read attached Doc | Segments parsed; speakers correct |
| 8 | Transcript Doc format matches parser | Compare a real Doc with `google_docs/parser.py` | Adjust parser if not |
| 9 | Recurring meeting isolation | Two occurrences, transcript only in one | Other occurrence → NO_TRANSCRIPT |
| 10 | Calendar push + renewal | Wait > TTL in staging with short TTL | Channel renewed, old stopped |
| 11 | Webhook domain verification requirement | Create watch on staging URL | Accepted without Search Console verification |
| 12 | Refresh token survives ≥ 8 days | Leave PILOT running | No `invalid_grant` |
