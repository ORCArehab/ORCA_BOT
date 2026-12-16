"""Helpers shared by AI-layer tests (importable because pytest prepends this directory)."""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.domain.enums import AIProviderName, OperatingMode


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "environment": "test",
        "mode": OperatingMode.MOCK,
        "ai_provider": AIProviderName.MOCK,
        "ai_model": "mock-deterministic-v1",
        "ai_provider_allowlist": [AIProviderName.MOCK],
        "ai_timeout_seconds": 5.0,
        "ai_max_retries": 2,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


class FakeSecrets:
    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = values or {}
        self.requested: list[str] = []

    async def get_secret(self, name: str) -> str:
        self.requested.append(name)
        return self.values.get(name, "test-api-key-not-real")

    async def set_secret(self, name: str, value: str) -> None:
        self.values[name] = value


async def no_sleep(_: float) -> None:
    return None


def analysis_dict(**overrides: Any) -> dict[str, Any]:
    """A schema-valid MeetingAnalysisOutput payload referencing staff_meeting_clear refs."""
    data: dict[str, Any] = {
        "meeting_title": "Weekly Clinic Operations Staff Meeting",
        "meeting_purpose": "Weekly operations review",
        "executive_summary": "The team reviewed scheduling and supplies.",
        "discussion_topics": [{
            "title": "Scheduling template",
            "summary": "Template adoption and front desk feedback.",
            "citations": [{"segment_refs": ["T0002", "T0003"], "quote": None}],
        }],
        "decisions": [{
            "description": "Keep the new scheduling template and add a front desk guide.",
            "certainty": "EXPLICIT",
            "citations": [{"segment_refs": ["T0004"], "quote": "we agreed to keep the new "
                                                               "scheduling template"}],
        }],
        "suggestions": ["Revisit the parking reimbursement policy."],
        "action_items": [{
            "description": "Write the one-page front desk guide.",
            "assignee_name": "Priya Shah",
            "due_date": "2027-01-15",
            "due_date_text": "by January 15, 2027",
            "assignment_certainty": "EXPLICIT",
            "citations": [{"segment_refs": ["T0005"], "quote": None}],
        }],
        "unresolved_questions": ["Should the parking policy be revisited?"],
        "follow_up_recommendations": [],
        "uncertainties": [],
    }
    data.update(overrides)
    return data


def action(description: str, refs: list[str], *, assignee: str | None = None,
           due: str | None = None, due_text: str | None = None,
           certainty: str = "EXPLICIT", **extra: Any) -> dict[str, Any]:
    return {
        "description": description, "assignee_name": assignee, "due_date": due,
        "due_date_text": due_text, "assignment_certainty": certainty,
        "citations": [{"segment_refs": refs, "quote": None}], **extra,
    }


class MockHTTP:
    """In-process transport for the provider SDKs (they use ``httpx2``, which respx does not
    patch). Responses are popped in order; an Exception instance is raised instead."""

    def __init__(self, *items: Any) -> None:
        import httpx2

        self._httpx2 = httpx2
        self.items = list(items)
        self.requests: list[Any] = []

    def _handle(self, request: Any) -> Any:
        self.requests.append(request)
        if not self.items:
            raise AssertionError("unexpected extra HTTP request")
        item = self.items.pop(0) if len(self.items) > 1 else self.items[0]
        if isinstance(item, Exception):
            raise item
        status, body, headers = item
        return self._httpx2.Response(status, json=body, headers=headers or {})

    def client(self) -> Any:
        return self._httpx2.AsyncClient(transport=self._httpx2.MockTransport(self._handle))

    def json(self, index: int = 0) -> Any:
        import json as _json

        return _json.loads(self.requests[index].content)

    @property
    def count(self) -> int:
        return len(self.requests)
