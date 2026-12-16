"""``AuditLogger`` implementation.

* Details are sanitised before persistence: content-bearing keys (transcript, summary, text,
  prompt, body, …) are **dropped** (their names are recorded under ``_removed_keys``), then
  credentials/PHI-like patterns are scrubbed by :func:`app.security.redaction.redact`
  (e-mail addresses kept intact for accountability — audit rows are access-controlled).
* Each record is written in its own short transaction (``async with uow_factory()``) so an
  audit write never rolls back, or is rolled back by, the caller's business transaction.
* A structured log line (``orca.audit`` logger) is emitted for every record, so audit events
  also reach Cloud Logging even if the DB write fails.
* Failure to audit never propagates to the caller; it is logged at ERROR.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Final

from app.domain.models import AuditRecord
from app.domain.ports import Clock, UnitOfWorkFactory
from app.security.redaction import redact

logger = logging.getLogger(__name__)
audit_log = logging.getLogger("orca.audit")

_MAX_DETAILS_BYTES: Final = 8_192
_MAX_TARGET: Final = 512
_MAX_ACTOR: Final = 320

# Content keys that must never appear in audit details (checked at every nesting level).
FORBIDDEN_CONTENT_KEYS: Final[frozenset[str]] = frozenset(
    {"transcript", "transcript_text", "transcripts", "segments", "entries", "content",
     "contents", "text", "body", "html", "html_body", "text_body", "prompt", "system_prompt",
     "user_content", "summary", "executive_summary", "analysis", "discussion_topics",
     "decisions", "action_items", "quote", "messages", "completion", "output", "notes",
     "cards_v2"}
)


def _norm(key: object) -> str:
    return str(key).strip().lower().replace("-", "_").replace(" ", "_")


def strip_content_keys(value: Any, removed: list[str], *, path: str = "") -> Any:
    """Recursively drop forbidden content keys; record dotted paths of removed keys."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            dotted = f"{path}.{key}" if path else key
            if _norm(k) in FORBIDDEN_CONTENT_KEYS:
                removed.append(dotted)
                continue
            out[key] = strip_content_keys(v, removed, path=dotted)
        return out
    if isinstance(value, list | tuple):
        return [strip_content_keys(v, removed, path=path) for v in value]
    return value


def sanitize_details(details: dict[str, Any]) -> dict[str, Any]:
    removed: list[str] = []
    stripped = strip_content_keys(details, removed)
    cleaned = redact(stripped, mask_emails=False)
    if not isinstance(cleaned, dict):  # pragma: no cover - redact preserves dicts
        cleaned = {"value": cleaned}
    if removed:
        cleaned["_removed_keys"] = sorted(set(removed))
    encoded = json.dumps(cleaned, default=str)
    if len(encoded.encode("utf-8")) > _MAX_DETAILS_BYTES:
        cleaned = {"_truncated": True, "_keys": sorted(cleaned)[:50]}
    return cleaned


def _clip(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    text = redact(value, mask_emails=False)
    text = text if isinstance(text, str) else str(text)
    return text[:limit]


class AuditService:
    """Redacting, never-raising ``AuditLogger``."""

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory | None,
        clock: Clock,
        *,
        request_id_getter: Any = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._request_id_getter = request_id_getter

    def sanitize(self, record: AuditRecord) -> AuditRecord:
        actor = _clip(record.actor, _MAX_ACTOR) or "unknown"
        return record.model_copy(
            update={
                "actor": actor,
                "target": _clip(record.target, _MAX_TARGET),
                "details": sanitize_details(dict(record.details)),
                "occurred_at": record.occurred_at or self._clock.now(),
            }
        )

    async def record(self, record: AuditRecord) -> None:
        try:
            safe = self.sanitize(record)
        except Exception as exc:  # pragma: no cover - sanitize is defensive
            logger.error("audit sanitize failed", extra={"error_type": type(exc).__name__})
            return
        request_id = self._current_request_id()
        audit_log.info(
            "audit %s",
            safe.action.value,
            extra={
                "audit_action": safe.action.value,
                "audit_actor": safe.actor,
                "audit_target": safe.target,
                "meeting_instance_id": str(safe.meeting_instance_id)
                if safe.meeting_instance_id else None,
                "audit_details": safe.details,
                "request_id": request_id,
            },
        )
        if self._uow_factory is None:
            return
        try:
            async with self._uow_factory() as uow:
                await uow.audit.append(safe, request_id=request_id)
                await uow.commit()
        except Exception as exc:
            logger.error(
                "audit write failed",
                extra={"audit_action": safe.action.value, "error_type": type(exc).__name__},
            )

    def _current_request_id(self) -> str | None:
        getter = self._request_id_getter
        if getter is None:
            try:  # Agent 1's request context
                from app.core.request_context import get_request_id

                getter = get_request_id
            except Exception:  # pragma: no cover - module owned by Agent 1
                getter = None
        if getter is None:
            return None
        try:
            value = getter()
        except Exception:
            return None
        return str(value)[:64] if value else None
