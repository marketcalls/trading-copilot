"""Phase 3 review fixes in a real browser (opt in with ``uv run pytest -m browser``).

Each test works on its own symbol so state never leaks between tests; each
docstring names the review finding it guards.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.browser.conftest import Session, confirm_modal
from tests.browser.helpers import (
    api,
    by_tool,
    layer_annotations,
    open_workspace,
    popover,
    run_demo,
    screen_points,
    select_drawing,
    server_annotations,
    wait_annotations,
    wait_chart_ready,
)

pytestmark = pytest.mark.browser

VIEW = "document.querySelectorAll('[data-testid=ws-chart]')[{idx}].copilotView"


def _path_endswith(suffix: str) -> Any:
    return lambda r: r.url.split("?")[0].endswith(suffix)


def _announce(page: Any) -> None:
    page.evaluate(
        "() => document.body.dispatchEvent(new CustomEvent('copilot:annotations-changed'))"
    )


def test_untouched_old_anchor_keeps_its_time_when_the_other_handle_moves(
    session: Session,
) -> None:
    """Findings 1, 10, 23: only moved anchors are sent as moved; old ones load in."""
    page = session.page
    open_workspace(page, session.server.base_url, "TATASTEEL", tf="1h")
    loaded = page.evaluate(f"() => {VIEW.format(idx=0)}.loader.bars")
    oldest_loaded = loaded[0]["time"]
    # A 1h bar about three weeks back, well before the default 10-day window.
    status, older = api(
        page,
        "GET",
        f"/api/bars?symbol=TATASTEEL&exchange=NSE&interval=1h"
        f"&from={oldest_loaded - 25 * 86400}&to={oldest_loaded - 15 * 86400}",
    )
    assert status == 200 and older, older
    first, second = older[0], loaded[-6]
    status, body = api(
        page,
        "POST",
        "/api/chart/annotations/propose",
        {
            "symbol": "TATASTEEL",
            "exchange": "NSE",
            "timeframe": "1h",
            "annotations": [
                {
                    "tool": "trendline",
                    "semantic": "trend_up",
                    "label": "Old pivot to recent",
                    "points": [
                        {"time": first["time"], "price": first["low"]},
                        {"time": second["time"], "price": second["low"]},
                    ],
                }
            ],
        },
    )
    assert status == 201 and not body["rejected"], body
    line = body["created"][0]
    _announce(page)
    wait_annotations(page, 1)
    # The chart pages older bars in until the old anchor sits on a loaded bar.
    page.wait_for_function(
        f"(t) => {VIEW.format(idx=0)}.loader.bars[0].time <= t", arg=first["time"]
    )
    handle = screen_points(page, line["id"])[1]
    page.mouse.click(handle["x"], handle["y"])
    popover(page).wait_for()
    with page.expect_response(_path_endswith(f"{line['id']}/edit")) as info:
        page.mouse.move(handle["x"], handle["y"])
        page.mouse.down()
        page.mouse.move(handle["x"], handle["y"] - 15, steps=4)
        page.mouse.move(handle["x"], handle["y"] - 30, steps=4)
        page.mouse.up()
    assert info.value.status == 200, info.value.text()
    sent = info.value.request.post_data_json["points"]
    stored = line["points"]
    assert sent[0] == {"time": stored[0]["time"], "price": stored[0]["price"]}
    saved = info.value.json()
    assert saved["points"][0] == stored[0]
    assert saved["points"][1]["price"] > stored[1]["price"]
    status, events = api(page, "GET", f"/api/chart/annotations/{line['id']}/events")
    diff = events["events"][-1]["diff"]["points"]
    assert diff[0]["delta_time_bars"] == 0 and diff[0]["delta_price"] == 0
    session.shot("15_old_anchor_kept")


def test_panel_action_message_is_not_wiped_by_a_self_refresh(session: Session) -> None:
    """Finding 12: the panel does not re-GET itself after its own answer."""
    session.console.expected.append("409")
    page = session.page
    open_workspace(page, session.server.base_url, "COALINDIA")
    body = run_demo(page)
    target = body["created"][0]
    row = page.locator(f"[data-annotation-id='{target['id']}']")
    row.wait_for()
    page.wait_for_load_state("networkidle")
    # Accepted elsewhere: the panel row still carries the old version.
    status, _ = api(page, "POST", f"/api/chart/annotations/{target['id']}/accept", {"version": 1})
    assert status == 200
    gets: list[str] = []
    page.on(
        "request",
        lambda r: gets.append(r.url) if "/api/chart/annotations/panel" in r.url else None,
    )
    with page.expect_response(_path_endswith(f"{target['id']}/accept")):
        row.locator("[data-testid=accept]").click()
    page.locator("#ws-panel .alert-error").wait_for()
    page.wait_for_timeout(900)
    assert page.locator("#ws-panel .alert-error").is_visible()
    assert gets == []


def test_grid_cell_is_the_active_timeframe_for_demo_and_panel(session: Session) -> None:
    """Findings 13, 29: a highlighted grid cell is what actions target."""
    page = session.page
    open_workspace(page, session.server.base_url, "ONGC", tf="75m")
    page.click("[data-layout=topdown_grid]")
    page.wait_for_function("() => document.querySelectorAll('[data-testid=ws-chart]').length === 4")
    # 75m is not in the stack: the first cell is active and the workspace follows.
    page.wait_for_function(
        "() => document.querySelector('[data-testid=ws-grid-cell][aria-current=true]')"
        "?.dataset.tf === 'M'"
    )
    assert page.input_value("[data-testid=ws-timeframe]") == "M"
    wait_chart_ready(page, 1, "W")
    page.locator("[data-testid=ws-grid-cell][data-tf=W]").click(position={"x": 60, "y": 60})
    page.wait_for_function(
        "() => document.querySelector('[data-testid=ws-grid-cell][aria-current=true]')"
        "?.dataset.tf === 'W'"
    )
    assert page.input_value("[data-testid=ws-timeframe]") == "W"
    assert page.input_value("#ws-panel-timeframe") == "W"
    assert "tf=W" in page.url
    with page.expect_response(lambda r: r.url.endswith("/api/chart/annotations/demo")) as info:
        page.click("[data-testid=ws-demo]")
    created = info.value.json()["created"]
    assert created and {a["timeframe"] for a in created} == {"W"}
    wait_annotations(page, len(created), 1)
    session.shot("16_grid_active_cell")


def test_tabs_follow_the_dropdown_and_the_dropdown_follows_the_tabs(session: Session) -> None:
    """Finding 20: the selected tab and the workspace timeframe are one value."""
    page = session.page
    open_workspace(page, session.server.base_url, "NTPC")
    page.click("[data-layout=topdown_tabs]")
    page.locator("[role=tab][aria-selected=true]").wait_for()
    assert page.inner_text("[role=tab][aria-selected=true]") == "D"
    page.select_option("[data-testid=ws-timeframe]", "1h")
    page.wait_for_function(
        "() => document.querySelector('[role=tab][aria-selected=true]')?.dataset.tf === '1h'"
    )
    wait_chart_ready(page, 0, "1h")
    page.locator("[role=tab][data-tf=W]").click()
    wait_chart_ready(page, 0, "W")
    assert page.input_value("[data-testid=ws-timeframe]") == "W"
    assert "tf=W" in page.url
    tab = page.locator("[role=tab][data-tf=W]")
    assert tab.get_attribute("aria-controls") == "ws-tabpanel"


def test_popover_conflict_is_reported_in_the_status_line(session: Session) -> None:
    """Finding 14: a 409 from the popover is never silent."""
    session.console.expected.append("409")
    page = session.page
    open_workspace(page, session.server.base_url, "POWERGRID")
    run_demo(page)
    target = by_tool(layer_annotations(page), "hline", "resistance")
    pop = select_drawing(page, target)
    status, _ = api(
        page,
        "POST",
        f"/api/chart/annotations/{target['id']}/reject",
        {"version": target["version"]},
    )
    assert status == 200
    with page.expect_response(_path_endswith(f"{target['id']}/accept")) as info:
        pop.get_by_role("button", name="Accept").click()
    assert info.value.status == 409
    page.wait_for_function(
        "() => document.querySelector('#ws-message').textContent.includes('Changed on the server')"
    )


def test_keyboard_opens_a_drawing_from_the_panel_and_escape_closes(session: Session) -> None:
    """Finding 22: panel rows are buttons; the dialog takes and returns focus."""
    page = session.page
    open_workspace(page, session.server.base_url, "BHARTIARTL")
    run_demo(page)
    target = by_tool(layer_annotations(page), "hline", "resistance")
    button = page.locator(f"[data-focus-annotation='{target['id']}']")
    button.wait_for()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(400)
    button = page.locator(f"[data-focus-annotation='{target['id']}']")
    button.focus()
    page.keyboard.press("Enter")
    popover(page).wait_for()
    page.wait_for_function(
        "() => document.querySelector('[data-testid=ws-popover]').contains(document.activeElement)"
    )
    assert page.evaluate("() => document.activeElement.textContent") == "Accept"
    page.keyboard.press("Escape")
    page.locator("[data-testid=ws-popover]").wait_for(state="hidden")
    assert page.evaluate(
        "(id) => document.activeElement?.getAttribute('data-focus-annotation') === id",
        target["id"],
    )


def test_typed_reject_reason_survives_a_reload(session: Session) -> None:
    """Finding 19: a re-render of the same drawing keeps the popover's state."""
    page = session.page
    open_workspace(page, session.server.base_url, "HINDALCO")
    run_demo(page)
    target = by_tool(layer_annotations(page), "hline", "support")
    pop = select_drawing(page, target)
    pop.get_by_role("button", name="Reject").click()
    pop.get_by_label("Reason for rejecting").fill("Too far from the last swing")
    with page.expect_response(lambda r: "/api/chart/annotations?" in r.url):
        _announce(page)
    page.wait_for_timeout(300)
    assert pop.get_by_label("Reason for rejecting").input_value() == "Too far from the last swing"
    assert pop.get_by_role("button", name="Confirm reject").is_visible()


def test_toolbar_clear_only_clears_the_active_timeframe(session: Session) -> None:
    """Findings 21, 28: Clear agent proposals has the panel's scope."""
    page = session.page
    open_workspace(page, session.server.base_url, "JSWSTEEL")
    run_demo(page)
    weekly = page.evaluate(
        """async () => {
          const r = await fetch('/api/bars?symbol=JSWSTEEL&exchange=NSE&interval=W');
          return (await r.json()).slice(-5)[0];
        }"""
    )
    status, body = api(
        page,
        "POST",
        "/api/chart/annotations/propose",
        {
            "symbol": "JSWSTEEL",
            "exchange": "NSE",
            "timeframe": "W",
            "annotations": [
                {
                    "tool": "hline",
                    "semantic": "support",
                    "points": [{"time": weekly["time"], "price": weekly["low"]}],
                    "visible_on": ["W"],
                }
            ],
        },
    )
    assert status == 201, body
    page.click("[data-testid=ws-clear]")
    with page.expect_response(lambda r: r.url.endswith("/clear-agent")) as info:
        confirm_modal(page, "Clear proposals")
    assert info.value.request.post_data_json["timeframe"] == "D"
    assert server_annotations(page, "JSWSTEEL", "D", include_rejected=False) == []
    remaining = server_annotations(page, "JSWSTEEL", "W", include_rejected=False)
    assert [a["timeframe"] for a in remaining] == ["W"]
    assert "on D" in page.inner_text("#ws-message")


def test_symbol_without_bars_explains_itself(session: Session) -> None:
    """Finding 18: an empty bars answer is a visible state, and Demo is off."""
    page = session.page
    page.goto(f"{session.server.base_url}/workspace?symbol=NOHISTORY&exchange=NSE&tf=D")
    error = page.locator("[data-testid=ws-chart-error-bars]")
    error.wait_for()
    text = error.inner_text()
    assert "NOHISTORY" in text
    page.wait_for_function("() => document.querySelector('[data-testid=ws-demo]').disabled")


def test_drawing_is_locked_while_its_correction_is_saving(session: Session) -> None:
    """Finding 11: no second drag (and no stale version) while an edit is in flight."""
    page = session.page
    open_workspace(page, session.server.base_url, "GRASIM")
    run_demo(page)
    zone = by_tool(layer_annotations(page), "zone")
    select_drawing(page, zone)
    corner = screen_points(page, zone["id"])[0]
    held: list[Any] = []
    page.route("**/edit*", lambda route: held.append(route))
    edits: list[str] = []
    page.on("request", lambda r: edits.append(r.url) if "/edit" in r.url else None)

    def drag(dy: int) -> None:
        page.mouse.move(corner["x"], corner["y"])
        page.mouse.down()
        page.mouse.move(corner["x"], corner["y"] + dy // 2, steps=4)
        page.mouse.move(corner["x"], corner["y"] + dy, steps=4)
        page.mouse.up()

    drag(-30)
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    assert len(held) == 1
    state = page.evaluate(
        """(id) => {
          const layer = document.querySelector('[data-testid=ws-chart]').copilotView.layer;
          return {pending: layer.pending.has(id), editable: layer.draw.get(id).policy.editable};
        }""",
        zone["id"],
    )
    assert state == {"pending": True, "editable": False}
    drag(-60)  # a second drag on the locked drawing sends nothing
    page.wait_for_timeout(500)
    assert len(edits) == 1
    with page.expect_response(_path_endswith(f"{zone['id']}/edit")) as info:
        held[0].continue_()
    assert info.value.status == 200
    page.wait_for_function(
        """(id) => {
          const layer = document.querySelector('[data-testid=ws-chart]').copilotView.layer;
          return !layer.pending.has(id) && layer.draw.get(id).policy.editable === true;
        }""",
        arg=zone["id"],
    )
    page.unroute("**/edit*")
