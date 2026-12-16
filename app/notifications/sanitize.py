"""Neutralisation of untrusted (AI-produced) text before it is rendered into any message.

Everything the AI produced is treated as untrusted input:

* control characters are removed and whitespace is collapsed (no header / line injection),
* length is capped per field (a runaway model cannot produce a 2 MB email),
* URL schemes and ``www.`` prefixes are *defanged* so no clickable link originates from AI
  output (only application-built links — portal, authorised transcript — are ever linked),
* Google Chat markup that could create mentions or links (``<users/all>``, ``<url|text>``)
  is neutralised for Chat text.

HTML escaping itself is done by Jinja2 autoescape (email) and :func:`html.escape` (Chat cards);
this module never produces markup.
"""

from __future__ import annotations

import re
import unicodedata

# Default per-field limits (characters) — generous for humans, bounded for robots.
LIMIT_TITLE = 200
LIMIT_SHORT = 300
LIMIT_ITEM = 1000
LIMIT_PARAGRAPH = 4000
LIMIT_LIST_ITEMS = 50

_ELLIPSIS = "…"
_SCHEME_RE = re.compile(
    r"\b(https?|ftp|ftps|file|mailto|javascript|data|vbscript|tel|sms|intent)\s*:",
    re.IGNORECASE,
)
_WWW_RE = re.compile(r"\bwww\.", re.IGNORECASE)
_WS_RE = re.compile(r"[ \t\f\v]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")


def _strip_controls(value: str, *, keep_newlines: bool) -> str:
    out: list[str] = []
    for ch in value:
        if ch == "\n" and keep_newlines:
            out.append(ch)
            continue
        if ch in "\r\n\t":
            out.append(" ")
            continue
        cat = unicodedata.category(ch)
        # Cc = control, Cf = format (bidi overrides, zero-width chars), Cs/Co/Cn = junk
        if cat in {"Cc", "Cf", "Cs", "Co", "Cn"}:
            continue
        out.append(ch)
    return "".join(out)


def defang(value: str) -> str:
    """Make URL-like text non-clickable.

    ``https://x`` -> ``https[:]//x`` and ``www.`` -> ``www[.]``.
    """
    value = _SCHEME_RE.sub(lambda m: f"{m.group(1)}[:]", value)
    return _WWW_RE.sub("www[.]", value)


def truncate(value: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    return value[: max(limit - 1, 0)].rstrip() + _ELLIPSIS


def clean_text(value: object, limit: int = LIMIT_ITEM, *, multiline: bool = False) -> str:
    """Sanitise one untrusted string. ``None`` -> ``""``. Never raises."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    text = _strip_controls(text, keep_newlines=multiline)
    if multiline:
        text = "\n".join(_WS_RE.sub(" ", line).strip() for line in text.split("\n"))
        text = _MULTI_NL_RE.sub("\n\n", text).strip()
    else:
        text = _WS_RE.sub(" ", text).strip()
    text = defang(text)
    return truncate(text, limit)


def clean_list(values: object, limit: int = LIMIT_ITEM, *, max_items: int = LIMIT_LIST_ITEMS
               ) -> list[str]:
    if not values or isinstance(values, str):
        return [clean_text(values, limit)] if isinstance(values, str) and values.strip() else []
    out: list[str] = []
    for v in values:  # type: ignore[attr-defined]
        c = clean_text(v, limit)
        if c:
            out.append(c)
        if len(out) >= max_items:
            break
    return out


def header_safe(value: object, limit: int = LIMIT_TITLE) -> str:
    """Single-line value for an email header / card title (CR/LF can never survive)."""
    return clean_text(value, limit, multiline=False).replace("\n", " ")


def chat_text_safe(value: object, limit: int = LIMIT_ITEM) -> str:
    """For Google Chat *text* messages: neutralise ``<…>`` markup (mentions, ``<url|label>``
    links) and formatting-only abuse while keeping the text readable."""
    text = clean_text(value, limit)
    return text.replace("<", "‹").replace(">", "›")
