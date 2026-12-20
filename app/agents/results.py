"""The tool results store of one assistant message: ids ``tr_1``, ``tr_2`` ...

Every tool call, successful or not, is stored here under the next id. Ids
are numbered per chat session, not per message: the runner starts each
message's store after the highest id the session already used. Agno replays
earlier turns (their tool payloads and answers citing their ids) into the
model's context, so a per-message counter would let an old ``tr_2`` resolve
to a different result of the current turn; with session numbering an old id
simply is not in the current store, and render specs or Facts citing it are
refused or left unverified. The id is what ties the answer together:

* the model cites it in the Facts section of the brief;
* render_table, render_chart and render_dashboard reference it, and the
  server fills the block's values from the stored data (app/agents/blocks.py);
* draw_annotations records the ids its evidence came from in the
  annotation's ``source``.

Two views of each result exist. ``data`` is what the tool produced, kept
for blocks and traceability (capped at ``MAX_STORED_BYTES``). The model
sees a compact view instead (capped at ``MAX_MODEL_BYTES``): long lists are
cut with a note saying so, because a model reading 300 raw bars wastes
context and invites it to do arithmetic it should leave to the tools. Only
lists known to be oldest first (bars, swings, zones, series) keep their
newest items; any other list keeps its first items under a neutral note,
because "the newest" of a catalogue or an evidence list means nothing.

Each result also has a ``kind`` (app/agents/tool_kinds.py): only ``data``
results count as evidence for Facts, drawings and render blocks.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from app.agents.tool_kinds import ResultKind, kind_of

MAX_STORED_BYTES: Final = 512 * 1024
MAX_MODEL_BYTES: Final = 12 * 1024
# Items of one list the model sees; the rest is summarised by a note.
MODEL_LIST_ITEMS: Final = 40
MAX_RESULTS_PER_MESSAGE: Final = 200
MAX_SUMMARY: Final = 300

Persist = Callable[["StoredResult"], None]

RESULT_PREFIX: Final = "tr_"
# Keys whose lists are oldest first, so the tail is the part worth reading.
# Every list under an indicator's ``outputs`` is a time series too.
TIME_ORDERED_KEYS: Final[frozenset[str]] = frozenset(
    {"bars", "swings", "last_swings", "zones", "series", "time", "values", "candles", "recent"}
)
_SERIES_PARENTS: Final[frozenset[str]] = frozenset({"outputs", "recent"})


def result_number(result_id: Any) -> int | None:
    """The n of a ``tr_<n>`` id, or None for anything else."""
    if not isinstance(result_id, str) or not result_id.startswith(RESULT_PREFIX):
        return None
    digits = result_id[len(RESULT_PREFIX) :]
    return int(digits) if digits.isdigit() else None


def json_safe(value: Any, *, depth: int = 0) -> Any:
    """Plain JSON types only: NaN and infinity become None, unknown objects text."""
    if depth > 40:
        return None
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): json_safe(v, depth=depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v, depth=depth + 1) for v in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return json_safe(model_dump(mode="json"), depth=depth + 1)
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return json_safe(to_dict(), depth=depth + 1)
    try:
        number = float(value)  # numpy scalars
    except (TypeError, ValueError):
        return str(value)
    return number if math.isfinite(number) else None


def encoded_size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def _time_ordered(path: str) -> bool:
    parts = path.split(".") if path else []
    if not parts:
        return False
    return parts[-1] in TIME_ORDERED_KEYS or (len(parts) >= 2 and parts[-2] in _SERIES_PARENTS)


def compact(value: Any, *, items: int = MODEL_LIST_ITEMS, notes: list[str] | None = None) -> Any:
    """``value`` with every list longer than ``items`` cut to ``items`` entries.

    A list under a key known to be oldest first (TIME_ORDERED_KEYS, and
    indicator outputs) keeps its newest entries; any other list keeps its
    first entries with a neutral note, so nothing claims to be "the newest"
    of a list that has no time order. Each cut adds a note naming the path.
    """
    collected = notes if notes is not None else []

    def walk(node: Any, path: str) -> Any:
        if isinstance(node, Mapping):
            return {k: walk(v, f"{path}.{k}" if path else str(k)) for k, v in node.items()}
        if isinstance(node, list):
            if len(node) > items:
                where = path or "result"
                if _time_ordered(path):
                    collected.append(f"{where}: showing the newest {items} of {len(node)} items")
                    node = node[-items:]
                else:
                    collected.append(
                        f"{where}: showing the first {items} of {len(node)} items; narrow the "
                        "request (a filter, a category or a search) to see the others"
                    )
                    node = node[:items]
            return [walk(v, path) for v in node]
        return node

    return walk(value, "")


def _shrink(value: Any, limit: int) -> tuple[Any, list[str]]:
    """Cut lists harder until ``value`` fits in ``limit`` bytes (or give up to a note)."""
    notes: list[str] = []
    items = MODEL_LIST_ITEMS
    view = compact(value, items=items, notes=notes)
    while encoded_size(view) > limit and items > 2:
        items = max(2, items // 2)
        notes = []
        view = compact(value, items=items, notes=notes)
    if encoded_size(view) > limit:
        return None, [*notes, "the result is too large to show; reference it by id in a block"]
    return view, notes


@dataclass(slots=True)
class StoredResult:
    result_id: str
    tool: str
    args: dict[str, Any]
    ok: bool
    summary: str
    data: Any
    truncated: bool = False
    model_view: Any = None
    notes: list[str] = field(default_factory=list)
    kind: ResultKind = "action"

    @property
    def is_evidence(self) -> bool:
        """A successful data result: may back a Fact, a drawing or a block."""
        return self.ok and self.kind == "data"

    def model_payload(self) -> str:
        """The JSON string the model receives for this call."""
        body: dict[str, Any] = {"result_id": self.result_id, "ok": self.ok}
        if self.summary:
            body["summary"] = self.summary
        view = self.model_view if self.model_view is not None else self.data
        shown, notes = _shrink(view, MAX_MODEL_BYTES)
        if self.ok:
            body["data"] = shown
        else:
            # Errors carry their message and hints as data; keep them whole
            # when they fit, they are what the model needs to fix the call.
            body["error"] = shown
        all_notes = [*self.notes, *notes]
        if self.truncated:
            all_notes.append("the stored result was cut to the size cap")
        if all_notes:
            body["notes"] = all_notes
        return json.dumps(body, separators=(",", ":"), allow_nan=False)


class ToolResultStore:
    """Results of one assistant message, in call order.

    ``start`` is the highest id number the chat session already used: the
    first result here is ``tr_<start + 1>`` (see the module docstring).
    """

    def __init__(
        self,
        *,
        persist: Persist | None = None,
        limit: int = MAX_RESULTS_PER_MESSAGE,
        start: int = 0,
    ):
        self._results: dict[str, StoredResult] = {}
        self._persist = persist
        self._limit = limit
        self._start = max(0, int(start))

    def __len__(self) -> int:
        return len(self._results)

    def __contains__(self, result_id: object) -> bool:
        return result_id in self._results

    @property
    def full(self) -> bool:
        return len(self._results) >= self._limit

    def get(self, result_id: str) -> StoredResult | None:
        return self._results.get(result_id)

    def all(self) -> list[StoredResult]:
        return list(self._results.values())

    def evidence_ids(self) -> list[str]:
        """Ids of the successful data results, in call order."""
        return [r.result_id for r in self._results.values() if r.is_evidence]

    def add(
        self,
        tool: str,
        args: Mapping[str, Any],
        *,
        ok: bool,
        data: Any,
        summary: str = "",
        model_view: Any = None,
        notes: list[str] | None = None,
    ) -> StoredResult:
        if self.full:
            raise OverflowError(f"at most {self._limit} tool results per message")
        result_id = f"{RESULT_PREFIX}{self._start + len(self._results) + 1}"
        safe = json_safe(data)
        truncated = False
        if encoded_size(safe) > MAX_STORED_BYTES:
            safe, cut_notes = _shrink(safe, MAX_STORED_BYTES)
            truncated = True
            notes = [*(notes or []), *cut_notes]
        stored = StoredResult(
            result_id=result_id,
            tool=tool,
            args=json_safe(dict(args)),
            ok=ok,
            summary=" ".join(str(summary).split())[:MAX_SUMMARY],
            data=safe,
            truncated=truncated,
            model_view=json_safe(model_view) if model_view is not None else None,
            notes=list(notes or []),
            kind=kind_of(tool),
        )
        self._results[result_id] = stored
        if self._persist is not None:
            self._persist(stored)
        return stored
