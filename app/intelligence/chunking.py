"""Token-aware transcript chunking on segment boundaries.

Segments are never split. Chunks are filled greedily up to ``budget_tokens`` (measured with the
provider's ``count_tokens`` on the rendered segment line). Consecutive chunks overlap by up to
``overlap_segments`` trailing segments (bounded to ~10% of the budget) so that a decision or
commitment spanning a boundary is seen in context; duplicates created by the overlap are
removed later by the dedupe guards. A single segment larger than the budget becomes its own
chunk (and is reported via ``oversized``).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from app.domain.models import TranscriptSegment
from app.intelligence.prompts.meeting_analysis_v1 import render_segment


@dataclass(frozen=True, slots=True)
class Chunk:
    index: int
    segments: tuple[TranscriptSegment, ...]
    tokens: int


@dataclass(frozen=True, slots=True)
class ChunkPlan:
    chunks: tuple[Chunk, ...]
    oversized: int


def chunk_segments(
    segments: Sequence[TranscriptSegment],
    *,
    budget_tokens: int,
    count_tokens: Callable[[str], int],
    overlap_segments: int = 2,
) -> ChunkPlan:
    if budget_tokens <= 0:
        raise ValueError("budget_tokens must be positive")
    costs = [count_tokens(render_segment(s)) + 1 for s in segments]
    overlap_cap = max(1, budget_tokens // 10)
    chunks: list[Chunk] = []
    oversized = 0
    i = 0
    n = len(segments)
    while i < n:
        start = i
        total = 0
        while i < n and (total + costs[i] <= budget_tokens or i == start):
            if i == start and costs[i] > budget_tokens:
                oversized += 1
            total += costs[i]
            i += 1
        chunks.append(Chunk(len(chunks), tuple(segments[start:i]), total))
        if i >= n:
            break
        # step back for overlap, but always make forward progress
        back = 0
        back_tokens = 0
        while (
            back < overlap_segments
            and i - back - 1 > start
            and back_tokens + costs[i - back - 1] <= overlap_cap
        ):
            back_tokens += costs[i - back - 1]
            back += 1
        i -= back
    return ChunkPlan(tuple(chunks), oversized)
