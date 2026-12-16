# ORCA AI — OAuth scopes

> Owner: Agent 2 (Workspace). Source of truth in code: `app/integrations/google_auth/scopes.py`
> (`BOT_SCOPES`), used by `scripts/authorize_bot.py`. Sensitivity classes follow Google's
> OAuth scope categories (non-sensitive / sensitive / restricted) as listed in the Google API
> scope reference at the time of writing (Dec 2026). **Re-check the classes in the Cloud
> console "Data access" page when configuring the consent screen.**

## Identities

| Identity | What it is | How it authenticates | Used for |
|---|---|---|---|
| **Bot user** `orcabot@orcarehab.com` | A real, licensed Workspace user that employees invite to meetings | User OAuth (installed-app flow, one-time consent by an admin signing in as the bot) → refresh token in Secret Manager → `BotCredentialsProvider` | Calendar, Meet REST, Workspace Events, Docs, Gmail send |
| **Chat app** | Google Chat app configured in the GCP project | Chat app service account (`chat.bot` scope, app authentication — no user consent) | Posting summary cards to allowlisted Chat spaces (Agent 5) |
| **Cloud Run runtime SA** | Service identity of the service | Workload identity (metadata server) | Secret Manager, Cloud Tasks, Cloud SQL. Not a Workspace identity. |

**Domain-wide delegation is NOT used.** No service account can impersonate users.

## Scopes requested for the bot user

| Scope | Class | Why | Used by |
|---|---|---|---|
| `openid` | non-sensitive | ID token in the one-time authorization so the script can verify **who** consented (must equal the bot email) | `scripts/authorize_bot.py` |
| `https://www.googleapis.com/auth/userinfo.email` | non-sensitive | `email`/`email_verified`/`hd` claims for that verification | `scripts/authorize_bot.py` |
| `https://www.googleapis.com/auth/calendar.events` | sensitive | `events.list` (incremental sync of the bot calendar), `events.get`, `events.patch` (bot's own RSVP only, `sendUpdates=none`), `events.watch` + `channels.stop` (push). A read-only scope cannot RSVP. | `GoogleCalendarClient` |
| `https://www.googleapis.com/auth/meetings.space.readonly` | sensitive | `spaces.get` (meeting code → space), `conferenceRecords.list/get`, `participants.get` (speaker names), `transcripts.list`, `transcripts.entries.list`; also the scope accepted by Workspace Events for Meet subscriptions (`conference.v2.started`, `transcript.v2.fileGenerated`) | `GoogleMeetClient`, `GoogleWorkspaceEventsClient` |
| `https://www.googleapis.com/auth/documents.readonly` | sensitive | Fallback: read the Meet transcript Google Doc linked on the Calendar event (`documents.get`) when Meet REST entries are not accessible | `GoogleDocsClient` |
| `https://www.googleapis.com/auth/gmail.send` | sensitive | Send summary recap emails **as the bot** (send-only; cannot read mail). Requested here so one consent covers the bot; implementation is Agent 5's (`app/integrations/gmail`). Remove it from `BOT_SCOPES` if email is sent another way. | Agent 5 email sender |

Because the OAuth consent screen is **Internal** (only `orcarehab.com` users can authorize),
Google's sensitive-scope app verification is not required. No **restricted** scope is
requested.

## Chat app scope (separate identity — Agent 5)

| Scope | Class | Why |
|---|---|---|
| `https://www.googleapis.com/auth/chat.bot` | n/a (app auth) | Chat app posts messages / lists members in spaces it was added to. Not part of the bot user's token. |

## Scopes deliberately NOT requested

| Scope | Why not |
|---|---|
| `https://www.googleapis.com/auth/calendar` (full) | Would allow managing calendars/ACLs; `calendar.events` suffices. |
| `https://www.googleapis.com/auth/drive.readonly` / `drive` | **Restricted** (would require a security assessment outside Internal apps; broad access to all of the bot's Drive). Docs API with `documents.readonly` reads the transcript Doc directly. `google_drive/` adapter intentionally not built. |
| `https://www.googleapis.com/auth/drive.meet.readonly` | Not needed while transcripts are read via Meet REST / Docs. Revisit only if recordings are ever in scope (they are a Phase-1 non-goal). |
| `https://www.googleapis.com/auth/meetings.space.created` | Bot never creates meeting spaces. |
| `https://www.googleapis.com/auth/meetings.space.settings` | Bot never changes meeting settings (cannot and must not enable transcription for organizers). |
| `https://www.googleapis.com/auth/gmail.readonly`, `gmail.modify`, `mail.google.com` | **Restricted**; ORCA never reads mail. |
| `https://www.googleapis.com/auth/chat.*` user scopes | Chat posting uses the Chat app identity, not the bot user. |
| `https://www.googleapis.com/auth/admin.directory.user.readonly` | **PENDING LEAD DECISION.** Agent 5's `DirectoryMemberEmailResolver` (Chat space membership → emails, `users.get?viewType=domain_public`) uses the bot token with this scope. Not in `BOT_SCOPES` today, so that lookup returns 403 and Chat spaces whose members lack an email in the Chat API response are denied (fail closed). If approved, add it to `BOT_SCOPES` and re-run `scripts/authorize_bot.py` (re-consent). |
| Any domain-wide delegation grant | Explicitly prohibited by design (blast radius). |

## Live verification checklist (UNVERIFIED assumptions)

These cannot be proven with mocks; verify in the tenant before PILOT (see
`docs/GOOGLE_WORKSPACE_SETUP.md` §12 for the procedure):

1. **Invitee transcript entries access** — can the bot (invited, accepted, but never joined)
   call `conferenceRecords.transcripts.list` / `entries.list`? Meet docs only promise this
   to "meeting space owner or participant". If denied (403), the Docs fallback is used.
2. **`conferenceRecords.list` visibility for invitees** — does the filter
   `space.name="spaces/X"` return records for spaces the bot does not own and never joined?
3. **Workspace Events subscription for an invitee** — `subscriptions.create` on
   `//meet.googleapis.com/spaces/X` with `meetings.space.readonly` succeeds for a Calendar
   invitee (GA Nov 2025 per release notes) and delivers both event types.
4. **Docs fallback access** — bot (internal invitee, < 200 invitees) can open the transcript
   Doc attached to the event via `documents.get` with `documents.readonly`.
5. **Transcript Doc layout** — the parser in `app/integrations/google_docs/parser.py` matches
   the current Doc format (header / `HH:MM:SS` timestamp lines / `Speaker: text`).
6. **`spaces.get` by meeting code** works for an invitee (not owner).
7. **Refresh-token lifetime** — Internal-app refresh tokens for the bot do not expire on a
   7-day testing schedule (only "External + Testing" apps do) and survive password policy.
8. **Sensitivity classes** above match the Cloud console at configuration time.
