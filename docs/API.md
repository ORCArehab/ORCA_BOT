# ORCA AI — HTTP API

Owner: Agent 1 (backend). Contract: `docs/ARCHITECTURE.md` §7. App factory:
`uvicorn --factory app.main:create_app`.

## Conventions

* JSON in/out, UTC ISO-8601 timestamps, UUID ids.
* **Request id**: every response carries `X-Request-ID`. A caller-supplied `X-Request-ID`
  (`[A-Za-z0-9._:-]{1,64}`) is reused; otherwise the Cloud Trace id from
  `X-Cloud-Trace-Context`, otherwise a new id. The same id is in logs (`request_id`) and audit
  records.
* **Errors** (all endpoints):

  ```json
  {"error": {"code": "NOT_FOUND", "message": "meeting not found", "request_id": "3f0c…"}}
  ```

  | HTTP | code (examples) | Notes |
  |---|---|---|
  | 401 | `UNAUTHENTICATED`, `WEBHOOK_VERIFICATION_FAILED` | missing/invalid principal or OIDC token |
  | 403 | `FORBIDDEN` | principal can see the meeting but lacks the permission |
  | 404 | `NOT_FOUND` | unknown meeting **or** a meeting the principal has no relationship with (no existence disclosure) |
  | 409 | `INVALID_STATE_TRANSITION`, `CONCURRENCY_CONFLICT`, `MODE_VIOLATION` | |
  | 422 | `VALIDATION_ERROR` | `details: [{loc, type, msg}]` — submitted values are never echoed |
  | 5xx | `INTERNAL_ERROR`, `EXTERNAL_SERVICE_ERROR`, … | generic message only; `Retry-After` on `RATE_LIMITED` |

## Health

| Method & path | Auth | Response |
|---|---|---|
| `GET /healthz` | none | `200 {"status":"ok"}` — liveness, touches nothing |
| `GET /readyz` | none | `200 {"status":"ok","checks":{"database":"ok"}}`; `503` if `SELECT 1` fails or exceeds 2 s |

## Internal (machine-to-machine)

Authenticated with a Google-signed OIDC bearer token verified by
`container.request_verifier.verify_google_oidc` (audience `ORCA_PUSH_AUTH_AUDIENCE`). Not
included in the OpenAPI schema.

| Method & path | Allowed caller (service account) | Body | Response |
|---|---|---|---|
| `POST /internal/tasks/run-job` | `ORCA_TASKS_INVOKER_SERVICE_ACCOUNT` (Cloud Tasks) | `{"job_id": "<uuid>"}` | `200 {"job_id": "…", "outcome": "SUCCEEDED" \| "RETRY_SCHEDULED" \| "FAILED" \| "NOT_CLAIMED"}` |
| `POST /internal/scheduler/reconcile` | `ORCA_SCHEDULER_SERVICE_ACCOUNT` | – | `200 {"stats": {"calendar_sync_enqueued":1,"jobs_redispatched":0,"instances_ended":0,"conflicts":0,"stale_deliveries":0}}` |
| `POST /internal/scheduler/renew-subscriptions` | scheduler SA | – | `200 {"job_id": "…", "created": true}` (hourly idempotency key) |
| `POST /internal/scheduler/retention` | scheduler SA | – | `200 {"job_id": "…", "created": true}` |

`run-job` returns 2xx whenever the outcome was recorded: retries are scheduled by ORCA in
`processing_jobs` (exponential backoff + jitter, `retry_after` honoured) and re-dispatched with a
new Cloud Task; Cloud Tasks itself only retries on infrastructure failures (5xx).
Reconcile: enqueues a calendar sync, re-dispatches due jobs (incl. expired leases), moves
SCHEDULED/IN_PROGRESS meetings past their end time to AWAITING_TRANSCRIPT (+CHECK_TRANSCRIPT),
and logs `stale_sending_delivery` warnings for deliveries stuck in SENDING (never resent).

Webhooks (`/webhooks/calendar`, `/webhooks/workspace-events`, A2) and `/chat/events` (A5) are
mounted by `create_app` and documented by their owners.

## User API (`/api/v1`)

Principal: `app.security.auth.get_principal` (Google ID token / IAP JWT; `X-Orca-Debug-User`
only in local/test). Authorization: `MeetingPolicy.check_meeting_access` per meeting.

| Method & path | Permission | Notes |
|---|---|---|
| `GET /api/v1/meetings?state=SCHEDULED&state=PENDING_REVIEW&limit=50` | VIEW_SUMMARY **or** MANAGE per item | list of meetings the principal may see (`limit` 1–100) |
| `GET /api/v1/meetings/{id}` | VIEW_SUMMARY or MANAGE | status view (no content) |
| `GET /api/v1/meetings/{id}/summary` | VIEW_SUMMARY; non-APPROVED revisions additionally need APPROVE_SUMMARY (else 404) | audited `SUMMARY_VIEWED` |
| `GET /api/v1/meetings/{id}/summary/preview` | APPROVE_SUMMARY | rendered email + Chat recap and planned recipients; sends nothing |
| `POST /api/v1/meetings/{id}/summary/approve` | APPROVE_SUMMARY | body optional `{"summary_id": "<uuid>"}` (stale-revision guard → 409); PENDING_REVIEW → DISTRIBUTING + DISTRIBUTE_SUMMARY job |
| `POST /api/v1/meetings/{id}/summary/reject` | APPROVE_SUMMARY | body optional `{"summary_id": …, "reason": "≤500 chars"}`; → SKIPPED (`skip_reason=SUMMARY_REJECTED`) |
| `POST /api/v1/meetings/{id}/retry` | role ADMIN or IT **and** MANAGE | only from FAILED: re-distribute (approved summary), re-analyze (transcript ref known) or re-poll |

403 vs 404: a principal holding *some* status-level permission (VIEW_SUMMARY or MANAGE) gets 403
when lacking the specific one (e.g. IT on an HR meeting asking for summary content); a principal
with no permission at all gets 404. Denials are audited (`ACCESS_DENIED`).

### Examples

```http
GET /api/v1/meetings/8a6e…/summary
Authorization: Bearer <Google ID token>

200 OK
X-Request-ID: 9d2c…
{
  "id": "c1f4…", "meeting_instance_id": "8a6e…", "revision": 1, "status": "APPROVED",
  "analysis": {"meeting_title": "Synthetic pilot sync", "executive_summary": "…",
               "decisions": [], "action_items": [], "…": "…"},
  "provider": "mock", "model": "mock-deterministic-v1", "prompt_version": "v1",
  "warnings": [], "reviewed_by": "alex.rivera@orcarehab.com",
  "reviewed_at": "2026-12-14T19:10:00Z", "created_at": "2026-12-14T19:05:00Z"
}
```

```http
POST /api/v1/meetings/8a6e…/summary/approve
Content-Type: application/json

{"summary_id": "c1f4…"}

200 OK
{"meeting": {"id": "8a6e…", "title": "Synthetic pilot sync", "state": "DISTRIBUTING",
             "organizer_email": "alex.rivera@orcarehab.com", "start": "…", "end": "…",
             "sensitivity": "STANDARD", "skip_reason": null},
 "summary_id": "c1f4…"}
```

```http
POST /internal/tasks/run-job
Authorization: Bearer <OIDC token for orca-tasks-invoker@…>

{"job_id": "5b1d…"}

200 OK
{"job_id": "5b1d…", "outcome": "SUCCEEDED"}
```
