"""Arithmetic on closed integer ranges [start, end], used for cache coverage.

Everything here is pure and works on any integer unit; the cache uses epoch
seconds aligned to IST day boundaries. Ranges are closed, so [1, 5] and
[6, 9] are adjacent and merge into [1, 9].
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple


class Span(NamedTuple):
    start: int
    end: int

    def covers(self, value: int) -> bool:
        return self.start <= value <= self.end

    @property
    def length(self) -> int:
        return self.end - self.start + 1


class CoverageSpan(NamedTuple):
    start: int
    end: int
    is_final: bool


def _valid(spans: Iterable[tuple[int, int]]) -> list[Span]:
    out: list[Span] = []
    for start, end in spans:
        if end < start:
            raise ValueError(f"range end {end} is before start {start}")
        out.append(Span(int(start), int(end)))
    return out


def merge(spans: Iterable[tuple[int, int]]) -> list[Span]:
    """Union of ``spans`` as sorted, disjoint, non-adjacent spans."""
    ordered = sorted(_valid(spans))
    merged: list[Span] = []
    for span in ordered:
        if merged and span.start <= merged[-1].end + 1:
            last = merged[-1]
            merged[-1] = Span(last.start, max(last.end, span.end))
        else:
            merged.append(span)
    return merged


def subtract(spans: Iterable[tuple[int, int]], remove: Iterable[tuple[int, int]]) -> list[Span]:
    """Parts of ``spans`` not covered by ``remove`` (sorted, merged)."""
    result: list[Span] = []
    cutters = merge(remove)
    for span in merge(spans):
        cursor = span.start
        for cut in cutters:
            if cut.end < cursor:
                continue
            if cut.start > span.end:
                break
            if cut.start > cursor:
                result.append(Span(cursor, cut.start - 1))
            cursor = max(cursor, cut.end + 1)
            if cursor > span.end:
                break
        if cursor <= span.end:
            result.append(Span(cursor, span.end))
    return result


def gaps(start: int, end: int, covered: Iterable[tuple[int, int]]) -> list[Span]:
    """Sub-ranges of [start, end] that no span in ``covered`` touches."""
    return subtract([(start, end)], covered)


def intersect(spans: Iterable[tuple[int, int]], window: tuple[int, int]) -> list[Span]:
    """Parts of ``spans`` inside ``window``."""
    lo, hi = window
    out = [Span(max(s.start, lo), min(s.end, hi)) for s in merge(spans)]
    return [s for s in out if s.start <= s.end]


def chunk(span: tuple[int, int], size: int) -> list[Span]:
    """Split ``span`` into consecutive pieces of at most ``size`` units."""
    if size <= 0:
        raise ValueError("chunk size must be positive")
    start, end = _valid([span])[0]
    pieces: list[Span] = []
    cursor = start
    while cursor <= end:
        stop = min(cursor + size - 1, end)
        pieces.append(Span(cursor, stop))
        cursor = stop + 1
    return pieces


def merge_coverage(spans: Iterable[tuple[int, int, bool]]) -> list[CoverageSpan]:
    """Merge coverage spans; where final and non-final overlap, final wins.

    Final spans are never refetched, so letting them absorb overlapping tail
    spans avoids pointless refetches. Adjacent spans of different finality
    stay separate so the tail can still be refreshed on its own.
    """
    items = list(spans)
    final = merge((s, e) for s, e, f in items if f)
    tail = subtract([(s, e) for s, e, f in items if not f], final)
    out = [CoverageSpan(s.start, s.end, True) for s in final]
    out += [CoverageSpan(s.start, s.end, False) for s in tail]
    return sorted(out)


def replace_range(
    existing: Iterable[tuple[int, int, bool]],
    fetched: tuple[int, int],
    *,
    is_final: bool,
) -> list[CoverageSpan]:
    """Coverage after refetching ``fetched``: the new span replaces what it overlaps.

    Unlike ``merge_coverage``, a refetched range takes the new finality even
    over an older final span, because the broker has just answered for it.
    """
    kept: list[tuple[int, int, bool]] = []
    for start, end, final in existing:
        for part in subtract([(start, end)], [fetched]):
            kept.append((part.start, part.end, final))
    kept.append((fetched[0], fetched[1], is_final))
    return merge_coverage(kept)
