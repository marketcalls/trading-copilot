"""Range gap and merge logic, with hypothesis property tests."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ranges import (
    CoverageSpan,
    Span,
    chunk,
    gaps,
    intersect,
    merge,
    merge_coverage,
    replace_range,
    subtract,
)


def test_merge_overlapping_and_adjacent() -> None:
    assert merge([(5, 9), (1, 3), (4, 4), (20, 25), (22, 30)]) == [Span(1, 9), Span(20, 30)]
    assert merge([]) == []


def test_merge_rejects_reversed_span() -> None:
    with pytest.raises(ValueError):
        merge([(5, 1)])


def test_gaps_examples() -> None:
    assert gaps(0, 100, []) == [Span(0, 100)]
    assert gaps(0, 100, [(0, 100)]) == []
    assert gaps(0, 100, [(10, 20), (50, 60)]) == [Span(0, 9), Span(21, 49), Span(61, 100)]
    assert gaps(10, 20, [(0, 12), (18, 40)]) == [Span(13, 17)]
    assert gaps(10, 20, [(30, 40)]) == [Span(10, 20)]


def test_chunk_examples() -> None:
    assert chunk((0, 9), 4) == [Span(0, 3), Span(4, 7), Span(8, 9)]
    assert chunk((5, 5), 10) == [Span(5, 5)]
    with pytest.raises(ValueError):
        chunk((0, 1), 0)


def test_intersect() -> None:
    assert intersect([(0, 10), (20, 30)], (5, 25)) == [Span(5, 10), Span(20, 25)]


def test_merge_coverage_final_wins_on_overlap() -> None:
    merged = merge_coverage([(0, 10, True), (5, 20, False), (21, 25, False)])
    assert merged == [CoverageSpan(0, 10, True), CoverageSpan(11, 25, False)]


def test_replace_range_takes_new_finality() -> None:
    existing = [(0, 10, True), (11, 20, False)]
    assert replace_range(existing, (11, 20), is_final=True) == [CoverageSpan(0, 20, True)]
    assert replace_range(existing, (8, 15), is_final=False) == [
        CoverageSpan(0, 7, True),
        CoverageSpan(8, 20, False),
    ]


# Property tests.

bounds = st.integers(min_value=0, max_value=400)
spans_st = st.lists(
    st.tuples(bounds, st.integers(min_value=0, max_value=60)).map(lambda t: (t[0], t[0] + t[1])),
    max_size=12,
)


def _points(spans: list[tuple[int, int]] | list[Span]) -> set[int]:
    return {p for s, e in spans for p in range(s, e + 1)}


@settings(max_examples=200, deadline=None)
@given(spans_st)
def test_merge_preserves_points_and_is_canonical(spans: list[tuple[int, int]]) -> None:
    merged = merge(spans)
    assert _points(merged) == _points(spans)
    for a, b in zip(merged, merged[1:], strict=False):
        assert a.end + 1 < b.start  # disjoint and not adjacent
    assert merge(merged) == merged  # idempotent


@settings(max_examples=200, deadline=None)
@given(bounds, st.integers(min_value=0, max_value=200), spans_st)
def test_gaps_complement_coverage(start: int, length: int, covered: list[tuple[int, int]]) -> None:
    end = start + length
    missing = gaps(start, end, covered)
    window = set(range(start, end + 1))
    assert _points(missing) == window - _points(covered)
    assert all(start <= s.start <= s.end <= end for s in missing)
    assert merge(missing) == missing


@settings(max_examples=200, deadline=None)
@given(spans_st, spans_st)
def test_subtract_matches_set_difference(
    a: list[tuple[int, int]], b: list[tuple[int, int]]
) -> None:
    assert _points(subtract(a, b)) == _points(a) - _points(b)


@settings(max_examples=150, deadline=None)
@given(bounds, st.integers(min_value=0, max_value=300), st.integers(min_value=1, max_value=50))
def test_chunks_tile_the_span(start: int, length: int, size: int) -> None:
    pieces = chunk((start, start + length), size)
    assert pieces[0].start == start and pieces[-1].end == start + length
    assert all(p.length <= size for p in pieces)
    assert all(a.end + 1 == b.start for a, b in zip(pieces, pieces[1:], strict=False))


cov_st = st.lists(
    st.tuples(bounds, st.integers(min_value=0, max_value=40), st.booleans()).map(
        lambda t: (t[0], t[0] + t[1], t[2])
    ),
    max_size=10,
)


@settings(max_examples=200, deadline=None)
@given(cov_st)
def test_merge_coverage_keeps_points_and_prefers_final(spans: list[tuple[int, int, bool]]) -> None:
    merged = merge_coverage(spans)
    assert _points([(s, e) for s, e, _ in merged]) == _points([(s, e) for s, e, _ in spans])
    final_points = _points([(s, e) for s, e, f in spans if f])
    assert _points([(s, e) for s, e, f in merged if f]) == final_points
    flat = sorted((s, e) for s, e, _ in merged)
    for a, b in zip(flat, flat[1:], strict=False):
        assert a[1] < b[0]  # no overlaps


@settings(max_examples=150, deadline=None)
@given(cov_st, bounds, st.integers(min_value=0, max_value=50), st.booleans())
def test_replace_range_covers_fetched_with_new_flag(
    spans: list[tuple[int, int, bool]], start: int, length: int, final: bool
) -> None:
    fetched = (start, start + length)
    result = replace_range(spans, fetched, is_final=final)
    fetched_points = set(range(fetched[0], fetched[1] + 1))
    flagged = _points([(s, e) for s, e, f in result if f == final])
    assert fetched_points <= flagged
    all_before = _points([(s, e) for s, e, _ in spans]) | fetched_points
    assert _points([(s, e) for s, e, _ in result]) == all_before
