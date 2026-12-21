"""Rich output tools: tables, inline charts and dashboards from stored results.

The model sends a spec that references result ids, paths and columns; the
server fills every value from the stored results (app/agents/blocks.py),
saves the block and the runner tells the browser where to fetch its HTML.
A spec that does not resolve comes back as a failed call with hints.
"""

from __future__ import annotations

from app.agents import blocks
from app.agents.blocks import BlockRecord, BlockSpecError, ChartSpec, DashboardSpec, TableSpec
from app.agents.env import ToolEnv, ToolError, ToolOutput


def _save(env: ToolEnv, record: BlockRecord) -> ToolOutput:
    if env.save_block is None:
        raise ToolError("blocks cannot be saved in this context")
    block_id = env.save_block(record)
    env.block_ids.append(block_id)
    env.emit(
        "block",
        {
            "block_id": block_id,
            "kind": record.kind,
            "html_url": f"/api/chat/blocks/{block_id}",
        },
    )
    return ToolOutput(
        {"block_id": block_id, "kind": record.kind, "title": record.title},
        summary=f"{record.kind} block shown: {record.title}",
    )


def _catalog(env: ToolEnv) -> object:
    if env.catalog is not None:
        return env.catalog
    from app.services.indicator_catalog import get_catalog

    return get_catalog()


def _spec_error(exc: BlockSpecError) -> ToolError:
    return ToolError(exc.message, hints=exc.hints)


async def render_table(env: ToolEnv, spec: TableSpec) -> ToolOutput:
    """Show a table in the chat, filled from a stored tool result.

    Reference rows by result id and path, and pick the columns; never type
    values yourself.

    Args:
        spec: The table: title, result_id, path to a list of rows, columns.
    """
    try:
        record = blocks.build_table(spec, env.store)
    except BlockSpecError as exc:
        raise _spec_error(exc) from exc
    return _save(env, record)


async def render_chart(env: ToolEnv, spec: ChartSpec) -> ToolOutput:
    """Show an inline chart in the chat: bars from a get_ohlcv result, optional
    indicator series from compute_indicator results and this answer's drawings.

    Args:
        spec: The chart: title, bars_result_id, indicators, which annotations to overlay.
    """
    try:
        record = blocks.build_chart(
            spec, env.store, catalog=_catalog(env), annotation_ids=env.annotations_created
        )
    except BlockSpecError as exc:
        raise _spec_error(exc) from exc
    return _save(env, record)


async def render_dashboard(env: ToolEnv, spec: DashboardSpec) -> ToolOutput:
    """Show a small dashboard: stat tiles, up to 3 tables and up to 2 charts.

    Every tile value comes from a stored result by result id and path.

    Args:
        spec: The dashboard: title, tiles, optional tables and charts.
    """
    try:
        record = blocks.build_dashboard(
            spec, env.store, catalog=_catalog(env), annotation_ids=env.annotations_created
        )
    except BlockSpecError as exc:
        raise _spec_error(exc) from exc
    return _save(env, record)


TOOLS = (render_table, render_chart, render_dashboard)
