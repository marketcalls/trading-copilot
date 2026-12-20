"""The gateway can never reach an order, position, funds, trade or GTT method.

These tests are the code-level proof of "the agent never places orders":
- the gateway exposes only allow-listed public names;
- every non-data method of openalgo.api is absent from it (AttributeError);
- the raw SDK client is not reachable through any public attribute;
- no module in app/ calls an order-type method or imports the SDK client,
  except the gateway module itself.
"""

from __future__ import annotations

import re
from pathlib import Path

import openalgo
import pytest

from app.adapters.openalgo.gateway import ALLOWED_METHODS, Credentials, DataGateway
from tests.fixtures.fake_openalgo import FAKE_API_KEY, FakeFactory, FakeOpenAlgo

APP_DIR = Path(__file__).resolve().parents[2] / "app"
GATEWAY_FILE = APP_DIR / "adapters" / "openalgo" / "gateway.py"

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
    assert public == set(ALLOWED_METHODS) | LIFECYCLE
    assert ALLOWED_METHODS == {"intervals", "history"}


def test_no_public_name_matches_forbidden_words(gateway: DataGateway) -> None:
    assert [n for n in dir(gateway) if FORBIDDEN.search(n)] == []


@pytest.mark.parametrize("name", SDK_DANGEROUS)
def test_dangerous_sdk_methods_raise_attribute_error(gateway: DataGateway, name: str) -> None:
    with pytest.raises(AttributeError):
        getattr(gateway, name)


def test_placeorder_raises_attribute_error(gateway: DataGateway) -> None:
    with pytest.raises(AttributeError):
        gateway.placeorder(symbol="RELIANCE", exchange="NSE", action="BUY", quantity=1)  # type: ignore[attr-defined]


@pytest.mark.parametrize("name", [n for n in SDK_PUBLIC if n not in ALLOWED_METHODS | LIFECYCLE])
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
        if path != GATEWAY_FILE and importer.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
    assert importer.search(GATEWAY_FILE.read_text(encoding="utf-8"))
