"""Request / response models for A1 routes."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.models import MeetingInstanceView


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunJobRequest(_Model):
    job_id: UUID


class RunJobResponse(_Model):
    job_id: UUID
    outcome: str


class EnqueuedJobResponse(_Model):
    job_id: UUID
    created: bool


class ReconcileResponse(_Model):
    stats: dict[str, int]


class MeetingListResponse(_Model):
    items: list[MeetingInstanceView]


class SummaryResponse(_Model):
    id: UUID
    meeting_instance_id: UUID
    revision: int
    status: str
    analysis: dict[str, Any]
    provider: str
    model: str
    prompt_version: str
    warnings: list[str] = Field(default_factory=list)
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    created_at: datetime | None = None


class ApproveRequest(_Model):
    summary_id: UUID | None = Field(
        default=None, description="Optional: the revision the reviewer saw (stale-approval guard)")


class RejectRequest(_Model):
    summary_id: UUID | None = None
    reason: str | None = Field(default=None, max_length=500)


class ReviewResponse(_Model):
    meeting: MeetingInstanceView
    summary_id: UUID


class HealthResponse(_Model):
    status: str
    checks: dict[str, str] = Field(default_factory=dict)
