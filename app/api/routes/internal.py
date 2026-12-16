"""Internal machine-to-machine endpoints (Cloud Tasks / Cloud Scheduler, OIDC-verified)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.api.deps import get_container, scheduler_callers, service_caller, tasks_callers
from app.api.schemas import EnqueuedJobResponse, ReconcileResponse, RunJobRequest, RunJobResponse
from app.domain.enums import JobType
from app.meetings import service

router = APIRouter(prefix="/internal", tags=["internal"], include_in_schema=False)

_tasks_auth = service_caller(tasks_callers)
_scheduler_auth = service_caller(scheduler_callers)


@router.post("/tasks/run-job", response_model=RunJobResponse)
async def run_job(body: RunJobRequest, request: Request,
                  _caller: str = Depends(_tasks_auth)) -> RunJobResponse:
    """Always 2xx once the outcome is recorded in the DB: retries are scheduled by ORCA
    itself (processing_jobs), not by Cloud Tasks. Infrastructure errors (DB down) surface as
    5xx so Cloud Tasks retries delivery."""
    c = get_container(request)
    outcome = await c.run_job(body.job_id)
    return RunJobResponse(job_id=body.job_id, outcome=str(outcome))


@router.post("/scheduler/reconcile", response_model=ReconcileResponse)
async def reconcile(request: Request,
                    _caller: str = Depends(_scheduler_auth)) -> ReconcileResponse:
    return ReconcileResponse(stats=await service.reconcile(get_container(request)))


@router.post("/scheduler/renew-subscriptions", response_model=EnqueuedJobResponse)
async def renew_subscriptions(request: Request,
                              _caller: str = Depends(_scheduler_auth)) -> EnqueuedJobResponse:
    job_id, created = await service.enqueue_maintenance(get_container(request),
                                                        JobType.RENEW_SUBSCRIPTIONS)
    return EnqueuedJobResponse(job_id=job_id, created=created)


@router.post("/scheduler/retention", response_model=EnqueuedJobResponse)
async def retention(request: Request,
                    _caller: str = Depends(_scheduler_auth)) -> EnqueuedJobResponse:
    job_id, created = await service.enqueue_maintenance(get_container(request),
                                                        JobType.RETENTION_SWEEP)
    return EnqueuedJobResponse(job_id=job_id, created=created)
