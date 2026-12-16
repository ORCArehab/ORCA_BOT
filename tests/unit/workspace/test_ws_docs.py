from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx

from app.core.exceptions import AuthorizationError
from app.integrations.google_common.client import GoogleApiClient
from app.integrations.google_docs.client import DOCS_BASE, GoogleDocsClient, document_lines
from app.integrations.google_docs.parser import parse_transcript_lines

DOC_ID = "1SyntheticTranscriptDoc_abc"

SAMPLE = [
    "Synthetic weekly sync - 2026/12/15 09:00 PST - Transcript",
    "Attendees",
    "Alex Rivera, Jamie Chen, Partner Person",
    "Transcript",
    "00:00:00",
    "Alex Rivera: Good morning everyone.",
    "Let's start with the agenda.",
    "Jamie Chen: Sounds good: I have two items.",
    "00:05:00",
    "Partner Person: Quick question about timing.",
    "Meeting ended after 00:31:12 👋",
    "This editable transcript was computer generated and might contain errors. People can "
    "also change the text after it was created.",
]


def test_parser_handles_meet_layout() -> None:
    base = datetime(2026, 12, 15, 17, tzinfo=UTC)
    segs = parse_transcript_lines(SAMPLE, base_time=base)
    assert [s.ref for s in segs] == ["T0001", "T0002", "T0003"]
    assert [s.speaker for s in segs] == ["Alex Rivera", "Jamie Chen", "Partner Person"]
    assert segs[0].text == "Good morning everyone. Let's start with the agenda."
    assert segs[1].text == "Sounds good: I have two items."
    assert segs[0].start_time == base
    assert segs[2].start_time == base + timedelta(minutes=5)


def test_parser_without_markers_and_without_base_time() -> None:
    segs = parse_transcript_lines(["Some header line", "Alex Rivera: Hi", "", "Jamie Chen: Yo"])
    assert [s.speaker for s in segs] == ["Alex Rivera", "Jamie Chen"]
    assert segs[0].start_time is None


def test_parser_empty() -> None:
    assert parse_transcript_lines([]) == []


def _para(text: str) -> dict[str, Any]:
    return {"paragraph": {"elements": [{"textRun": {"content": text}}]}}


@respx.mock
async def test_client_reads_tabs(api: GoogleApiClient) -> None:
    doc = {"documentId": DOC_ID, "tabs": [{"documentTab": {"body": {"content": [
        _para("Transcript\n"), _para("00:00:00\n"), _para("Alex Rivera: Hello\n"),
        {"table": {"tableRows": [{"tableCells": [{"content": [_para("Jamie Chen: Hi\n")]}]}]}},
    ]}}, "childTabs": []}]}
    route = respx.get(f"{DOCS_BASE}/documents/{DOC_ID}").mock(
        return_value=httpx.Response(200, json=doc))
    segs = await GoogleDocsClient(api).get_document_segments(DOC_ID)
    assert [s.text for s in segs] == ["Hello", "Hi"]
    assert route.calls.last.request.url.params["includeTabsContent"] == "true"


def test_document_lines_legacy_body() -> None:
    doc = {"body": {"content": [_para("a\nb\n"), {"sectionBreak": {}}, _para("c")]}}
    assert document_lines(doc) == ["a", "b", "c"]


@respx.mock
async def test_client_403(api: GoogleApiClient) -> None:
    respx.get(f"{DOCS_BASE}/documents/{DOC_ID}").mock(return_value=httpx.Response(403))
    with pytest.raises(AuthorizationError):
        await GoogleDocsClient(api).get_document_segments(DOC_ID)


async def test_client_rejects_bad_id(api: GoogleApiClient) -> None:
    with pytest.raises(ValueError, match="document id"):
        await GoogleDocsClient(api).get_document_segments("../../etc")
