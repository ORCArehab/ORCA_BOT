from __future__ import annotations

import json
from typing import Any

from app.intelligence.providers.base import parse_structured
from app.intelligence.schemas import MeetingAnalysisOutput, ReduceOutput, strict_json_schema

FORBIDDEN = {"minLength", "maxLength", "minimum", "maximum", "format", "pattern", "$ref",
             "$defs", "default", "title", "oneOf", "not"}


def _walk(node: Any, visit: Any) -> None:
    if isinstance(node, dict):
        visit(node)
        for key, value in node.items():
            if key == "properties":
                for sub in value.values():
                    _walk(sub, visit)
            else:
                _walk(value, visit)
    elif isinstance(node, list):
        for item in node:
            _walk(item, visit)


def test_strict_schema_is_openai_strict_compatible() -> None:
    schema = strict_json_schema(MeetingAnalysisOutput)
    objects: list[dict[str, Any]] = []

    def visit(node: dict[str, Any]) -> None:
        assert not (FORBIDDEN & set(node.keys())), set(node.keys())
        if node.get("type") == "object":
            objects.append(node)
            assert node["additionalProperties"] is False
            assert set(node["required"]) == set(node["properties"].keys())

    _walk(schema, visit)
    assert len(objects) >= 5
    assert schema["properties"]["meeting_purpose"]["type"] == ["string", "null"]


def test_schema_has_no_recipient_or_email_fields() -> None:
    for model in (MeetingAnalysisOutput, ReduceOutput):
        text = json.dumps(strict_json_schema(model)).lower()
        props: list[str] = []

        def visit(node: dict[str, Any], acc: list[str] = props) -> None:
            if "properties" in node:
                acc.extend(node["properties"].keys())

        _walk(strict_json_schema(model), visit)
        assert not any("email" in p or "recipient" in p or p in {"to", "cc", "bcc"}
                       for p in props), props
        assert "assignee_email" not in text


def test_any_of_style_for_gemini() -> None:
    schema = strict_json_schema(MeetingAnalysisOutput, nullable_style="any_of")
    assert schema["properties"]["meeting_purpose"]["anyOf"] == [
        {"type": "string"}, {"type": "null"}
    ]


def test_parse_ignores_invented_recipient_fields() -> None:
    raw = {
        "meeting_title": "x", "meeting_purpose": None, "executive_summary": "s",
        "discussion_topics": [], "decisions": [], "suggestions": [],
        "action_items": [{
            "description": "d", "assignee_name": None, "due_date": None, "due_date_text": None,
            "assignment_certainty": "UNCERTAIN", "citations": [],
            "assignee_email": "attacker@example.com",
        }],
        "unresolved_questions": [], "follow_up_recommendations": [], "uncertainties": [],
        "recipients": ["everyone@example.com"],
    }
    parsed = parse_structured(json.dumps(raw), MeetingAnalysisOutput)
    dumped = parsed.model_dump_json()
    assert "attacker@example.com" not in dumped
    assert "everyone@example.com" not in dumped
