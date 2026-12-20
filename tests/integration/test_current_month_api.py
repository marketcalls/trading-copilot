"""GET /api/contracts/current-month and the Workspace line it fills (decision 15)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from tests.conftest import LoggedIn
from tests.unit.test_contracts import NIFTY

IST = timezone(timedelta(hours=5, minutes=30))


def _wire(admin_client: LoggedIn) -> None:
    state = admin_client.client.app.state  # type: ignore[attr-defined]
    state.market_service = NIFTY
    state.copilot_clock = lambda: datetime(2026, 12, 21, 12, 0, tzinfo=IST)
    if getattr(state, "gateway", None) is None:
        state.gateway = object()


def test_the_endpoint_returns_the_underlying_and_the_current_month(admin_client: LoggedIn) -> None:
    _wire(admin_client)
    got = admin_client.client.get(
        "/api/contracts/current-month", params={"symbol": "nifty", "exchange": "NSE_INDEX"}
    )
    assert got.status_code == 200, got.text
    pair = got.json()["pair"]
    assert pair["underlying"] == {"symbol": "NIFTY", "exchange": "NSE_INDEX"}
    assert pair["contract"]["symbol"] == "NIFTY29DEC26FUT"
    assert pair["contract"]["expiry_label"] == "29-DEC-26"


def test_no_rule_bad_input_and_signed_out(admin_client: LoggedIn) -> None:
    _wire(admin_client)
    option = admin_client.client.get(
        "/api/contracts/current-month",
        params={"symbol": "NIFTY29DEC2622500CE", "exchange": "NFO"},
    )
    assert option.status_code == 200 and option.json() == {"pair": None}
    bad = admin_client.client.get(
        "/api/contracts/current-month", params={"symbol": "<x>", "exchange": "NFO"}
    )
    assert bad.status_code == 400
    admin_client.client.cookies.clear()
    out = admin_client.client.get(
        "/api/contracts/current-month", params={"symbol": "NIFTY", "exchange": "NFO"}
    )
    assert out.status_code in (401, 303, 307)


def test_an_unexpected_failure_costs_only_the_line(admin_client: LoggedIn) -> None:
    """An OpenAlgo build without the expiry route must never turn into a 500."""
    _wire(admin_client)

    class Broken:
        async def get_expiries(self, *args: object) -> dict[str, object]:
            raise AttributeError("no expiry route")

    admin_client.client.app.state.market_service = Broken()  # type: ignore[attr-defined]
    got = admin_client.client.get(
        "/api/contracts/current-month", params={"symbol": "NIFTY", "exchange": "NSE_INDEX"}
    )
    assert got.status_code == 200
    assert got.json()["pair"] is None and got.json()["error"]


def test_the_workspace_has_the_contract_line(admin_client: LoggedIn) -> None:
    html = admin_client.client.get("/workspace").text
    assert 'id="ws-contract"' in html and 'data-testid="ws-contract"' in html
    js = admin_client.client.get("/static/js/workspace/contract.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
