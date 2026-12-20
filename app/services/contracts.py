"""The underlying and its current-month contract (docs/phase0-research.md, decision 15).

For derivatives the app shows the underlying plus the current-month
contract; there are no continuous futures. This module resolves one from
the other through the read-only gateway only (``expiry`` and ``symbol``,
plus ``search`` on CRYPTO, all on its allow-list), by the near-month rule
the research notes set:

* ``expiry()[0]`` is never taken blindly. The futures expiries of the base
  are read, oldest first, and the first one still running is the current
  month. On its expiry day a contract stays the current month until its own
  session closes (``SESSION_CLOSE_IST``: NFO and BFO 15:45, MCX 23:55, CDS
  and BCD 19:30, IST), and the next one is current after that.
* The base symbol must match exactly, so GOLD never resolves to GOLDM: the
  contract symbol is built from the base (``BASE+DDMMMYY+FUT``) and only
  kept when OpenAlgo's ``symbol`` call knows that exact symbol.
* On CRYPTO the perpetual (``PERPFUT``) is used when it exists, otherwise
  the nearest dated future with the same exact base.

Everything here is read-only. Pure helpers (parsing, the rollover rule, the
symbol shapes) are separate from the calls so they are unit tested on
fixture data.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time
from typing import Any, Final, Protocol

from app.adapters.openalgo.exchanges import IST, SESSION_CLOSE_IST

logger = logging.getLogger(__name__)

# Exchanges whose futures are listed by expiry date: a bare base there names
# its current-month future (the gateway's expiry() serves these).
FUTURES_EXCHANGES: Final[frozenset[str]] = frozenset({"NFO", "BFO", "MCX", "CDS", "BCD"})
CRYPTO: Final = "CRYPTO"
# The cash market whose symbols have futures on a derivatives exchange.
DERIVATIVES_OF: Final[dict[str, str]] = {
    "NSE": "NFO",
    "NSE_INDEX": "NFO",
    "BSE": "BFO",
    "BSE_INDEX": "BFO",
}
# Index underlyings: their futures trade on NFO or BFO, their prices on the
# index exchange (every other base there is an equity on NSE or BSE).
INDEX_UNDERLYINGS: Final[dict[str, frozenset[str]]] = {
    "NFO": frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"}),
    "BFO": frozenset({"SENSEX", "BANKEX", "SENSEX50"}),
}
# Where the underlying of a futures exchange is quoted (MCX, CDS and BCD
# list no spot: the contract is the only price there is).
UNDERLYING_EXCHANGE: Final[dict[str, tuple[str, str]]] = {
    "NFO": ("NSE", "NSE_INDEX"),
    "BFO": ("BSE", "BSE_INDEX"),
}
# Contracts tried before giving up: a listed expiry whose exact-base symbol
# OpenAlgo does not know (another base's date) is skipped, a few at most.
MAX_CANDIDATES: Final = 3

# BASE + DDMMMYY + FUT, for example NIFTY30DEC26FUT or USDINR29DEC26FUT.
_FUTURE: Final = re.compile(
    r"^(?P<base>[A-Z0-9&_-]+?)(?P<day>\d{2})(?P<mon>[A-Z]{3})(?P<yy>\d{2})FUT$"
)
# An option: BASE + DDMMMYY + STRIKE + CE/PE (NIFTY30DEC2622500CE).
_OPTION: Final = re.compile(r"^[A-Z0-9&_-]+?\d{2}[A-Z]{3}\d{2}\d+(?:\.\d+)?(?:CE|PE)$")
_MONTHS: Final = (
    "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
)  # fmt: skip


class ContractMarket(Protocol):
    """The MarketService calls this module needs (all read-only and cached)."""

    async def get_expiries(
        self, symbol: str, exchange: str, instrument_type: str
    ) -> dict[str, Any]: ...

    async def get_symbol_info(self, symbol: str, exchange: str) -> dict[str, Any]: ...

    async def search_symbol(self, query: str, exchange: str | None = None) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class Contract:
    """One futures contract: the current month of ``base`` on ``exchange``."""

    symbol: str
    exchange: str
    base: str
    expiry: str | None  # ISO date; None for a perpetual
    expiry_label: str | None  # as OpenAlgo lists it, e.g. 30-DEC-26
    expires_today: bool
    kind: str  # "future" or "perpetual"


@dataclass(frozen=True, slots=True)
class Pair:
    """What the Workspace shows: the underlying and its current-month contract.

    ``viewing`` says which of the two the chart is on ("underlying" or
    "contract"). ``underlying`` is None where no spot is listed (MCX, CDS,
    BCD); ``contract`` is None when the base has no listed future.
    """

    base: str
    viewing: str
    underlying: dict[str, str] | None
    contract: Contract | None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Pure helpers.


def parse_expiry(text: str) -> date | None:
    """A listed expiry as a date: "30-DEC-26", "30DEC26", "30-Dec-2026" or "2026-12-30"."""
    value = str(text or "").strip().upper()
    for fmt in ("%d-%b-%y", "%d%b%y", "%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            # A calendar date only: the time zone plays no part.
            return datetime.strptime(value, fmt).replace(tzinfo=UTC).date()
        except ValueError:
            continue
    return None


def future_symbol(base: str, expiry: date) -> str:
    """OpenAlgo's futures symbol: BASE + DDMMMYY + FUT (NIFTY30DEC26FUT)."""
    return f"{base}{expiry.day:02d}{_MONTHS[expiry.month - 1]}{expiry.year % 100:02d}FUT"


def split_future(symbol: str) -> tuple[str, date] | None:
    """(base, expiry) of a dated futures symbol, or None for anything else."""
    match = _FUTURE.match(str(symbol or "").upper())
    if match is None or match.group("mon") not in _MONTHS:
        return None
    try:
        expiry = date(
            2000 + int(match.group("yy")),
            _MONTHS.index(match.group("mon")) + 1,
            int(match.group("day")),
        )
    except ValueError:
        return None
    return match.group("base"), expiry


def still_running(expiry: date, exchange: str, now: datetime) -> bool:
    """Whether a contract expiring on ``expiry`` is still the current month at ``now``.

    Before its expiry date, yes; after it, no; on the day itself, until its
    own session closes (in IST), so an expiry-day chart does not jump to the
    next month while the expiring contract still trades.
    """
    local = (now if now.tzinfo else now.replace(tzinfo=UTC)).astimezone(IST)
    if expiry != local.date():
        return expiry > local.date()
    close = SESSION_CLOSE_IST.get(exchange, time(23, 59, 59))
    return local.time() < close


def running_expiries(labels: Iterable[str], exchange: str, now: datetime) -> list[tuple[date, str]]:
    """The listed expiries still running at ``now``, oldest first (unparsable ones dropped)."""
    parsed = {(d, str(label)) for label in labels if (d := parse_expiry(str(label))) is not None}
    return sorted(
        ((d, label) for d, label in parsed if still_running(d, exchange, now)),
        key=lambda item: item[0],
    )


def underlying_of(base: str, futures_exchange: str) -> dict[str, str] | None:
    """Where the underlying of a futures base is quoted, or None (no spot listed)."""
    pair = UNDERLYING_EXCHANGE.get(futures_exchange)
    if pair is None:
        return None
    equity, index = pair
    is_index = base in INDEX_UNDERLYINGS.get(futures_exchange, frozenset())
    return {"symbol": base, "exchange": index if is_index else equity}


def side_of(symbol: str, exchange: str) -> tuple[str, str, str] | None:
    """(base, futures exchange, viewing) for a chart symbol, or None when no rule applies.

    NSE:RELIANCE and NSE_INDEX:NIFTY are underlyings of NFO futures (BSE of
    BFO); a bare base on a futures exchange (NFO:NIFTY, MCX:GOLD) names its
    current month; a dated future (NFO:NIFTY30DEC26FUT) is the contract
    side. CRYPTO: BTCUSD names its perpetual, BTCUSDFUT is the contract.
    """
    sym = str(symbol or "").strip().upper()
    ex = str(exchange or "").strip().upper()
    if not sym:
        return None
    if ex in DERIVATIVES_OF:
        return sym, DERIVATIVES_OF[ex], "underlying"
    if ex in FUTURES_EXCHANGES:
        dated = split_future(sym)
        if dated is not None:
            return dated[0], ex, "contract"
        if _OPTION.match(sym):
            return None  # an option: no current-month rule applies
        return sym, ex, "underlying"
    if ex == CRYPTO:
        dated = split_future(sym)
        if dated is not None:
            return dated[0], ex, "contract"
        if sym.endswith("FUT"):
            return sym[: -len("FUT")], ex, "contract"
        return sym, ex, "underlying"
    return None


def crypto_pick(base: str, rows: Sequence[dict[str, Any]], now: datetime) -> Contract | None:
    """The CRYPTO current contract among search rows: the perpetual first, else the nearest future.

    Only rows whose symbol has exactly this base count (BTCUSD never picks a
    BTCUSDT contract).
    """
    perpetual = f"{base}FUT"
    dated: list[tuple[date, str, str]] = []
    for row in rows:
        sym = str(row.get("symbol") or "").upper()
        kind = str(row.get("instrument_type") or "").upper()
        if str(row.get("exchange") or CRYPTO).upper() != CRYPTO:
            continue
        if kind == "PERPFUT" and sym == perpetual:
            return Contract(sym, CRYPTO, base, None, None, False, "perpetual")
        split = split_future(sym)
        if kind == "FUT" and split is not None and split[0] == base:
            expiry = split[1]
            if still_running(expiry, CRYPTO, now):
                dated.append((expiry, sym, str(row.get("expiry") or "")))
    if not dated:
        return None
    expiry, sym, label = min(dated)
    today = now.astimezone(IST).date() if now.tzinfo else now.date()
    return Contract(sym, CRYPTO, base, expiry.isoformat(), label or None, expiry == today, "future")


# The calls.


async def _exists(market: ContractMarket, symbol: str, exchange: str) -> dict[str, Any] | None:
    """OpenAlgo's reference data of exactly ``symbol``, or None when it does not know it."""
    try:
        info = await market.get_symbol_info(symbol, exchange)
    except Exception as exc:  # GatewayError: an unknown symbol, or a broker error
        logger.debug("No symbol %s on %s: %s", symbol, exchange, exc)
        return None
    found = str(info.get("symbol") or symbol).upper()
    return info if found == symbol else None


async def current_month(
    market: ContractMarket, base: str, exchange: str, *, now: datetime | None = None
) -> Contract | None:
    """The current-month contract of ``base`` on ``exchange``, or None when none is listed.

    Raises nothing for a base without futures (None); a gateway failure on
    the expiry list propagates so the caller can say OpenAlgo is unreachable.
    """
    moment = now or datetime.now(UTC)
    base = base.strip().upper()
    exchange = exchange.strip().upper()
    if exchange == CRYPTO:
        info = await _exists(market, f"{base}FUT", CRYPTO)
        if info is not None and str(info.get("instrument_type") or "").upper() == "PERPFUT":
            return Contract(f"{base}FUT", CRYPTO, base, None, None, False, "perpetual")
        found = await market.search_symbol(base, CRYPTO)
        return crypto_pick(base, list(found.get("results") or []), moment)
    if exchange not in FUTURES_EXCHANGES:
        return None
    listed = await market.get_expiries(base, exchange, "futures")
    candidates = running_expiries(listed.get("expiries") or [], exchange, moment)
    for expiry, label in candidates[:MAX_CANDIDATES]:
        symbol = future_symbol(base, expiry)
        # Exact base: only a symbol OpenAlgo knows under this very name counts.
        if await _exists(market, symbol, exchange) is not None:
            today = moment.astimezone(IST).date()
            return Contract(
                symbol, exchange, base, expiry.isoformat(), label, expiry == today, "future"
            )
    return None


async def resolve_pair(
    market: ContractMarket, symbol: str, exchange: str, *, now: datetime | None = None
) -> Pair | None:
    """The underlying and current-month contract for a chart symbol, or None (no rule applies)."""
    side = side_of(symbol, exchange)
    if side is None:
        return None
    base, futures_exchange, viewing = side
    contract = await current_month(market, base, futures_exchange, now=now)
    if futures_exchange == CRYPTO:
        underlying = None
    elif exchange.strip().upper() in DERIVATIVES_OF:
        underlying = {"symbol": base, "exchange": exchange.strip().upper()}
    else:
        underlying = underlying_of(base, futures_exchange)
    note = None
    if contract is None:
        note = f"No listed future of {base} on {futures_exchange}."
    elif underlying is None:
        note = f"{futures_exchange} lists no spot price for {base}: the contract is the price."
    return Pair(base=base, viewing=viewing, underlying=underlying, contract=contract, note=note)
