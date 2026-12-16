# ORCA AI — HIPAA Readiness Checklist

> **This is a readiness checklist, NOT a compliance claim or legal advice.** ORCA Rehab's
> Privacy/Security Officer and counsel must verify every item before real PHI is processed
> (i.e. before PILOT with `ORCA_ALLOW_REAL_MEETING_DATA=true` or PRODUCTION).
>
> Status values: **Verified** (evidence recorded, with date/source) · **Unverified** (must be
> confirmed by the owner) · **N/A**. "Owner" is a role at ORCA Rehab, not an engineering agent.
> Engineering "Verified" entries below only confirm *published vendor documentation* as read
> on 2026-12-16; they do not confirm ORCA's contracts or configuration.

## 1. Business Associate Agreements (per service)

| Service | Used for | Status | Evidence / notes | Owner |
|---|---|---|---|---|
| Google Workspace BAA accepted for the ORCA tenant | Calendar, Meet, Docs/Drive, Gmail, Chat | **Unverified** | Must be accepted in Admin console (Account → Legal and compliance). | Privacy Officer / Workspace admin |
| Google Meet covered | Transcripts source | Verified (docs) / Unverified (contract) | Google's HIPAA page (Workspace list, updated 2026-10-28) lists "Google Meet". The page does **not** mention Meet REST API, Workspace Events API, or transcripts/recordings specifically — confirm with Google that Meet transcript artifacts and API access are within the BAA scope. | Privacy Officer |
| Google Calendar, Gmail, Google Chat, Google Drive (incl. Docs) covered | Invitations, delivery, transcript Doc fallback | Verified (docs) | Listed on the same page (2026-10-28). | Privacy Officer |
| Gemini in Google Workspace / Meet "Take notes" | Not used by ORCA AI | Verified (docs) | Listed as "Gemini in Google Workspace" — not used by this service; tenant policy decision for users. | Workspace admin |
| Google Cloud BAA accepted for the GCP project/org | Runtime | **Unverified** | Accept Cloud BAA in Cloud console for the organization. | Privacy Officer / GCP admin |
| Cloud Run, Cloud SQL, Cloud Tasks, Pub/Sub, Secret Manager, Cloud Scheduler, Cloud Logging, Artifact Registry, Cloud Build | Runtime / infra | Verified (docs) | All listed on docs.cloud.google.com/docs/security/compliance/hipaa (Cloud list updated 2026-12-10). Artifact Registry, Cloud Build and Cloud Logging carry footnotes whose text was not visible — review footnotes. | GCP admin |
| Vertex AI / Gemini models (if `vertex_gemini` provider) | AI analysis | **Unverified** | The covered list (2026-12-10) names "Gemini platform (formerly Gemini Enterprise Agent Platform)" and "Generative AI in Gemini platform"; the "Vertex AI" name no longer appears. Confirm the exact product/endpoint used by A4 maps to a covered entry and that the region is supported. | Privacy Officer |
| OpenAI (if `openai` provider) | AI analysis | **Unverified** | BAA is available only under specific agreements and for eligible endpoints; zero-data-retention eligibility is per endpoint. Confirm BAA executed, endpoint (e.g. Responses / Chat Completions) covered, ZDR enabled, no Files/Assistants storage used. | Privacy Officer |
| Anthropic (if `anthropic` provider) | AI analysis | **Unverified** | Confirm executed BAA, covered API/products, and retention settings. | Privacy Officer |
| Any non-mock provider not covered by a BAA | — | Control in code | `ai_provider_allowlist` + config guard: a provider must be explicitly allowlisted per environment. **Only allowlist providers with an executed BAA.** | Security |

## 2. Minimum necessary

| Item | Status | Notes | Owner |
|---|---|---|---|
| Transcript text not stored by default (`REFERENCE_ONLY`) | Implemented | Config guard blocks `PERSISTENT` without an approval flag | Engineering |
| Distribution organizer-only by default; HR/CLINICAL organizer-only always | Implemented | `DefaultMeetingPolicy` | Engineering |
| AI receives only transcript + minimal meeting context (no directory data) | Implemented (A4) — verify in review | | Engineering |
| Audit records contain no content | Implemented | `AuditService` strips content keys | Engineering |
| OAuth scopes minimised | Unverified | Review `docs/OAUTH_SCOPES.md` (A2) | Security |

## 3. Risk analysis (45 CFR 164.308(a)(1))

| Item | Status | Owner |
|---|---|---|
| Documented risk analysis covering ORCA AI (use docs/SECURITY.md threat model as input) | Unverified | Security Officer |
| Risk management plan for residual risks (SECURITY.md §12) | Unverified | Security Officer |
| Re-assessment on each new capability / provider | Unverified | Security Officer |

## 4. Access control and reviews

| Item | Status | Owner |
|---|---|---|
| Real Directory adapter (Employee Portal / Admin SDK) with `active` sync ≤ 5 min | **Open** (mock only) | Engineering |
| Quarterly review of ADMIN/IT roles and `meeting_permissions` explicit grants | Unverified | Security Officer |
| Review of pilot allowlists and Chat space allowlist before each phase | Unverified | Pilot owner |
| Bot account: MFA/strong auth, no admin privileges, access restricted | Unverified | Workspace admin |
| Unique user identification (Google SSO; `hd` enforced) | Implemented | Engineering |

## 5. Audit controls

| Item | Status | Owner |
|---|---|---|
| Audit events for access, denial, delivery, AI processing, deletion | Implemented (service); call sites by A1/A2/A5 — verify in review | Engineering |
| Audit retention 6 years | Configured (`audit_retention_days=2190`) | Engineering |
| Regular audit log review (e.g. monthly; alerts on ACCESS_DENIED / WEBHOOK_REJECTED spikes) | Unverified | Security Officer |
| Cloud Audit Logs (Data Access) enabled for Secret Manager & Cloud SQL | Unverified | GCP admin |

## 6. Workforce notice, consent and recording laws

| Item | Status | Owner |
|---|---|---|
| Workforce notice that meetings with the bot invited are transcribed and summarised by AI | Unverified | HR / Privacy Officer |
| Meet transcription on-screen notice relied upon + policy for external participants (external organizers are refused; external *attendees* may be present) | Unverified | Privacy Officer / counsel |
| State recording-consent laws (all-party consent states, e.g. CA, FL, IL, MD, MA, MT, NH, PA, WA, among others — confirm current list with counsel) | Unverified | Counsel |
| Patient-present meetings: policy whether clinical encounters may be transcribed at all | Unverified | Compliance / Clinical leadership |
| Sanctions policy covers misuse of summaries | Unverified | HR |

## 7. Breach notification and incident response

| Item | Status | Owner |
|---|---|---|
| Procedure for mis-delivered summaries (kill switch `ORCA_DELIVERY_ENABLED=false`, recall, risk assessment under 164.402) | Documented (SECURITY.md §11) — process Unverified | Privacy Officer |
| Notification timelines (individuals ≤ 60 days; HHS; media if ≥ 500 in a state) and state-law timelines | Unverified | Privacy Officer / counsel |
| Vendor (Google / AI provider) breach notification terms in BAAs | Unverified | Privacy Officer |

## 8. Retention and deletion approvals

| Item | Status | Owner |
|---|---|---|
| Approve summary retention (365 d default) | Unverified | Records / Compliance |
| Approve `TEMPORARY` transcript retention (7 d default) if used | Unverified | Compliance |
| `PERSISTENT` transcripts: explicit written approval + flag | Blocked in code until approved | Compliance |
| Workspace retention (Vault) for transcript Docs in organizers' Drive | Unverified | Workspace admin |
| Backups (Cloud SQL) retention aligned with deletion commitments | Unverified | GCP admin |

## 9. Technical safeguards (engineering evidence)

| Safeguard | Evidence |
|---|---|
| Transmission security | TLS to Google APIs / AI providers; Cloud Run HTTPS only (config guard requires https URLs in deployed envs) |
| Encryption at rest | Google-managed by default (Cloud SQL, Secret Manager); CMEK optional — Unverified decision |
| Integrity of inbound requests | OIDC / channel token / Chat token verification (`tests/security/test_sec_oidc_verification.py`) |
| Authorization | `tests/security/test_sec_authz_matrix.py` (full matrix), `test_sec_recipients.py` |
| Safe operating modes | `tests/security/test_sec_modes_and_config.py` (exact capability matrix, Settings invariants, config guard) |
| Log redaction | `tests/unit/security/test_sec_redaction.py` |
