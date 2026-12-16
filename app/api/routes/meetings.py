"""User-facing meeting API (/api/v1). Every read and review goes through
``MeetingPolicy.check_meeting_access``; meetings a principal cannot see return 404."""

from __future__ import annotations

import dataclasses
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Query, Request

from app.api.deps import get_container, principal_dependency
from app.api.schemas import (
    ApproveRequest,
    MeetingListResponse,
    RejectRequest,
    ReviewResponse,
    SummaryResponse,
)
from app.domain.enums import MeetingState
from app.domain.models import MeetingInstanceView, Principal
from app.meetings import service

router = APIRouter(prefix="/api/v1/meetings", tags=["meetings"])

PrincipalDep = Annotated[Principal, Depends(principal_dependency)]


@router.get("", response_model=MeetingListResponse)
async def list_meetings(
    request: Request, principal: PrincipalDep,
    state: Annotated[list[MeetingState] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> MeetingListResponse:
    items = await service.list_meetings(get_container(request), principal, states=state,
                                        limit=limit)
    return MeetingListResponse(items=items)


@router.get("/{meeting_id}", response_model=MeetingInstanceView)
async def get_meeting(meeting_id: UUID, request: Request,
                      principal: PrincipalDep) -> MeetingInstanceView:
    return await service.get_meeting(get_container(request), principal, meeting_id)


@router.get("/{meeting_id}/summary", response_model=SummaryResponse)
async def get_summary(meeting_id: UUID, request: Request,
                      principal: PrincipalDep) -> SummaryResponse:
    view = await service.get_summary(get_container(request), principal, meeting_id)
    return SummaryResponse(**dataclasses.asdict(view))


@router.get("/{meeting_id}/summary/preview")
async def preview_summary(meeting_id: UUID, request: Request,
                          principal: PrincipalDep) -> dict[str, Any]:
    """Rendered recap + planned recipients for reviewers (APPROVE_SUMMARY). Sends nothing."""
    return await service.preview_summary(get_container(request), principal, meeting_id)


@router.post("/{meeting_id}/summary/approve", response_model=ReviewResponse)
async def approve_summary(
    meeting_id: UUID, request: Request, principal: PrincipalDep,
    body: Annotated[ApproveRequest | None, Body()] = None,
) -> ReviewResponse:
    meeting, sid = await service.approve_summary(
        get_container(request), principal, meeting_id,
        summary_id=body.summary_id if body else None)
    return ReviewResponse(meeting=meeting, summary_id=sid)


@router.post("/{meeting_id}/summary/reject", response_model=ReviewResponse)
async def reject_summary(
    meeting_id: UUID, request: Request, principal: PrincipalDep,
    body: Annotated[RejectRequest | None, Body()] = None,
) -> ReviewResponse:
    meeting, sid = await service.reject_summary(
        get_container(request), principal, meeting_id,
        summary_id=body.summary_id if body else None, reason=body.reason if body else None)
    return ReviewResponse(meeting=meeting, summary_id=sid)


@router.post("/{meeting_id}/retry", response_model=MeetingInstanceView)
async def retry_meeting(meeting_id: UUID, request: Request,
                        principal: PrincipalDep) -> MeetingInstanceView:
    return await service.retry_meeting(get_container(request), principal, meeting_id)
