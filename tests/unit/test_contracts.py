"""The underlying and its current-month contract (docs/phase0-research.md, decision 15).

Fixture data only: a fake market answers the gateway's expiry, symbol and
search calls. Covered: the expiry parsing and symbol shapes, the expiry-day
rollover after the contract's own session close (NFO 15:45, MCX 23:55 IST),
the exact base match (GOLD never becomes GOLDM), PERPFUT first on CRYPTO,
which side of the pair a chart symbol is, the endpoint and the agent tool.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import pytest

from app.adapters.openalgo.errors import GatewayError
from app.agents.env import bind_tool
from app.agents.tools import market as market_tools
from app.services import contracts

IST = timezone(timedelta(hours=5, minutes=30))


def ist(y: int, m: int, d: int, hh: int = 12, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=IST)


@dataclass
class FakeMarket:
    """Expiries per (base, exchange) and the symbols OpenAlgo knows."""

    expiries: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    known: dict[tuple[str, str], str] = field(default_factory=dict)  # -> instrument type
    search_rows: list[dict[str, Any]] = field(default_factory=list)
    calls: list[tuple[str, Any]] = field(default_factory=list)

    async def get_expiries(
        self, symbol: str, exchange: str, instrument_type: str
    ) -> dict[str, Any]:
        self.calls.append(("expiry", (symbol, exchange, instrument_type)))
        return {"expiries": list(self.expiries.get((symbol, exchange), []))}

    async def get_symbol_info(self, symbol: str, exchange: str) -> dict[str, Any]:
        self.calls.append(("symbol", (symbol, exchange)))
        kind = self.known.get((symbol, exchange))
        if kind is None:
            raise GatewayError("http_error", f"Symbol {symbol} not found in exchange {exchange}")
        return {"symbol": symbol, "exchange": exchange, "instrument_type": kind}

    async def search_symbol(self, query: str, exchange: str | None = None) -> dict[str, Any]:
        self.calls.append(("search", (query, exchange)))
        return {"results": list(self.search_rows)}


NIFTY = FakeMarket(
    expiries={("NIFTY", "NFO"): ["25-JAN-27", "29-DEC-26", "23-FEB-27"]},
    known={
        ("NIFTY29DEC26FUT", "NFO"): "FUT",
        ("NIFTY25JAN27FUT", "NFO"): "FUT",
        ("NIFTY23FEB27FUT", "NFO"): "FUT",
    },
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# Pure helpers.


@pytest.mark.parametrize(
    "text,expected",
    [
        ("29-DEC-26", date(2026, 12, 29)),
        ("29-Dec-26", date(2026, 12, 29)),
        ("29DEC26", date(2026, 12, 29)),
        ("29-DEC-2026", date(2026, 12, 29)),
        ("2026-12-29", date(2026, 12, 29)),
        ("not a date", None),
        ("", None),
    ],
)
def test_parse_expiry(text: str, expected: date | None) -> None:
    assert contracts.parse_expiry(text) == expected


def test_future_symbols_round_trip() -> None:
    assert contracts.future_symbol("NIFTY", date(2026, 12, 29)) == "NIFTY29DEC26FUT"
    assert contracts.future_symbol("M&M", date(2027, 1, 5)) == "M&M05JAN27FUT"
    assert contracts.split_future("NIFTY29DEC26FUT") == ("NIFTY", date(2026, 12, 29))
    assert contracts.split_future("NIFTYNXT5029DEC26FUT") == ("NIFTYNXT50", date(2026, 12, 29))
    assert contracts.split_future("NIFTY") is None
    assert contracts.split_future("BTCUSDFUT") is None
    assert contracts.split_future("NIFTY29XYZ26FUT") is None


def test_on_expiry_day_the_contract_stays_current_until_its_session_closes() -> None:
    expiry = date(2026, 12, 29)
    assert contracts.still_running(expiry, "NFO", ist(2026, 12, 28, 23, 59))
    assert contracts.still_running(expiry, "NFO", ist(2026, 12, 29, 15, 44))
    assert not contracts.still_running(expiry, "NFO", ist(2026, 12, 29, 15, 45))
    # MCX trades to 23:55, so the same afternoon it is still current there.
    assert contracts.still_running(expiry, "MCX", ist(2026, 12, 29, 20, 0))
    assert not contracts.still_running(expiry, "MCX", ist(2026, 12, 29, 23, 55))
    assert not contracts.still_running(expiry, "NFO", ist(2026, 12, 30, 9, 0))
    # A UTC moment is read in IST: 10:20 UTC is 15:50 IST, after the NFO close.
    assert not contracts.still_running(expiry, "NFO", datetime(2026, 12, 29, 10, 20, tzinfo=UTC))


def test_expiry_zero_is_never_taken_blindly() -> None:
    # Unsorted, with an already expired date first.
    labels = ["24-DEC-26", "25-JAN-27", "29-DEC-26", "junk"]
    got = contracts.running_expiries(labels, "NFO", ist(2026, 12, 26))
    assert [d.isoformat() for d, _ in got] == ["2026-12-29", "2027-01-25"]


@pytest.mark.parametrize(
    "symbol,exchange,expected",
    [
        ("RELIANCE", "NSE", ("RELIANCE", "NFO", "underlying")),
        ("NIFTY", "NSE_INDEX", ("NIFTY", "NFO", "underlying")),
        ("SENSEX", "BSE_INDEX", ("SENSEX", "BFO", "underlying")),
        ("NIFTY", "NFO", ("NIFTY", "NFO", "underlying")),
        ("NIFTYNXT50", "NFO", ("NIFTYNXT50", "NFO", "underlying")),
        ("GOLD", "MCX", ("GOLD", "MCX", "underlying")),
        ("NIFTY29DEC26FUT", "NFO", ("NIFTY", "NFO", "contract")),
        ("BTCUSD", "CRYPTO", ("BTCUSD", "CRYPTO", "underlying")),
        ("BTCUSDFUT", "CRYPTO", ("BTCUSD", "CRYPTO", "contract")),
        ("NIFTY29DEC2622500CE", "NFO", None),
        ("USDINR", "NCDEX", None),
    ],
)
def test_which_side_a_chart_symbol_is(symbol: str, exchange: str, expected: Any) -> None:
    assert contracts.side_of(symbol, exchange) == expected


# The calls.


def test_nifty_resolves_to_the_nearest_running_future() -> None:
    contract = run(contracts.current_month(NIFTY, "NIFTY", "NFO", now=ist(2026, 12, 21)))
    assert contract is not None
    assert (contract.symbol, contract.expiry, contract.expiry_label) == (
        "NIFTY29DEC26FUT",
        "2026-12-29",
        "29-DEC-26",
    )
    assert contract.expires_today is False and contract.kind == "future"


def test_expiry_day_rolls_only_after_the_close() -> None:
    before = run(contracts.current_month(NIFTY, "NIFTY", "NFO", now=ist(2026, 12, 29, 15, 0)))
    assert before is not None and before.symbol == "NIFTY29DEC26FUT" and before.expires_today
    after = run(contracts.current_month(NIFTY, "NIFTY", "NFO", now=ist(2026, 12, 29, 16, 0)))
    assert after is not None and after.symbol == "NIFTY25JAN27FUT" and not after.expires_today


def test_gold_never_becomes_goldm() -> None:
    # The expiry list mixes in a GOLDM date (as a loose base match could):
    # GOLD03JAN27FUT does not exist, so the exact-base GOLD05FEB27FUT is used.
    market = FakeMarket(
        expiries={("GOLD", "MCX"): ["03-JAN-27", "05-FEB-27"]},
        known={("GOLDM03JAN27FUT", "MCX"): "FUT", ("GOLD05FEB27FUT", "MCX"): "FUT"},
    )
    contract = run(contracts.current_month(market, "GOLD", "MCX", now=ist(2026, 12, 21)))
    assert contract is not None and contract.symbol == "GOLD05FEB27FUT"
    assert not any(c == ("symbol", ("GOLDM03JAN27FUT", "MCX")) for c in market.calls)


def test_no_listed_future_gives_none() -> None:
    market = FakeMarket(expiries={("SBIN", "BFO"): []})
    assert run(contracts.current_month(market, "SBIN", "BFO", now=ist(2026, 12, 21))) is None
    assert run(contracts.current_month(market, "SBIN", "NSE", now=ist(2026, 12, 21))) is None


def test_crypto_prefers_the_perpetual() -> None:
    market = FakeMarket(known={("BTCUSDFUT", "CRYPTO"): "PERPFUT"})
    contract = run(contracts.current_month(market, "BTCUSD", "CRYPTO", now=ist(2026, 12, 21)))
    assert contract is not None
    assert (contract.symbol, contract.kind, contract.expiry) == ("BTCUSDFUT", "perpetual", None)
    assert not any(name == "search" for name, _ in market.calls)


def test_crypto_without_a_perpetual_takes_the_nearest_dated_future_of_the_same_base() -> None:
    rows = [
        {"symbol": "BTCUSDT27DEC26FUT", "exchange": "CRYPTO", "instrument_type": "FUT"},
        {"symbol": "BTCUSD26MAR27FUT", "exchange": "CRYPTO", "instrument_type": "FUT"},
        {"symbol": "BTCUSD25DEC26FUT", "exchange": "CRYPTO", "instrument_type": "FUT"},
        {"symbol": "BTCUSD18DEC26FUT", "exchange": "CRYPTO", "instrument_type": "FUT"},
        {"symbol": "BTCUSD25DEC2690000CE", "exchange": "CRYPTO", "instrument_type": "CE"},
    ]
    market = FakeMarket(search_rows=rows)
    contract = run(contracts.current_month(market, "BTCUSD", "CRYPTO", now=ist(2026, 12, 21)))
    assert contract is not None and contract.symbol == "BTCUSD25DEC26FUT"
    assert contract.kind == "future"


def test_the_pair_names_the_underlying_and_the_contract() -> None:
    pair = run(contracts.resolve_pair(NIFTY, "NIFTY", "NSE_INDEX", now=ist(2026, 12, 21)))
    assert pair is not None
    data = pair.to_dict()
    assert data["underlying"] == {"symbol": "NIFTY", "exchange": "NSE_INDEX"}
    assert data["contract"]["symbol"] == "NIFTY29DEC26FUT" and data["viewing"] == "underlying"
    back = run(contracts.resolve_pair(NIFTY, "NIFTY29DEC26FUT", "NFO", now=ist(2026, 12, 21)))
    assert back is not None and back.viewing == "contract"
    assert back.underlying == {"symbol": "NIFTY", "exchange": "NSE_INDEX"}
    stock = FakeMarket(
        expiries={("RELIANCE", "NFO"): ["29-DEC-26"]},
        known={("RELIANCE29DEC26FUT", "NFO"): "FUT"},
    )
    rel = run(contracts.resolve_pair(stock, "RELIANCE29DEC26FUT", "NFO", now=ist(2026, 12, 21)))
    assert rel is not None and rel.underlying == {"symbol": "RELIANCE", "exchange": "NSE"}
    gold = FakeMarket(
        expiries={("GOLD", "MCX"): ["05-FEB-27"]}, known={("GOLD05FEB27FUT", "MCX"): "FUT"}
    )
    mcx = run(contracts.resolve_pair(gold, "GOLD", "MCX", now=ist(2026, 12, 21)))
    assert mcx is not None and mcx.underlying is None and "no spot" in (mcx.note or "")
    assert run(contracts.resolve_pair(NIFTY, "NIFTY29DEC2622500CE", "NFO")) is None


def test_the_agent_tool_reads_the_chart_symbol(db: Any) -> None:
    from app.db.repositories import users as users_repo
    from tests.unit.test_agent_tools import make_env

    user = users_repo.create(db, "admin", "not-a-real-hash")
    db.commit()
    env = make_env(db, user.id, market=NIFTY)
    env.symbol, env.exchange = "NIFTY", "NSE_INDEX"
    env.clock = lambda: ist(2026, 12, 21)
    body = json.loads(asyncio.run(bind_tool(env, market_tools.get_current_month)()))
    assert body["ok"] is True, body
    assert body["data"]["contract"]["symbol"] == "NIFTY29DEC26FUT"
    assert body["data"]["underlying"] == {"symbol": "NIFTY", "exchange": "NSE_INDEX"}
    option = json.loads(
        asyncio.run(
            bind_tool(env, market_tools.get_current_month)(
                symbol="NIFTY29DEC2622500CE", exchange="NFO"
            )
        )
    )
    assert option["ok"] is False
