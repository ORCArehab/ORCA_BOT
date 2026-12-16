# Phone dial-in transcription

ORCA Rehab's Google Workspace edition (Business Starter) does not include Google Meet
transcripts, so the Meet REST / transcript Doc path has nothing to read. With phone dial-in
turned on, ORCA AI joins invited meetings **by phone**, like a participant who dialed in. It
records the call, transcribes it with **Google Cloud Speech-to-Text**, and feeds the transcript
into the same analysis → review → Gmail/Chat pipeline.

The native Meet transcript path stays active. If an organizer is ever on Business Standard or
higher, whichever transcript is ready first is used.

> Status: implemented and tested against mocks (unit tests plus end-to-end acceptance tests with
> a simulated Google Workspace). **Not yet verified against a live Meet dial-in.** See
> [Live verification](#live-verification).

## How it works

```
Calendar invite ──► PROCESS_INVITATION ──► SCHEDULED ──► PHONE_DIAL_IN job (start + 60 s)
                                                              │ re-read dial-in number + PIN
                                                              │ from Calendar (never stored)
                                                              ▼
                     Twilio: call +1 Meet number, DTMF "PIN#", say announcement, stay silent,
                     record (mono), hang up at end + 30 min (TimeLimit)
                                                              │
   /webhooks/twilio/call-status ◄── answered / completed / failed (X-Twilio-Signature)
   /webhooks/twilio/recording   ◄── recording completed ──► TRANSCRIBE_RECORDING job
                                                              │ download MP3 from Twilio
                                                              │ upload gs://<bucket>/audio/…
                                                              │ Speech-to-Text v2 batchRecognize
                                                              │   (chirp_3, diarization)
                                                              │ DELETE recording at Twilio
                                                              ▼
                                         CHECK_TRANSCRIPTION job (poll every 60 s, ≤ 4 h)
                                                              │ result gs://<bucket>/stt/…json
                                                              │ delete audio object
                                                              ▼
            TranscriptRef(PHONE_STT) ──► TRANSCRIPT_READY ──► ANALYZE_MEETING ──► review ──► email/Chat
```

| Component | File |
|---|---|
| Dial-in extraction from `conferenceData.entryPoints[type=phone]` | `app/integrations/google_calendar/normalize.py` |
| Twilio REST adapter and signature validation | `app/integrations/telephony/twilio.py` |
| TwiML (pause, announcement, silent listening) and DTMF | `app/integrations/telephony/twiml.py` |
| GCS and Speech-to-Text v2 batch adapter, plus diarized segments | `app/integrations/telephony/speech.py` |
| Fetching `PHONE_STT` transcript refs | `app/integrations/telephony/transcripts.py` |
| Job handlers (dial, transcribe, poll) | `app/meetings/phone_handlers.py` |
| Twilio webhooks | `app/webhooks/twilio.py` |
| `phone_sessions` table (one call per meeting instance) | `migrations/versions/0002_phone_dialin.py` |
| Mocks (MOCK mode and tests) | `app/integrations/telephony/mock.py` |

## Safety controls

- **Off by default.** Every one of these must be true:
  - `ORCA_PHONE_DIALIN_ENABLED=true`;
  - the mode allows `join_by_phone`: MOCK, PREVIEW, PILOT or PRODUCTION, but not READ_ONLY;
  - all the existing invitation rules pass (internal organizer, pilot allowlist, real-data guard).
- **Sensitivity gate.** Only meetings classified `STANDARD`/`CONFIDENTIAL` are dialed by default
  (`ORCA_PHONE_DIALIN_SENSITIVITIES`). HR and CLINICAL meetings are refused until the
  business associate agreements are verified.
- **At most one call per meeting.**
  - The `phone_sessions` row is claimed (`DIALING`) and committed *before* the call request.
  - A call request that times out becomes `UNCONFIRMED` and is never redialed.
  - A rescheduled meeting gets a new job keyed on its new start; the stale job does nothing.
- **Toll-fraud guard.**
  - Only Google Meet conferences are dialed.
  - Only E.164 numbers with an allowlisted prefix (`ORCA_PHONE_DIALIN_ALLOWED_PREFIXES`,
    default `+1`) are dialed.
  - Refusals are audited as `CONFIG_VIOLATION`.
- **The PIN is a meeting-entry secret.**
  - It is re-read from Calendar at dial time.
  - It is excluded from job payloads and never stored in the database.
  - Redaction removes `pin`, `send_digits` and `dial_in_number`.
  - The acceptance test asserts the PIN appears in neither the logs nor the database.
- **Callbacks are authenticated.** `X-Twilio-Signature` (HMAC-SHA1 with the auth token) is
  checked with a constant-time comparison. Failures return 403 and are audited as `WEBHOOK_REJECTED`.
- **Data minimization.**
  - Twilio's copy of the recording is deleted as soon as the audio is in the private bucket.
  - The audio object is deleted as soon as Speech-to-Text finishes.
  - The transcript JSON is deleted by the bucket lifecycle rule (`transcription_retention_days`,
    default 7). Soft delete is disabled, so deleted objects are really gone.
  - The database stores only identifiers and URIs (`REFERENCE_ONLY` still applies).
- **Cancelled or skipped meetings.** A recording that arrives after cancellation is deleted and
  never transcribed.
- **Separate identities.**
  - Speech-to-Text and GCS use the Cloud Run runtime service account (ADC).
  - Twilio uses an auth token stored in Secret Manager.
  - The bot user's OAuth token is used only for Calendar.

## Consent and compliance

- **The bot announces itself.** It plays `ORCA_PHONE_ANNOUNCEMENT` ("…This meeting is being
  recorded and transcribed…") after joining.
  - California is an all-party-consent state, so have counsel approve the wording.
  - Consider also telling attendees in the invite.
- **Business associate agreements.** Audio is processed by **Twilio** and **Google Cloud**
  (Speech-to-Text, Cloud Storage). Confirm that:
  - Twilio's BAA covers Programmable Voice and Recordings on your account and plan;
  - your Google Cloud BAA covers Speech-to-Text and Cloud Storage.

  Do this before allowing real meetings, and before adding `HR`/`CLINICAL`. This document is not
  a compliance determination (see `docs/COMPLIANCE_CHECKLIST.md`).
- **Speaker labels are anonymous.** Speakers appear as "Speaker 1", "Speaker 2". The AI
  assigns action items only when a name is said explicitly, and assignee emails are still
  resolved only from calendar attendees.

## Setup

1. **Twilio** (account owner):
   1. Create or upgrade the account and sign Twilio's BAA.
   2. Buy one US voice number. Its E.164 form is `ORCA_TWILIO_FROM_NUMBER`.
   3. Note the Account SID (`AC…`, not a secret).
   4. Under Voice → Settings → Geo permissions, allow **only** the United States.
2. **Terraform** (project owner, after review): in `<env>.tfvars`, set
   `enable_phone_dialin = true` and add `ORCA_TWILIO_ACCOUNT_SID` / `ORCA_TWILIO_FROM_NUMBER`
   to `app_env`. Run `plan`, review it, then `apply`. This:
   - enables `speech.googleapis.com` and `storage.googleapis.com`;
   - creates the private bucket `<prefix>-transcripts-<project-number>` with a lifecycle rule
     and no soft delete;
   - grants the runtime service account `storage.objectAdmin` on that bucket only, plus
     `speech.client`;
   - creates the empty secret container `<prefix>-twilio-auth-token`;
   - sets the `ORCA_PHONE_*` / `ORCA_TRANSCRIPTION_BUCKET` environment variables.
3. **Secret value:**

   ```bash
   printf '%s' "$TWILIO_AUTH_TOKEN" | gcloud secrets versions add orca-ai-stg-twilio-auth-token --data-file=-
   ```

4. **Database:** `alembic upgrade head` through the migration job (adds `phone_sessions`).
5. **Meet admin setting:** Admin console → Apps → Google Meet → Meet video settings →
   Telephony → "Allow dial-in access" must be on. It is on for ORCA Rehab today.
6. **Optional:** for organizations that use only phone transcripts, lower
   `ORCA_TRANSCRIPT_WAIT_MAX_HOURS` (default 24). If a call or transcription fails, the organizer
   is then told sooner ("no transcript").

## Live verification

Run this in staging with a **synthetic** meeting (event property `orca_synthetic=true`) and
two test accounts, in PREVIEW mode:

- [ ] **Dial-in data:** the event's `conferenceData` has a `phone` entry point with a `pin`
      (`calendar.events.get` with the bot token).
- [ ] **Joining:** a test call to the dial-in number with `SendDigits=wwwwwwww<PIN>#` joins the
      meeting as a phone participant. Check whether a host must admit phone callers under your
      access settings, and adjust `ORCA_PHONE_SEND_DIGITS_TEMPLATE` if Meet's voice prompt
      needs more time.
- [ ] **Announcement:** participants hear it.
- [ ] **Callbacks:** `/webhooks/twilio/call-status` and `/recording` return 204.
      `phone_sessions` moves through `DIALING → IN_CALL → ENDED → TRANSCRIBING → TRANSCRIBED`.
- [ ] **Speech-to-Text:** `batchRecognize` with `chirp_3` in location `us` succeeds and returns
      `speakerLabel`s. If diarization isn't supported for that model and location, switch
      `ORCA_SPEECH_MODEL`/`ORCA_SPEECH_LOCATION`, or turn off `ORCA_SPEECH_DIARIZATION`.
- [ ] **Permissions:** if Speech-to-Text reports that it can't read the `gs://` audio, also grant
      the Speech service agent (`service-<project-number>@gcp-sa-speech.iam.gserviceaccount.com`)
      `storage.objectAdmin` on the bucket.
- [ ] **Deletion:** the Twilio console shows no stored recording afterward, and the bucket's
      `audio/` prefix is empty.
- [ ] **End of meeting:** the call ends when everyone leaves, or at the time limit.

## Known limitations

- **No real speaker names.** Phone audio is mixed, so labels are anonymous.
- **Bot may stay on after the meeting.** If the meeting ends early and Meet doesn't drop the phone
  participant, the bot stays until the scheduled end plus 30 minutes. That costs minutes but
  records silence.
- **No hang-up on cancellation.** A meeting cancelled *during* the call doesn't hang up the bot,
  but the recording is discarded.
- **Joining late.** The bot dials at the start time plus 60 s. If the meeting starts early, the
  first minutes are missed.
- **Phone audio quality.** Audio is 8 kHz, which is lower than in-browser audio, so
  transcription is less accurate than Google's native Meet transcript.
- **Cost.** Very roughly $1.50–$2.50 per meeting-hour for Twilio minutes, recording and
  Speech-to-Text. Confirm current prices before budgeting.
