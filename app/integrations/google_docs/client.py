"""Google Docs API v1 adapter (``documents.readonly``) for Meet transcript Docs.

``GET https://docs.googleapis.com/v1/documents/{documentId}?includeTabsContent=true``
Text is extracted from ``body.content[].paragraph.elements[].textRun.content`` (and, for
tabbed documents, ``tabs[].documentTab.body``). Document text is never logged.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Sequence
from typing import Any
from urllib.parse import quote

from app.domain.models import TranscriptSegment
from app.integrations.google_common.client import GoogleApiClient
from app.integrations.google_docs.parser import parse_transcript_lines

logger = logging.getLogger(__name__)

DOCS_BASE = "https://docs.googleapis.com/v1"
_DOC_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,200}$")


def _paragraph_text(paragraph: dict[str, Any]) -> str:
    parts: list[str] = []
    for el in paragraph.get("elements") or []:
        if isinstance(el, dict):
            run = el.get("textRun")
            if isinstance(run, dict) and isinstance(run.get("content"), str):
                parts.append(run["content"])
    return "".join(parts)


def _iter_body(content: object) -> Iterator[str]:
    if not isinstance(content, list):
        return
    for el in content:
        if not isinstance(el, dict):
            continue
        if isinstance(el.get("paragraph"), dict):
            yield from _paragraph_text(el["paragraph"]).splitlines()
        elif isinstance(el.get("table"), dict):
            for row in el["table"].get("tableRows") or []:
                for cell in (row or {}).get("tableCells") or []:
                    yield from _iter_body((cell or {}).get("content"))


def _iter_tabs(tabs: object) -> Iterator[str]:
    if not isinstance(tabs, list):
        return
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        doc_tab = tab.get("documentTab")
        if isinstance(doc_tab, dict):
            yield from _iter_body((doc_tab.get("body") or {}).get("content"))
        yield from _iter_tabs(tab.get("childTabs"))


def document_lines(doc: dict[str, Any]) -> list[str]:
    if isinstance(doc.get("tabs"), list) and doc["tabs"]:
        return list(_iter_tabs(doc["tabs"]))
    return list(_iter_body((doc.get("body") or {}).get("content")))


class GoogleDocsClient:
    """``DocsClient`` implementation."""

    def __init__(self, api: GoogleApiClient) -> None:
        self._api = api

    async def get_document_segments(self, document_id: str) -> Sequence[TranscriptSegment]:
        if not _DOC_ID_RE.match(document_id):
            raise ValueError("invalid document id")
        doc = await self._api.get_json(f"{DOCS_BASE}/documents/{quote(document_id, safe='')}",
                                       params={"includeTabsContent": "true"})
        segments = parse_transcript_lines(document_lines(doc))
        logger.info("docs_transcript_parsed", extra={"segment_count": len(segments)})
        return segments
