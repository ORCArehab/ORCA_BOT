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
