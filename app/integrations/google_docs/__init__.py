"""Google Docs adapter (read Meet transcript documents)."""

from __future__ import annotations

from app.integrations.google_docs.client import DOCS_BASE, GoogleDocsClient, document_lines
from app.integrations.google_docs.parser import parse_transcript_lines

__all__ = ["DOCS_BASE", "GoogleDocsClient", "document_lines", "parse_transcript_lines"]
