"""SQLAlchemy repositories implementing the persistence ports in ``app.domain.ports``."""

from app.database.repositories.audit import SqlAlchemyAuditRepository
from app.database.repositories.base import RepositoryOptions
from app.database.repositories.deliveries import (
    SqlAlchemyDeliveryRepository,
    delivery_idempotency_key,
    normalize_recipient,
)
from app.database.repositories.jobs import SqlAlchemyJobRepository
from app.database.repositories.meetings import SqlAlchemyMeetingRepository
from app.database.repositories.phone_sessions import SqlAlchemyPhoneSessionRepository
from app.database.repositories.subscriptions import SqlAlchemySubscriptionRepository
from app.database.repositories.summaries import SqlAlchemySummaryRepository
from app.database.repositories.transcripts import (
    SqlAlchemyTranscriptRepository,
    transcript_sha256,
)

__all__ = [
    "RepositoryOptions",
    "SqlAlchemyAuditRepository",
    "SqlAlchemyDeliveryRepository",
    "SqlAlchemyJobRepository",
    "SqlAlchemyMeetingRepository",
    "SqlAlchemyPhoneSessionRepository",
    "SqlAlchemySubscriptionRepository",
    "SqlAlchemySummaryRepository",
    "SqlAlchemyTranscriptRepository",
    "delivery_idempotency_key",
    "normalize_recipient",
    "transcript_sha256",
]
