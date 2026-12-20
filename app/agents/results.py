"""The tool results store of one assistant message: ids ``tr_1``, ``tr_2`` ...

Every tool call, successful or not, is stored here under the next id. The
id is what ties the answer together:

* the model cites it in the Facts section of the brief;
* render_table, render_chart and render_dashboard reference it, and the
  server fills the block's values from the stored data (app/agents/blocks.py);
* draw_annotations records the ids its evidence came from in the
  annotation's ``source``.

Two views of each result exist. ``data`` is what the tool produced, kept
for blocks and traceability (capped at ``MAX_STORED_BYTES``). The model
sees a compact view instead (capped at ``MAX_MODEL_BYTES``): long lists are
cut to their newest items with a note saying so, because a model reading
300 raw bars wastes context and invites it to do arithmetic it should leave
to the tools.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

MAX_STORED_BYTES: Final = 512 * 1024
MAX_MODEL_BYTES: Final = 12 * 1024
# Items of one list the model sees; the rest is summarised by a note.
MODEL_LIST_ITEMS: Final = 40
MAX_RESULTS_PER_MESSAGE: Final = 200
MAX_SUMMARY: Final = 300

Persist = Callable[["StoredResult"], None]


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


def compact(value: Any, *, items: int = MODEL_LIST_ITEMS, notes: list[str] | None = None) -> Any:
    """``value`` with every list longer than ``items`` cut to its newest ``items``.

    Lists are assumed oldest first (bars, swings, series), so the tail is
    the part worth reading. Each cut adds a note naming the key path.
    """
    collected = notes if notes is not None else []

    def walk(node: Any, path: str) -> Any:
        if isinstance(node, Mapping):
            return {k: walk(v, f"{path}.{k}" if path else str(k)) for k, v in node.items()}
        if isinstance(node, list):
            if len(node) > items:
                collected.append(
                    f"{path or 'result'}: showing the newest {items} of {len(node)} items"
                )
                node = node[-items:]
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
    """Results of one assistant message, in call order."""

    def __init__(self, *, persist: Persist | None = None, limit: int = MAX_RESULTS_PER_MESSAGE):
        self._results: dict[str, StoredResult] = {}
        self._persist = persist
        self._limit = limit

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
        result_id = f"tr_{len(self._results) + 1}"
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
        )
        self._results[result_id] = stored
        if self._persist is not None:
            self._persist(stored)
        return stored
