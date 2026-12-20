"""The gateway can never reach an order, position, funds, trade or GTT method.

These tests are the code-level proof of "the agent never places orders":
- the production client class (openalgo.data.DataAPI) has no order-type
  method at all;
- the gateway exposes only allow-listed public names;
- every non-data method of openalgo.api is absent from it (AttributeError);
- neither the raw SDK client nor the credentials are reachable through any
  ordinary attribute, and no gateway method accepts a callable;
- the private dispatcher refuses any method name outside the allow-list;
- no module in app/ calls an order-type method or imports the SDK client,
  except the gateway module itself.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openalgo
import pytest
from openalgo.data import DataAPI

from app.adapters.openalgo import gateway as gateway_module
from app.adapters.openalgo.errors import GatewayError
from app.adapters.openalgo.gateway import (
    ALLOWED_METHODS,
    PUBLIC_DATA_METHODS,
    Credentials,
    DataGateway,
)
from tests.fixtures.fake_openalgo import FAKE_API_KEY, FakeFactory, FakeOpenAlgo

APP_DIR = Path(__file__).resolve().parents[2] / "app"
GATEWAY_FILE = APP_DIR / "adapters" / "openalgo" / "gateway.py"
# The indicator library (openalgo.ta) is pure computation with no client; its
# one adapter module may import it, and only it (checked below).
INDICATORS_FILE = APP_DIR / "adapters" / "openalgo" / "indicators.py"

FORBIDDEN = re.compile(r"order|position|funds|trade|gtt|holding|basket|margin|strategy", re.I)
# Gateway housekeeping that is not an SDK data call.
LIFECYCLE = {"close", "aclose", "invalidate"}

SDK_PUBLIC = sorted(n for n in dir(openalgo.api) if not n.startswith("_"))
SDK_DANGEROUS = sorted(n for n in SDK_PUBLIC if FORBIDDEN.search(n))


class _Source:
    def load(self) -> Credentials:
        return Credentials(host="http://127.0.0.1:5000", api_key=FAKE_API_KEY)

    def mark_used(self) -> None:
        pass


@pytest.fixture
def gateway() -> DataGateway:
    return DataGateway(_Source(), client_factory=FakeFactory(FakeOpenAlgo()))


def test_sdk_really_has_dangerous_methods() -> None:
    # Guards the guard: if the SDK renamed these, the checks below would be vacuous.
    assert {"placeorder", "cancelorder", "funds", "positionbook", "placegttorder"} <= set(
        SDK_DANGEROUS
    )


def test_public_surface_is_only_the_allow_list(gateway: DataGateway) -> None:
    public = {n for n in dir(gateway) if not n.startswith("_")}
    assert public == set(PUBLIC_DATA_METHODS) | LIFECYCLE
    # Pinned exactly: widening either list must be a deliberate, reviewed edit.
    assert {
        "intervals",
        "history",
        "symbol",
        "quotes",
        "search",
        "multiquotes",
        "expiry",
    } == ALLOWED_METHODS
    assert {
        "intervals",
        "history",
        "symbol_info",
        "quotes",
        "search",
        "multi_quotes",
        "expiry_dates",
    } == PUBLIC_DATA_METHODS


# Every SDK method the gateway may call, with why it cannot change state.
READ_ONLY_REASONS = {
    "intervals": "lists the broker's supported bar intervals",
    "history": "historical OHLCV bars",
    "symbol": "instrument reference data (tick size, lot size)",
    "quotes": "a market data snapshot for one instrument",
    "search": "instrument reference data matching a query",
    # Phase 9, for the Research agent.
    "multiquotes": "market data snapshots for several instruments",
    "expiry": "listed expiry dates of an F&O underlying (reference data)",
}


def test_every_allowed_sdk_method_is_read_only_reference_or_market_data() -> None:
    # No allowed name matches an order-type word, every one exists on the
    # data-only client, and every one is listed with a read-only reason.
    assert [n for n in ALLOWED_METHODS if FORBIDDEN.search(n)] == []
    assert [n for n in PUBLIC_DATA_METHODS if FORBIDDEN.search(n)] == []
    assert set(dir(DataAPI)) >= ALLOWED_METHODS
    assert set(READ_ONLY_REASONS) == ALLOWED_METHODS


def test_allowed_methods_are_not_on_the_trading_only_side_of_the_sdk() -> None:
    # Each allowed method is defined by the data-only DataAPI class itself,
    # so none of them can be an order, account or funds call that only the
    # full client (openalgo.api) adds.
    defined_by_data_api = {
        name for name in ALLOWED_METHODS if any(name in vars(k) for k in DataAPI.__mro__)
    }
    assert defined_by_data_api == ALLOWED_METHODS


def test_dispatcher_accepts_only_the_allow_list() -> None:
    trap = _OrderTrap()
    gw = DataGateway(_Source(), client_factory=FakeFactory(trap))
    invoke = gw._DataGateway__invoke
    for name in ("placeorder", "funds", "positionbook", "depth", "instruments", "basketorder"):
        with pytest.raises(GatewayError) as info:
            asyncio.run(invoke(name, {}))
        assert info.value.error_type == "invalid_request"
    assert trap.orders == []


def test_no_public_name_matches_forbidden_words(gateway: DataGateway) -> None:
    assert [n for n in dir(gateway) if FORBIDDEN.search(n)] == []


@pytest.mark.parametrize("name", SDK_DANGEROUS)
def test_dangerous_sdk_methods_raise_attribute_error(gateway: DataGateway, name: str) -> None:
    with pytest.raises(AttributeError):
        getattr(gateway, name)


def test_placeorder_raises_attribute_error(gateway: DataGateway) -> None:
    with pytest.raises(AttributeError):
        gateway.placeorder(symbol="RELIANCE", exchange="NSE", action="BUY", quantity=1)  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "name", [n for n in SDK_PUBLIC if n not in PUBLIC_DATA_METHODS | ALLOWED_METHODS | LIFECYCLE]
)
def test_every_other_sdk_method_is_absent(gateway: DataGateway, name: str) -> None:
    assert not hasattr(gateway, name)


def test_raw_client_not_reachable_through_public_attributes(gateway: DataGateway) -> None:
    import asyncio

    asyncio.run(gateway.intervals())  # make sure a client exists
    assert not hasattr(gateway, "__dict__")  # slots only: nothing can be attached
    for name in dir(gateway):
        if name.startswith("_"):
            continue
        value = getattr(gateway, name)
        assert not isinstance(value, FakeOpenAlgo | openalgo.api)
        assert getattr(value, "__self__", gateway) is gateway  # bound to the gateway only
    for name in ("client", "api", "sdk", "_client", "raw", "_api"):
        assert not hasattr(gateway, name)


def test_attributes_cannot_be_added(gateway: DataGateway) -> None:
    with pytest.raises(AttributeError):
        gateway.placeorder = lambda **kw: None  # type: ignore[attr-defined]


def _app_sources() -> list[Path]:
    return sorted(APP_DIR.rglob("*.py"))


def test_source_scan_no_module_calls_an_order_method() -> None:
    names = "|".join(re.escape(n) for n in SDK_DANGEROUS)
    call = re.compile(rf"\.\s*({names})\s*\(")
    by_name = re.compile(rf"""getattr\s*\([^)]*['"]({names})['"]""")
    offenders = []
    for path in _app_sources():
        text = path.read_text(encoding="utf-8")
        for pattern in (call, by_name):
            for match in pattern.finditer(text):
                offenders.append(f"{path.relative_to(APP_DIR)}: {match.group(0)}")
    assert offenders == []


def test_source_scan_only_the_gateway_imports_the_sdk_client() -> None:
    importer = re.compile(r"^\s*(from\s+openalgo(\.\w+)*\s+import|import\s+openalgo)\b", re.M)
    offenders = [
        str(path.relative_to(APP_DIR))
        for path in _app_sources()
        if path not in (GATEWAY_FILE, INDICATORS_FILE)
        and importer.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
    assert importer.search(GATEWAY_FILE.read_text(encoding="utf-8"))


def test_indicator_adapter_imports_only_the_indicator_library() -> None:
    importer = re.compile(
        r"^\s*(?:from\s+(openalgo[\w.]*)\s+import\s+(.+)|import\s+openalgo.*)$", re.M
    )
    imports = importer.findall(INDICATORS_FILE.read_text(encoding="utf-8"))
    # ta itself, and its pure anchor-period helper (no I/O, no client).
    assert sorted(imports) == [
        ("openalgo.indicators", "_anchors as _anchor_periods"),
        ("openalgo.indicators", "ta as _ta"),
    ]


# The production client and the private internals.


def test_production_client_class_has_no_order_methods() -> None:
    """DataAPI is what the default factory builds; it has nothing dangerous."""
    assert [n for n in dir(DataAPI) if FORBIDDEN.search(n)] == []
    assert set(dir(DataAPI)) >= ALLOWED_METHODS


def test_default_factory_builds_the_data_only_client() -> None:
    client = gateway_module._default_factory(
        api_key=FAKE_API_KEY, host="http://127.0.0.1:5000", timeout=1.0
    )
    try:
        assert type(client) is DataAPI
        assert [n for n in dir(type(client)) if FORBIDDEN.search(n)] == []
        assert not hasattr(client, "placeorder")
    finally:
        client.close()


@dataclass
class _OrderTrap(FakeOpenAlgo):
    """A client that would record an order if anything ever called it."""

    orders: list[dict[str, Any]] = field(default_factory=list)

    def placeorder(self, **kwargs: Any) -> Any:
        self.orders.append(kwargs)
        return {"status": "success"}


def test_private_dispatcher_refuses_non_allow_listed_methods() -> None:
    trap = _OrderTrap()
    gw = DataGateway(_Source(), client_factory=FakeFactory(trap))
    invoke = gw._DataGateway__invoke
    with pytest.raises(GatewayError) as info:
        asyncio.run(invoke("placeorder", {"symbol": "RELIANCE"}))
    assert info.value.error_type == "invalid_request"
    assert trap.orders == []


def test_no_generic_callable_entry_point(gateway: DataGateway) -> None:
    """No gateway method takes a callable that would be handed the raw client."""
    assert not hasattr(gateway, "_call")
    for name in dir(type(gateway)):
        member = getattr(type(gateway), name)
        if not callable(member) or name.startswith("__"):
            continue
        for param in inspect.signature(member).parameters.values():
            assert param.name not in {"fn", "func", "callback", "call"}, (name, param.name)


def test_credentials_and_factory_not_reachable_through_ordinary_attributes(
    gateway: DataGateway,
) -> None:
    asyncio.run(gateway.intervals())  # a client and loaded credentials exist now
    for name in ("_source", "_factory", "_limiter", "_timeout", "source", "factory"):
        assert not hasattr(gateway, name)
    for name in dir(gateway):
        if name.startswith("_DataGateway__") or (name.startswith("__") and name.endswith("__")):
            continue  # mangled private slots and Python's own dunders
        value = getattr(gateway, name)
        assert not isinstance(value, Credentials | FakeOpenAlgo | FakeFactory | openalgo.api)
        assert not hasattr(value, "load"), name  # no credential source either
