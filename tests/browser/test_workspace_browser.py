"""Phase 3 workspace in a real browser: chart, agent proposals and the correction flow.

Opt in with ``uv run pytest -m browser``. Each test works on its own symbol,
so the annotations and chart state of one test never leak into another
although they share one server. See conftest.py for the server and the
console-error check every test ends with.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.browser.conftest import Session
from tests.browser.helpers import (
    JS_PAINTED_COLOURS,
    api,
    by_tool,
    drawings,
    layer_annotations,
    open_workspace,
    run_demo,
    screen_points,
    select_drawing,
    server_annotations,
    wait_annotations,
    wait_chart_ready,
)

pytestmark = pytest.mark.browser

RGBA = re.compile(r"^rgba\(\d+, \d+, \d+, 0?\.\d+\)$")
HEX = re.compile(r"^#[0-9a-f]{6}$", re.IGNORECASE)


def _ours(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Main drawings only (not the ':label' companions)."""
    return [d for d in items if not d["id"].endswith(":label")]


def _events(page: Any, annotation_id: str) -> list[dict[str, Any]]:
    status, body = api(page, "GET", f"/api/chart/annotations/{annotation_id}/events")
    assert status == 200, body
    return list(body["events"])


def test_chart_renders_candles_and_offers_no_drawing(session: Session) -> None:
    page = session.page
    open_workspace(page, session.server.base_url, "RELIANCE")
    bars = page.evaluate(
        "() => document.querySelector('[data-testid=ws-chart]').copilotView"
        ".chart.primaryBars().length"
    )
    assert bars > 100
    assert page.evaluate(JS_PAINTED_COLOURS, 0) > 20
    # No drawing toolbar or tool buttons anywhere on the page.
    assert page.locator("[data-tool], [aria-label*='drawing tool' i]").count() == 0
    for name in ("Trend line", "Rectangle", "Horizontal line", "Brush"):
        assert page.get_by_role("button", name=name).count() == 0
    # A drag across empty chart space draws nothing.
    box = page.locator("[data-testid=ws-chart]").bounding_box()
    page.mouse.move(box["x"] + 200, box["y"] + 150)
    page.mouse.down()
    page.mouse.move(box["x"] + 400, box["y"] + 250, steps=8)
    page.mouse.up()
    page.mouse.dblclick(box["x"] + 300, box["y"] + 200)
    assert drawings(page) == []
    assert server_annotations(page, "RELIANCE") == []
    session.shot("01_chart_candles")


def test_demo_proposals_render_dashed_with_ai_tag(session: Session) -> None:
    page = session.page
    open_workspace(page, session.server.base_url, "TCS")
    body = run_demo(page)
    created = body["created"]
    tools = {a["tool"] for a in created}
    assert {"hline", "zone", "trendline", "swing"} <= tools, tools
    assert all(a["author"] == "agent" and a["status"] == "proposed" for a in created)
    main = _ours(drawings(page))
    assert len(main) == len(created)
    for drawing in main:
        meta = drawing["props"]["copilot"]
        assert meta["status"] == "proposed" and meta["author"] == "agent"
        if drawing["tool"] != "copilot-swing":
            assert drawing["style"]["lineStyle"] == "dashed", drawing
        # Explicit, translucent colour: never the theme's default line colour.
        assert RGBA.match(drawing["style"]["color"]), drawing["style"]
    # The AI tag: on the zone's own text, on line companions, on swing markers.
    zone = next(d for d in main if d["tool"] == "rectangle")
    assert zone["text"]["value"].startswith("AI")
    labels = [d for d in drawings(page) if d["id"].endswith(":label")]
    assert labels and all(d["text"]["value"].startswith("AI") for d in labels)
    assert all(d["policy"]["selectable"] is False for d in labels)
    swings = [d for d in main if d["tool"] == "copilot-swing"]
    assert swings and all(d["props"]["ai"] is True for d in swings)
    # The side panel lists every proposal with its status and author.
    page.wait_for_function(
        "(n) => document.querySelectorAll('[data-testid=annotation-item]').length === n",
        arg=len(created),
    )
    items = page.locator("[data-testid=annotation-item]")
    for i in range(items.count()):
        assert items.nth(i).get_attribute("data-status") == "proposed"
        assert "AI" in items.nth(i).inner_text()
    session.shot("02_demo_proposals")


def test_popover_accept_and_reject_with_reason(session: Session) -> None:
    page = session.page
    open_workspace(page, session.server.base_url, "INFY")
    run_demo(page)
    items = layer_annotations(page)
    resistance = by_tool(items, "hline", "resistance")
    support = by_tool(items, "hline", "support")

    pop = select_drawing(page, resistance)
    assert "proposed" in pop.inner_text()
    session.shot("03_popover")
    with page.expect_response(
        lambda r: r.url.split("?")[0].endswith(f"{resistance['id']}/accept")
    ) as info:
        pop.get_by_role("button", name="Accept").click()
    assert info.value.status == 200
    page.wait_for_function(
        """(id) => document.querySelector('[data-testid=ws-chart]').copilotView
             .layer.draw.get(id)?.props.copilot.status === 'accepted'""",
        arg=resistance["id"],
    )
    accepted = next(d for d in drawings(page) if d["id"] == resistance["id"])
    assert accepted["style"]["lineStyle"] == "solid"
    assert HEX.match(accepted["style"]["color"]), accepted["style"]
    row = page.locator(f"[data-annotation-id='{resistance['id']}']")
    page.wait_for_function(
        """(id) => document.querySelector(`[data-annotation-id='${id}']`)
             ?.getAttribute('data-status') === 'accepted'""",
        arg=resistance["id"],
    )
    assert "accepted" in row.inner_text()
    session.shot("04_accepted")

    pop = select_drawing(page, support)
    pop.get_by_role("button", name="Reject").click()
    pop.get_by_label("Reason for rejecting").fill("Level is too far below the last swing")
    with page.expect_response(
        lambda r: r.url.split("?")[0].endswith(f"{support['id']}/reject")
    ) as info:
        pop.get_by_role("button", name="Confirm reject").click()
    assert info.value.status == 200
    page.wait_for_function(
        "(id) => !document.querySelector('[data-testid=ws-chart]').copilotView.layer.draw.get(id)",
        arg=support["id"],
    )
    assert all(not d["id"].startswith(support["id"]) for d in drawings(page))
    events = _events(page, support["id"])
    rejected = [e for e in events if e["kind"] == "rejected"]
    assert rejected and rejected[-1]["reason"] == "Level is too far below the last swing"
    assert rejected[-1]["actor"] == "human"

    # "Show rejected" brings it back, muted and not draggable.
    page.check("[data-testid=ws-show-rejected]")
    page.wait_for_function(
        "(id) => Boolean(document.querySelector('[data-testid=ws-chart]').copilotView"
        ".layer.draw.get(id))",
        arg=support["id"],
    )
    shown = next(d for d in drawings(page) if d["id"] == support["id"])
    assert shown["style"]["lineStyle"] == "dotted"
    assert shown["policy"]["editable"] is False
    page.wait_for_function(
        """(id) => document.querySelector(`[data-annotation-id='${id}']`)
             ?.getAttribute('data-status') === 'rejected'""",
        arg=support["id"],
    )
    session.shot("05_rejected_shown")


def test_drag_zone_edge_saves_an_edit_with_diff(session: Session) -> None:
    page = session.page
    open_workspace(page, session.server.base_url, "HDFCBANK")
    run_demo(page)
    zone = by_tool(layer_annotations(page), "zone")
    before = [dict(p) for p in zone["points"]]
    select_drawing(page, zone)
    corners = screen_points(page, zone["id"])
    # The lower corner (larger y) moves down by 40 px: the zone's low edge.
    low_index = 0 if corners[0]["y"] > corners[1]["y"] else 1
    start = corners[low_index]
    with page.expect_response(lambda r: r.url.split("?")[0].endswith(f"{zone['id']}/edit")) as info:
        page.mouse.move(start["x"], start["y"])
        page.mouse.down()
        page.mouse.move(start["x"], start["y"] + 20, steps=5)
        page.mouse.move(start["x"], start["y"] + 40, steps=5)
        page.mouse.up()
    response = info.value
    assert response.status == 200, response.text()
    sent = response.request.post_data_json
    assert set(sent) == {"version", "points"}
    assert all(set(p) == {"time", "price"} for p in sent["points"])
    saved = response.json()
    assert saved["status"] == "edited" and saved["version"] == zone["version"] + 1
    moved = saved["points"][low_index]
    original = before[low_index]
    assert moved["time"] == original["time"]
    drop = original["price"] - moved["price"]
    # 40 px down on a chart spanning a few hundred rupees: a few rupees, never zero.
    assert 0 < drop < 0.1 * original["price"], (original, moved)
    assert abs(round(moved["price"] / 0.05) * 0.05 - moved["price"]) < 1e-6
    assert saved["points"][1 - low_index] == before[1 - low_index] or (
        saved["points"][1 - low_index]["price"] == before[1 - low_index]["price"]
    )
    events = _events(page, zone["id"])
    edited = [e for e in events if e["kind"] == "edited"][-1]
    assert edited["actor"] == "human"
    assert edited["before"]["points"][low_index]["price"] == original["price"]
    assert edited["after"]["points"][low_index]["price"] == moved["price"]
    delta = edited["diff"]["points"][low_index]
    assert delta["delta_time_bars"] == 0
    assert delta["delta_price"] == pytest.approx(-drop, abs=1e-6)
    assert delta["delta_price_pct"] < 0
    assert delta["delta_atr"] is None or delta["delta_atr"] < 0
    page.wait_for_function(
        """(id) => document.querySelector(`[data-annotation-id='${id}']`)
             ?.getAttribute('data-status') === 'edited'""",
        arg=zone["id"],
    )
    session.shot("06_zone_edited")
    print(
        "zone edit",
        {
            "before": original,
            "after": moved,
            "diff": delta,
        },
    )


def test_version_conflict_rerenders_current_copy(session: Session) -> None:
    session.console.expected.append("409")
    page = session.page
    open_workspace(page, session.server.base_url, "SBIN")
    run_demo(page)
    target = by_tool(layer_annotations(page), "hline", "resistance")
    pop = select_drawing(page, target)
    # Another tab accepts it first: the chart still holds the old version.
    status, body = api(
        page,
        "POST",
        f"/api/chart/annotations/{target['id']}/accept",
        {"version": target["version"]},
    )
    assert status == 200, body
    with page.expect_response(
        lambda r: r.url.split("?")[0].endswith(f"{target['id']}/accept")
    ) as info:
        pop.get_by_role("button", name="Accept").click()
    assert info.value.status == 409
    conflict = info.value.json()
    assert conflict["annotation"]["status"] == "accepted"
    page.wait_for_function(
        """(id) => document.querySelector('[data-testid=ws-chart]').copilotView
             .layer.annotations.get(id)?.status === 'accepted'""",
        arg=target["id"],
    )
    drawing = next(d for d in drawings(page) if d["id"] == target["id"])
    assert drawing["style"]["lineStyle"] == "solid"
    assert drawing["props"]["copilot"]["version"] == conflict["annotation"]["version"]
    session.shot("07_conflict")

    # A drag posted with a stale version is refused and the drawing snaps back.
    # Let the reload the conflict announced finish first, so the chart then
    # holds a version that the next API call makes stale.
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(500)
    zone = by_tool(layer_annotations(page), "zone")
    status, body = api(
        page, "POST", f"/api/chart/annotations/{zone['id']}/accept", {"version": zone["version"]}
    )
    assert status == 200
    select_drawing(page, zone)
    corner = screen_points(page, zone["id"])[0]
    with page.expect_response(lambda r: r.url.split("?")[0].endswith(f"{zone['id']}/edit")) as info:
        page.mouse.move(corner["x"], corner["y"])
        page.mouse.down()
        page.mouse.move(corner["x"], corner["y"] - 30, steps=6)
        page.mouse.up()
    assert info.value.status == 409
    page.wait_for_function(
        """(id) => document.querySelector('[data-testid=ws-chart]').copilotView
             .layer.annotations.get(id)?.status === 'accepted'""",
        arg=zone["id"],
    )
    current = next(a for a in layer_annotations(page) if a["id"] == zone["id"])
    assert current["points"] == zone["points"]
    assert "changed on the server" in page.inner_text("#ws-message")


def test_modifier_gestures_and_keys_do_nothing(session: Session) -> None:
    page = session.page
    open_workspace(page, session.server.base_url, "ITC")
    body = run_demo(page)
    count = len(drawings(page))
    zone = by_tool(layer_annotations(page), "zone")

    # Delete, Backspace, copy, paste, duplicate and undo with a drawing selected.
    select_drawing(page, zone)
    page.locator("[data-testid=ws-chart] canvas").first.focus()
    for key in ("Delete", "Backspace", "Control+c", "Control+v", "Control+d", "Control+z"):
        page.keyboard.press(key)
    page.wait_for_timeout(500)
    assert len(drawings(page)) == count

    # Alt+drag on a drawing's body would drag a copy. With dragCopy off it
    # moves the zone itself; the demo zone ends near the newest bar, so the
    # move pushes its right edge past it, which the server refuses (a 400)
    # instead of clamping the edge back onto the last bar.
    session.console.expected.append("status of 400")
    corners = screen_points(page, zone["id"])
    mid = ((corners[0]["x"] + corners[1]["x"]) / 2, corners[0]["y"])
    page.keyboard.down("Alt")
    page.mouse.move(*mid)
    page.mouse.down()
    page.mouse.move(mid[0] + 60, mid[1] + 30, steps=8)
    page.mouse.up()
    page.keyboard.up("Alt")
    page.wait_for_timeout(500)
    assert len(drawings(page)) == count
    message = page.inner_text("#ws-message")
    if "not saved" in message:
        assert "after the newest bar" in message
        # Put back exactly where the server has it.
        current = next(a for a in layer_annotations(page) if a["id"] == zone["id"])
        assert current["points"] == zone["points"]

    # Ctrl+drag on empty space (box select) and Shift+click (temporary
    # measure). With both gestures off a drag on empty space just pans.
    box = page.locator("[data-testid=ws-chart]").bounding_box()
    empty = (box["x"] + 120, box["y"] + 60)
    page.keyboard.down("Control")
    page.mouse.move(*empty)
    page.mouse.down()
    page.mouse.move(empty[0] + 300, empty[1] + 200, steps=8)
    page.mouse.up()
    page.keyboard.up("Control")
    page.keyboard.down("Shift")
    page.mouse.click(*empty)
    page.keyboard.up("Shift")
    draw = "document.querySelector('[data-testid=ws-chart]').copilotView.layer.draw"
    # No box selection: at most the zone selected before stays selected.
    assert set(page.evaluate(f"() => {draw}.selection()")) <= {zone["id"]}
    assert page.evaluate(f"() => {draw}.measuring()") is False
    assert len(drawings(page)) == count

    stored = server_annotations(page, "ITC")
    assert len(stored) == len(body["created"])
    assert all(a["deleted"] is False for a in stored)
    session.shot("08_gestures_ignored")


def test_timeframe_switch_reloads_bars_and_filters_visible_on(session: Session) -> None:
    page = session.page
    open_workspace(page, session.server.base_url, "WIPRO")
    bars = page.evaluate(
        "() => document.querySelector('[data-testid=ws-chart]').copilotView.loader.bars"
    )
    a, b = bars[-30], bars[-10]
    status, body = api(
        page,
        "POST",
        "/api/chart/annotations/propose",
        {
            "symbol": "WIPRO",
            "exchange": "NSE",
            "timeframe": "D",
            "annotations": [
                {
                    "tool": "hline",
                    "semantic": "support",
                    "label": "Daily only",
                    "points": [{"time": a["time"], "price": a["low"]}],
                    "visible_on": ["D"],
                },
                {
                    "tool": "hline",
                    "semantic": "resistance",
                    "label": "Every timeframe",
                    "points": [{"time": b["time"], "price": b["high"]}],
                    "visible_on": None,
                },
            ],
        },
    )
    assert status == 201 and not body["rejected"], body
    page.evaluate(
        "() => document.body.dispatchEvent(new CustomEvent('copilot:annotations-changed'))"
    )
    wait_annotations(page, 2)

    seen: dict[str, list[str]] = {}
    for tf in ("W", "75m", "D"):
        with page.expect_response(
            lambda r, tf=tf: "/api/bars" in r.url and f"interval={tf}" in r.url
        ) as info:
            page.select_option("[data-testid=ws-timeframe]", tf)
        assert info.value.status == 200
        wait_chart_ready(page, 0, tf)
        expected = 2 if tf == "D" else 1
        wait_annotations(page, expected)
        seen[tf] = sorted(x["label"] for x in layer_annotations(page))
        if tf == "75m":
            loaded = page.evaluate(
                "() => document.querySelector('[data-testid=ws-chart]').copilotView.loader.bars"
            )
            # 75m on NSE: 09:15, 10:30, 11:45, 13:00, 14:15 IST.
            minutes = {(bar["time"] + 19800) % 86400 // 60 for bar in loaded}
            assert minutes <= {555, 630, 705, 780, 855}, minutes
            session.shot("09_timeframe_75m")
    assert seen == {
        "W": ["Every timeframe"],
        "75m": ["Every timeframe"],
        "D": ["Daily only", "Every timeframe"],
    }
    assert "tf=D" in page.url


def _add_indicator(page: Any, search: str, title: str, period: int) -> None:
    page.click("#ws-ind-toggle")
    page.fill("[data-ind-search]", search)
    page.locator("[data-ind-results] button", has_text=title).first.click()
    page.locator("[data-ind-form]").wait_for(state="visible")
    page.fill("#ws-p-period", str(period))
    with page.expect_response(
        lambda r: r.url.endswith("/api/chart/indicators") and r.request.method == "POST"
    ) as info:
        page.get_by_role("button", name="Add to chart").click()
    assert info.value.status == 201, info.value.text()
    # The picker closes once the series are drawn.
    page.locator("#ws-ind-picker").wait_for(state="hidden")


def test_indicators_ema_overlay_and_rsi_pane(session: Session) -> None:
    page = session.page
    open_workspace(page, session.server.base_url, "MARUTI")
    _add_indicator(page, "ema", "Exponential Moving Average", 20)
    _add_indicator(page, "rsi", "Relative Strength Index", 14)
    page.wait_for_function(
        """() => {
          const v = document.querySelector('[data-testid=ws-chart]').copilotView;
          return v.indicatorRenderer.series.length === 2 && v.chart.panes().length === 2;
        }"""
    )
    info = page.evaluate(
        """() => {
          const v = document.querySelector('[data-testid=ws-chart]').copilotView;
          return v.indicatorRenderer.series.map((s) => ({
            pane: s.paneIndex ?? null, points: s.data ? s.data().length : null,
          }));
        }"""
    )
    assert len(info) == 2
    chips = page.locator("[data-testid=ws-ind-chip]")
    assert chips.count() == 2
    # Chips list every parameter value, the source column included.
    assert re.match(r"ema \(.*\b20\)", chips.nth(0).inner_text())
    assert re.match(r"rsi \(.*\b14\)", chips.nth(1).inner_text())
    status, body = api(page, "GET", "/api/chart/indicators?symbol=MARUTI&exchange=NSE")
    assert status == 200
    ids = {i["name"]: i["id"] for i in body["indicators"]}
    status, series = api(page, "GET", f"/api/chart/indicators/{ids['rsi']}/series?timeframe=D")
    assert status == 200
    assert series["outputs"][0]["pane"] == "pane"
    values = [p["value"] for p in series["outputs"][0]["data"] if p["value"] is not None]
    assert values and all(0 <= v <= 100 for v in values)
    status, series = api(page, "GET", f"/api/chart/indicators/{ids['ema']}/series?timeframe=D")
    assert series["outputs"][0]["pane"] == "overlay"
    session.shot("10_indicators")


def test_topdown_tabs_and_grid_show_the_stack(session: Session) -> None:
    page = session.page
    open_workspace(page, session.server.base_url, "LT")
    page.click("[data-layout=topdown_tabs]")
    tabs = page.locator("[role=tab]")
    tabs.first.wait_for()
    assert [tabs.nth(i).inner_text() for i in range(tabs.count())] == ["M", "W", "D", "1H"]
    for i, code in enumerate(["M", "W", "D", "1h"]):
        tabs.nth(i).click()
        wait_chart_ready(page, 0, code)
        if code == "W":
            session.shot("11_topdown_tabs_W")
    page.click("[data-layout=topdown_grid]")
    page.wait_for_function("() => document.querySelectorAll('[data-testid=ws-chart]').length === 4")
    for idx, code in enumerate(["M", "W", "D", "1h"]):
        wait_chart_ready(page, idx, code)
        # Painting follows the data on the next animation frame.
        page.wait_for_function(f"(idx) => ({JS_PAINTED_COLOURS})(idx) > 10", arg=idx)
    session.shot("12_topdown_grid")


def test_theme_switch_keeps_agent_colours_explicit(session: Session) -> None:
    page = session.page
    open_workspace(page, session.server.base_url, "AXISBANK")
    run_demo(page)
    light = {d["id"]: d["style"]["color"] for d in _ours(drawings(page))}
    page.emulate_media(color_scheme="dark")
    page.wait_for_function("() => document.documentElement.classList.contains('dark')")
    page.wait_for_function(
        """(ids) => {
          const v = document.querySelector('[data-testid=ws-chart]').copilotView;
          return v.layer.theme === 'dark';
        }""",
        arg=list(light),
    )
    dark = {d["id"]: d["style"]["color"] for d in _ours(drawings(page))}
    assert set(dark) == set(light)
    for key, colour in dark.items():
        assert RGBA.match(colour) or HEX.match(colour), colour
        assert colour != light[key]
    session.shot("13_dark_theme")
    page.emulate_media(color_scheme="light")


def test_reload_restores_layout_timeframe_and_annotations(session: Session) -> None:
    page = session.page
    open_workspace(page, session.server.base_url, "BAJFINANCE")
    body = run_demo(page)
    first = body["created"][0]
    status, _ = api(
        page, "POST", f"/api/chart/annotations/{first['id']}/accept", {"version": first["version"]}
    )
    assert status == 200
    with page.expect_response(lambda r: r.url.endswith("/api/chart/state")):
        page.select_option("[data-testid=ws-timeframe]", "W")
    wait_chart_ready(page, 0, "W")
    with page.expect_response(lambda r: r.url.endswith("/api/chart/state")):
        page.click("[data-layout=topdown_grid]")
    page.wait_for_function("() => document.querySelectorAll('[data-testid=ws-chart]').length === 4")

    page.goto(f"{session.server.base_url}/workspace?symbol=BAJFINANCE&exchange=NSE")
    page.wait_for_function("() => document.querySelectorAll('[data-testid=ws-chart]').length === 4")
    assert page.get_attribute("[data-layout=topdown_grid]", "aria-pressed") == "true"
    assert page.input_value("[data-testid=ws-timeframe]") == "W"
    # The D chart of the grid shows the demo proposals again, the accepted one solid.
    wait_chart_ready(page, 2, "D")
    wait_annotations(page, len(body["created"]), 2)
    restored = {d["id"]: d for d in drawings(page, 2)}
    assert restored[first["id"]]["style"]["lineStyle"] == "solid"
    session.shot("14_reload_restored")
