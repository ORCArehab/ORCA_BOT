# Phone dial-in transcription

ORCA Rehab's Google Workspace edition (Business Starter) does not include Google Meet
transcripts. With phone dial-in turned on, ORCA AI joins invited meetings **by phone**, like a
participant who dialed in:
1. It calls the meeting's dial-in number, enters the PIN and announces that it is recording.
   This works for **Google Meet** and for **RingCentral Video** meetings (see below).
2. It records the call while staying silent.
3. **Google Cloud Speech-to-Text** transcribes the recording.
4. The transcript goes through the usual analysis → review → Gmail/Chat pipeline.

There are two carriers, chosen with `ORCA_PHONE_PROVIDER` (Terraform: `phone_provider`):

| Provider | How the call is placed | Status |
|---|---|---|
| **`ringcentral`** (default, ORCA Rehab's choice) | The **phone agent** (`phone-agent/`, Node + RingCentral Cloud Phone SDK) registers as a SIP device on a dedicated RingEX extension and runs on a small Compute Engine VM | Built and tested against fakes. **Not verified live.** |
| `twilio` | Twilio Programmable Voice REST API, with no server of our own | Built and tested against mocks. **Not verified live.** |

The native Meet transcript path stays active. Whichever transcript is ready first is used.

## How it works (RingCentral)

```
Calendar invite ──► PROCESS_INVITATION ──► SCHEDULED ──► PHONE_DIAL_IN job (start + 60 s)
                                                              │ re-read number + PIN from Calendar
                                                              │ claim phone_sessions row (DIALING)
                                                              ▼
              Pub/Sub topic <prefix>-phone-commands  ◄── dial order (call_id, number, DTMF,
                                                              announcement, time limit, not_after)
                         │ exactly-once pull subscription
                         ▼
   phone-agent VM (no inbound ports) ── SIP/TLS + SRTP ──► RingCentral ──► Meet dial-in number
     • ack the order first (at most once), drop it if expired
     • on answer: wait, send the PIN as DTMF, play the announcement (Cloud Text-to-Speech)
     • record the incoming audio (8 kHz mu-law) to a local 0600 file, stay silent
     • end on remote hang-up (meeting over) or at the time limit (end + 30 min)
     • upload gs://<bucket>/audio/rc/<call_id>/<recording_id>.wav, delete the local file
     • POST events (answered / completed / recording / failed) with a Google OIDC token
                         │
                         ▼
   /webhooks/ringcentral/events (OIDC, agent SA only; audio path must match the call)
        └─► TRANSCRIBE_RECORDING ─► Speech-to-Text v2 batchRecognize (chirp_3, diarization)
             └─► CHECK_TRANSCRIPTION ─► PHONE_STT transcript ─► delete audio ─► ANALYZE ─► review
```

| Component | File |
|---|---|
| Dial-in extraction from `conferenceData.entryPoints[type=phone]` | `app/integrations/google_calendar/normalize.py` |
| Job handlers: dial, transcribe, poll (shared by both providers) | `app/meetings/phone_handlers.py` |
| RingCentral adapter: publishes dial orders | `app/integrations/telephony/ringcentral.py` |
| RingCentral events webhook | `app/webhooks/ringcentral.py` |
| Phone agent: order validation, DTMF, WAV, call manager, Google APIs | `phone-agent/src/*.ts` |
| Agent infrastructure: VM, VPC, topic and subscription, identity | `infrastructure/terraform/modules/phone_agent` |
| Twilio adapter, webhooks and TwiML | `app/integrations/telephony/twilio.py`, `app/webhooks/twilio.py` |
| Speech-to-Text and GCS adapter | `app/integrations/telephony/speech.py` |
| `phone_sessions` table (one call per meeting instance) | `migrations/versions/0002_phone_dialin.py` |

## Safety controls

- **Off by default.** All of these must be true:
  - `ORCA_PHONE_DIALIN_ENABLED=true`;
  - the mode allows `join_by_phone` (every mode except READ_ONLY);
  - all invitation rules pass (internal organizer, pilot allowlist, real-data guard).
- **Sensitivity gate.** Only `STANDARD`/`CONFIDENTIAL` meetings are dialed by default.
  HR and CLINICAL meetings are refused.
- **At most one call per meeting.**
  - The app commits the `phone_sessions` claim before publishing the order.
  - A retried publish carries the same `call_id`, and the agent drops duplicates.
  - The agent acks each order on an exactly-once subscription *before* dialing, so a
    redelivery can never dial again.
  - Orders expire after 5 minutes (`not_after`), so a backlog never dials into a meeting late.
- **Toll-fraud guard.** Only Meet dial-in numbers in E.164 with an allowed prefix (`+1`) are
  dialed. Both the app and the agent check this. The agent declines all inbound calls.
- **The PIN is a meeting-entry secret.**
  - It is re-read from Calendar at dial time.
  - It appears only in the dial-order body, never in message attributes, logs or the database.
  - The topic and subscription keep messages for at most 10 minutes.
  - Tests check that the PIN and number never reach the app's or agent's logs.
- **Authenticated events.**
  - The webhook accepts only Google-signed OIDC tokens from the agent's service account.
  - An audio URI is accepted only at that call's own path in the transcription bucket.
- **Least privilege for the agent's service account.** It can only:
  - read the SIP secret;
  - pull its subscription;
  - *create* objects under `audio/rc/` (it cannot read, list or delete them);
  - pull its image and write logs.

  The Cloud Run runtime cannot read the SIP secret.
- **Network.** The VM sits in its own VPC with **no ingress firewall rules**, shielded boot
  and OS Login. Its health endpoint binds to 127.0.0.1. SSH through IAP is optional
  (`allow_iap_ssh`, off by default).
- **Data minimization.**
  - RingCentral keeps no recording; the agent records the audio itself.
  - The local file is deleted after upload, or after the upload fails.
  - The bucket audio is deleted once transcribed.
  - Transcript JSON is removed by the bucket lifecycle rule (default 7 days, no soft delete).
  - A cancelled meeting's audio is deleted without being transcribed.

## Consent and compliance

- **Announcement.** The bot speaks `ORCA_PHONE_ANNOUNCEMENT`, synthesized with Google Cloud
  Text-to-Speech. California requires all-party consent, so have counsel approve the wording.
- **Business associate agreements.** Audio passes through RingCentral (the call) and Google
  Cloud (Speech-to-Text, Text-to-Speech, Cloud Storage, Compute Engine, Pub/Sub). Get:
  - written confirmation that your RingCentral BAA covers calls placed by a SIP device on a
    RingEX extension. ORCA Rehab reports RingCentral confirmed this; keep the written record;
  - confirmation that your Google Cloud BAA covers the services above.

  This document is not a compliance determination (see `docs/COMPLIANCE_CHECKLIST.md`).
- **Anonymous speakers.** Labels read "Speaker 1", "Speaker 2". The AI assigns action items
  only when a name is said out loud, and assignee emails come only from calendar attendees.

## Setup (RingCentral)

1. **RingCentral admin portal.**
   1. Add a RingEX user for the bot, e.g. "ORCA AI Notes". All 13 licenses are in use today,
      so this needs **one more license**. Give it a number: this is the caller ID in meetings.
   2. Under that user's call permissions, turn off international calling.
   3. Go to the user → **Devices & Numbers** → add an **Existing Phone** → **Set up and
      provision** → **Set up manually using SIP**. Note the SIP domain, the TLS outbound proxy
      with its port, the user name, password and authorization ID. A desktop or mobile app
      device does not work for this.
2. **Agent image:**

   ```bash
   gcloud builds submit phone-agent \
     --tag <region>-docker.pkg.dev/<project>/<repo>/phone-agent:v1
   ```

   Pin the resulting digest in `phone_agent_image`.
3. **Terraform** (project owner, after review): in `<env>.tfvars`, set:

   ```hcl
   enable_phone_dialin = true
   phone_provider      = "ringcentral"
   phone_agent_image   = "<region>-docker.pkg.dev/<project>/<repo>/phone-agent@sha256:<digest>"
   ```

   Run `plan`, review it, then `apply`. This creates:
   - the transcription bucket;
   - the `<prefix>-ringcentral-sip` secret container;
   - the `<prefix>-phone-commands` topic and an exactly-once subscription;
   - the agent service account and its grants;
   - the dedicated VPC and the `e2-small` VM (Container-Optimized OS);
   - the app environment variables.
4. **SIP secret.** An admin enters the values; they never go in git or Terraform:

   ```bash
   gcloud secrets versions add orca-ai-stg-ringcentral-sip --data-file=- <<'JSON'
   {"domain":"sip.ringcentral.com","outboundProxy":"<tls proxy:port>","username":"<user>",
    "password":"<password>","authorizationId":"<auth id>"}
   JSON
   ```

   Then restart the agent: `gcloud compute instances reset <prefix>-phone-agent`.
5. **Database:** run `alembic upgrade head` through the migration job (adds `phone_sessions`).
6. **Meet admin setting:** "Allow dial-in access" must be on. It is on for ORCA Rehab today.

The agent logs to Cloud Logging under the VM. Look for `SIP device registered`, then
`call placed` / `call answered` for each meeting.

## Live verification (staging, synthetic meeting, PREVIEW mode)

- [ ] **Registration.** The agent logs `SIP device registered`. If not, check the SIP secret
      and that outbound TLS to the proxy is allowed.
- [ ] **Dial-in data.** The event's `conferenceData` has a `phone` entry point with a `pin`.
- [ ] **Joining.** The call connects, and Meet accepts the PIN after the `w` pauses
      (`ORCA_PHONE_SEND_DIGITS_TEMPLATE`, about 4 s). Check whether a host must admit phone
      callers.
- [ ] **Audio in both directions.** Participants hear the announcement, and the recording is
      not silent. One-way or no audio means the SIP media is not getting through the VM's
      network path; see the limitations below.
- [ ] **Events.** `phone_sessions` moves `DIALING → IN_CALL → ENDED → TRANSCRIBING →
      TRANSCRIBED`, and the meeting reaches `PENDING_REVIEW`.
- [ ] **Speech-to-Text.** `chirp_3` in `us` returns `speakerLabel`s for 8 kHz mu-law WAV. If
      Speech-to-Text can't read the audio or write results, grant its service agent
      (`service-<project-number>@gcp-sa-speech.iam.gserviceaccount.com`)
      `storage.objectAdmin` on the bucket.
- [ ] **RingCentral Video.** Repeat with a synthetic RingCentral Video meeting (no Meet link). The
      call gets past the meeting ID, participant ID and password prompts, and the bot is
      admitted. If a host must admit phone callers, note it.
- [ ] **Hang-up.** The call ends when everyone leaves, or at the time limit.
- [ ] **Cleanup.** No file is left in `/var/lib/orca-phone/calls`, and `audio/` in the bucket
      is empty after transcription.

## RingCentral Video meetings

An invite with no Google Meet link is treated as a RingCentral Video meeting when it has a
RingCentral Video conference (the RingCentral Google Calendar add-on) or a
`https://*.ringcentral.com/join/...` link in its description or location. The bot accepts it
**only while phone dial-in is on**; otherwise it is skipped (`NO_CONFERENCE`), as before. The
same organizer and policy checks apply.

Where the dial-in data comes from, in this order:
1. The add-on's `conferenceData` phone entry points: the number, the meeting ID
   (`pin` / `accessCode` / `meetingCode`) and the password (`password` / `passcode`),
   preferring the `US` region.
2. The invite text: the one-tap line (`+16504191505,,<meeting ID>#`), otherwise
   `Dial-in number:` and `Meeting ID:` / `Access code:`. A numeric `Password:` /
   `Dial-in password:` is used as the phone password; a non-numeric one is ignored.

The keys pressed are `ORCA_PHONE_RCV_SEND_DIGITS_TEMPLATE` (default `wwwwwwww{pin}#wwwwww#`:
meeting ID, then `#` to skip the participant ID), followed by
`ORCA_PHONE_RCV_PASSWORD_DIGITS_TEMPLATE` (`wwwwww{password}#`) when there is a password.
**The prompt order and timing have not been verified live.** Check them on the first test
call, and adjust the templates if needed. The number must still match
`ORCA_PHONE_DIALIN_ALLOWED_PREFIXES`. The meeting ID and password are handled like the Meet
PIN: never logged, never stored, and read again from Calendar at dial time.

Only invites on the bot's **Google Calendar** are seen. A RingCentral Video meeting created in
the RingCentral app must still invite orcabot@orcarehab.com by email, so it lands on that
calendar.

## Known limitations

- **Media through NAT is unverified.** RingCentral's SDK docs say nothing about NAT or ports.
  The VM has a public IP, and Google Cloud's stateful firewall allows reply traffic. If live
  tests show one-way audio, add an ingress rule for RingCentral's published media ranges.
- **Restarts drop calls.** A VM or agent restart during a call ends that call, and the audio
  recorded so far is uploaded if possible. One VM handles up to `MAX_CONCURRENT_CALLS`
  (default 2) meetings at once; more overlapping meetings are refused and reported as failed.
- **Anonymous speakers.** Phone audio is mixed, so speaker labels can't be names.
- **Phone-quality audio.** Audio is 8 kHz, so it is less accurate than Google's native Meet
  transcripts.
- **Joining late.** The bot dials at the start time plus 60 s.
- **No hang-up on cancellation.** A meeting cancelled during the call doesn't hang up.
  The audio is discarded.
- **Cost.**
  - RingCentral: one more RingEX license, roughly $20–35 a month, with calls included in the
    plan.
  - Google Cloud: an `e2-small` VM, about $15 a month; Speech-to-Text batch at a few cents per
    meeting-minute; Text-to-Speech and Pub/Sub are negligible.

  Confirm current prices.

## Alternative: Twilio

Set `phone_provider = "twilio"`. Then:
- Twilio places, records and hosts the call. There's no VM, and the app downloads the
  recording and deletes it at Twilio.
- You need a Twilio account with a signed BAA and a US number. Put
  `ORCA_TWILIO_ACCOUNT_SID` / `ORCA_TWILIO_FROM_NUMBER` in `app_env`, and the auth token in
  `<prefix>-twilio-auth-token`.
- Callbacks are verified with `X-Twilio-Signature`.
- Rough cost: $1.50–$2.50 per meeting-hour.
