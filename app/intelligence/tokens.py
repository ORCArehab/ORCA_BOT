"""Offline token estimation.

No tokenizer packages are installed, and calling provider token-counting endpoints would send
transcript text over the network just to count it. We therefore use a conservative
approximation (~4 characters per token for English, rounded up, plus a small per-line
overhead). Real providers may override ``count_tokens`` if a local tokenizer is available.
"""

from __future__ import annotations

import math

CHARS_PER_TOKEN = 4.0


def approx_token_count(text: str) -> int:
    if not text:
        return 0
    newlines = text.count("\n")
    return math.ceil(len(text) / CHARS_PER_TOKEN) + newlines // 4
