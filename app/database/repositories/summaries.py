"""Summary repository (revisions + decisions + action items)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, update

from app.core.exceptions import NotFoundError
from app.database.models import (
    ActionItemRow,
    MeetingDecision,
    MeetingInstance,
    MeetingSummary,
)
from app.database.repositories.base import FRESH, SqlAlchemyRepository, clip, lower_or_none
from app.domain.enums import SummaryStatus
from app.domain.models import AnalysisResult, TranscriptCitation


def _refs(citations: Sequence[TranscriptCitation]) -> list[str]:
    seen: dict[str, None] = {}
    for c in citations:
        for r in c.segment_refs:
            seen.setdefault(r, None)
    return list(seen)


class SqlAlchemySummaryRepository(SqlAlchemyRepository):
    async def create(self, instance_id: UUID, result: AnalysisResult, *,
                     transcript_sha256: str | None, expires_at: datetime | None,
                     status: str) -> MeetingSummary:
        """Next revision (max+1) for the instance, plus decision/action-item child rows.

        The instance row is locked FOR UPDATE first, so concurrent creators serialize and get
        distinct revisions (the UNIQUE(instance, revision) constraint is the backstop).
        """
        summary_status = SummaryStatus(status)
        locked = (
            await self.session.execute(
                select(MeetingInstance.id)
                .where(MeetingInstance.id == instance_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if locked is None:
            raise NotFoundError(f"meeting instance {instance_id} not found")
        current = (
            await self.session.execute(
                select(func.coalesce(func.max(MeetingSummary.revision), 0)).where(
                    MeetingSummary.meeting_instance_id == instance_id
                )
            )
        ).scalar_one()
        analysis = result.analysis
        summary = MeetingSummary(
            meeting_instance_id=instance_id,
            revision=int(current) + 1,
            status=summary_status,
            analysis=analysis.model_dump(mode="json"),
            provider=result.provider,
            model=result.model,
            prompt_version=result.prompt_version,
            input_tokens=result.usage.input_tokens,
            output_tokens=result.usage.output_tokens,
            estimated_cost_usd=result.usage.estimated_cost_usd,
            transcript_sha256=transcript_sha256,
            warnings=list(result.warnings),
            expires_at=expires_at,
            created_at=self.now(),
            updated_at=self.now(),
        )
        self.session.add(summary)
        await self._flush()
        for pos, d in enumerate(analysis.decisions):
            self.session.add(
                MeetingDecision(
                    summary_id=summary.id,
                    position=pos,
                    description=d.description,
                    certainty=d.certainty,
                    segment_refs=_refs(d.citations),
                )
            )
        for pos, a in enumerate(analysis.action_items):
            self.session.add(
                ActionItemRow(
                    summary_id=summary.id,
                    meeting_instance_id=instance_id,
                    position=pos,
                    description=a.description,
                    assignee_name=clip(a.assignee_name, 255),
                    assignee_email=lower_or_none(a.assignee_email),
                    due_date=a.due_date,
                    assignment_certainty=a.assignment_certainty,
                    segment_refs=_refs(a.citations),
                )
            )
        await self._flush()
        return summary

    async def get(self, summary_id: UUID) -> MeetingSummary | None:
        stmt = (
            select(MeetingSummary)
            .where(MeetingSummary.id == summary_id)
            .execution_options(populate_existing=True)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()

    async def get_latest(self, instance_id: UUID) -> MeetingSummary | None:
        stmt = (
            select(MeetingSummary)
            .where(MeetingSummary.meeting_instance_id == instance_id)
            .order_by(MeetingSummary.revision.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).first()

    async def set_status(self, summary_id: UUID, status: str, *,
                         reviewed_by: str | None = None) -> None:
        now = self.now()
        values: dict[str, object] = {"status": SummaryStatus(status), "updated_at": now}
        if reviewed_by is not None:
            values["reviewed_by"] = reviewed_by.strip().lower()
            values["reviewed_at"] = now
        stmt = (
            update(MeetingSummary)
            .where(MeetingSummary.id == summary_id)
            .values(**values)
            .returning(MeetingSummary.id)
            .execution_options(synchronize_session="fetch")
        )
        if (await self.session.execute(stmt)).first() is None:
            raise NotFoundError(f"summary {summary_id} not found")

    # ---- extras --------------------------------------------------------------------------
    async def list_decisions(self, summary_id: UUID) -> Sequence[MeetingDecision]:
        stmt = (
            select(MeetingDecision)
            .where(MeetingDecision.summary_id == summary_id)
            .order_by(MeetingDecision.position)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()

    async def list_action_items(self, summary_id: UUID) -> Sequence[ActionItemRow]:
        stmt = (
            select(ActionItemRow)
            .where(ActionItemRow.summary_id == summary_id)
            .order_by(ActionItemRow.position)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()
