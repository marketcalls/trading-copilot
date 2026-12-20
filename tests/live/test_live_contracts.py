"""Opt-in live check of the current-month contract rule (pytest -m live).

NIFTY on NFO, through the read-only gateway only (expiry and symbol): the
resolved contract is NIFTY + the first still-running listed expiry + FUT,
OpenAlgo knows that exact symbol, and the underlying is NIFTY on
NSE_INDEX. The key comes from the same place as test_live_openalgo.py and is
never printed or written.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from app.services import contracts
from app.services.market_service import MarketService
from tests.live.test_live_openalgo import LiveTarget, live  # noqa: F401 (fixture)

pytestmark = pytest.mark.live


def test_live_nifty_current_month(live: LiveTarget) -> None:  # noqa: F811
    market = MarketService(live.gateway)
    now = datetime.now(UTC)
    listed = asyncio.run(market.get_expiries("NIFTY", "NFO", "futures"))["expiries"]
    running = contracts.running_expiries(listed, "NFO", now)
    assert running, f"no running NIFTY futures expiry in {listed}"

    pair = asyncio.run(contracts.resolve_pair(market, "NIFTY", "NSE_INDEX", now=now))
    assert pair is not None and pair.contract is not None
    contract = pair.contract
    print(f"\nNIFTY current month: {contract.symbol} (expiry {contract.expiry_label})")
    assert pair.underlying == {"symbol": "NIFTY", "exchange": "NSE_INDEX"}
    assert contract.exchange == "NFO" and contract.kind == "future"
    assert contract.symbol == contracts.future_symbol("NIFTY", running[0][0])
    assert contracts.split_future(contract.symbol) == ("NIFTY", running[0][0])
    info = asyncio.run(market.get_symbol_info(contract.symbol, "NFO"))
    assert str(info.get("symbol")).upper() == contract.symbol

    # From the contract side the same pair comes back.
    back = asyncio.run(contracts.resolve_pair(market, contract.symbol, "NFO", now=now))
    assert back is not None and back.viewing == "contract"
    assert back.contract is not None and back.contract.symbol == contract.symbol
