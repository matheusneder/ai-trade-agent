"""Trading universe: eligibility filters and volume *tiers* (Binance data).

The selection is a pure function (:func:`select_universe`); :func:`build_universe` only
collects the data it needs from the exchange.
"""

import re
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

import structlog

from trade_agent.exchange.api import BinanceSpotApi
from trade_agent.exchange.errors import BinanceError
from trade_agent.exchange.models import BookTicker, Ticker24h
from trade_agent.exchange.rules import SymbolRules
from trade_agent.execution.orders import BIPS

log = structlog.get_logger(__name__)

# Base assets that make no sense to trade against USDT (stablecoins, fiat currencies).
STABLE_OR_FIAT = frozenset(
    {
        "USDT", "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "PYUSD", "USDE", "USD1",
        "RLUSD", "XUSD", "BFUSD", "EUR", "EURI", "AEUR", "TRY", "BRL", "GBP", "JPY", "ARS",
        "MXN", "ZAR", "PLN", "RON", "UAH", "COP", "CZK", "IDRT", "BIDR", "PAXG", "XAUT",
    }
)  # fmt: skip
_LEVERAGED = re.compile(r"^(.+?)(UP|DOWN|BULL|BEAR)$")
"""A leveraged token is named after its underlying (``BTCUP``, ``ETHBEAR``), itself a listed
asset: ``JUP`` and ``SYRUP`` only end like one."""


class Tier(StrEnum):
    CORE = "core"
    LARGE = "large"
    MID = "mid"
    SMALL = "small"


@dataclass(frozen=True, slots=True)
class UniverseConfig:
    quote_asset: str = "USDT"
    core_assets: tuple[str, ...] = ("BTC", "ETH")
    min_quote_volume_24h: Decimal = Decimal(5_000_000)
    max_spread_bps: Decimal = Decimal(20)
    min_history_days: int = 30
    large_rank: int = 20
    """Ranks 1..N by volume (excluding *core*) make up the *large* tier."""
    mid_rank: int = 60
    excluded_assets: frozenset[str] = STABLE_OR_FIAT
    delist_schedule: bool = True
    """Queries the delisting schedule; off where Binance does not have it (``sapi``)."""


@dataclass(frozen=True, slots=True)
class UniverseMember:
    symbol: str
    base_asset: str
    tier: Tier
    rank: int
    quote_volume_24h: Decimal
    spread_bps: Decimal
    rules: SymbolRules


@dataclass(frozen=True, slots=True)
class Universe:
    members: tuple[UniverseMember, ...]
    excluded: Mapping[str, str] = field(default_factory=dict)
    """Excluded symbols of the quote asset and the reason."""

    def by_symbol(self) -> dict[str, UniverseMember]:
        return {m.symbol: m for m in self.members}

    def symbols(self, tiers: frozenset[Tier] | None = None) -> list[str]:
        return [m.symbol for m in self.members if tiers is None or m.tier in tiers]


def _spread_bps(book: BookTicker | None) -> Decimal | None:
    if book is None or book.bid_price <= 0 or book.ask_price <= 0:
        return None
    mid = (book.bid_price + book.ask_price) / 2
    return (book.ask_price - book.bid_price) / mid * BIPS


def _static_exclusion(
    rules: SymbolRules, config: UniverseConfig, delisted: set[str], assets: AbstractSet[str]
) -> str | None:
    """Why the symbol is left out whatever its volume and spread; ``assets``: every listed
    base asset."""
    leveraged = _LEVERAGED.match(rules.base_asset)
    if not rules.is_trading:
        return f"status {rules.status}"
    if not (rules.oco_allowed and rules.oto_allowed and rules.opo_allowed):
        return "sem OCO/OTO/OPO"
    if not rules.allow_trailing_stop:
        return "sem trailing stop"
    if rules.base_asset in config.excluded_assets:
        return "stablecoin/fiat"
    if leveraged is not None and leveraged.group(1) in assets:
        return "token alavancado"
    if rules.symbol in delisted:
        return "delistagem agendada"
    return None


def prefilter(
    rules_by_symbol: Mapping[str, SymbolRules],
    tickers: Mapping[str, Ticker24h],
    books: Mapping[str, BookTicker],
    delisted: set[str],
    config: UniverseConfig,
) -> tuple[list[str], dict[str, str]]:
    """First stage (no history): rules, liquidity and spread; sorts by volume."""
    passed: list[str] = []
    excluded: dict[str, str] = {}
    assets = {rules.base_asset for rules in rules_by_symbol.values()}
    for symbol, rules in rules_by_symbol.items():
        if rules.quote_asset != config.quote_asset:
            continue
        reason = _static_exclusion(rules, config, delisted, assets)
        ticker = tickers.get(symbol)
        spread = _spread_bps(books.get(symbol))
        if reason is None and (ticker is None or ticker.quote_volume < config.min_quote_volume_24h):
            reason = "volume insuficiente"
        if reason is None and (spread is None or spread > config.max_spread_bps):
            reason = "spread alto"
        if reason is None:
            passed.append(symbol)
        else:
            excluded[symbol] = reason
    passed.sort(key=lambda s: tickers[s].quote_volume, reverse=True)
    return passed, excluded


def select_universe(
    rules_by_symbol: Mapping[str, SymbolRules],
    tickers: Mapping[str, Ticker24h],
    books: Mapping[str, BookTicker],
    *,
    delisted: set[str],
    history_days: Mapping[str, int],
    config: UniverseConfig,
) -> Universe:
    """Full selection: pre-filter, minimum history and *tier* assignment."""
    ranked, excluded = prefilter(rules_by_symbol, tickers, books, delisted, config)
    members: list[UniverseMember] = []
    rank = 0
    for symbol in ranked:
        if history_days.get(symbol, 0) < config.min_history_days:
            excluded[symbol] = "histórico curto"
            continue
        rules = rules_by_symbol[symbol]
        if rules.base_asset in config.core_assets:
            tier = Tier.CORE
        else:
            rank += 1
            if rank <= config.large_rank:
                tier = Tier.LARGE
            elif rank <= config.mid_rank:
                tier = Tier.MID
            else:
                tier = Tier.SMALL
        members.append(
            UniverseMember(
                symbol=symbol,
                base_asset=rules.base_asset,
                tier=tier,
                rank=rank,
                quote_volume_24h=tickers[symbol].quote_volume,
                spread_bps=_spread_bps(books[symbol]) or Decimal(0),
                rules=rules,
            )
        )
    return Universe(members=tuple(members), excluded=excluded)


async def build_universe(api: BinanceSpotApi, config: UniverseConfig) -> Universe:
    """Collects rules, tickers, book, delistings and history, and selects the universe."""
    rules = await api.exchange_info()
    tickers = {t.symbol: t for t in await api.tickers_24h()}
    books = {b.symbol: b for b in await api.book_tickers()}
    delisted: set[str] = set()
    if config.delist_schedule:
        try:
            delisted = await api.delist_schedule()
        except BinanceError as exc:
            log.warning("universe.delist_schedule_unavailable", error=str(exc))
    ranked, _ = prefilter(rules, tickers, books, delisted, config)
    history: dict[str, int] = {}
    for symbol in ranked:
        daily = await api.klines(symbol, "1d", limit=config.min_history_days)
        history[symbol] = len(daily)
    universe = select_universe(
        rules, tickers, books, delisted=delisted, history_days=history, config=config
    )
    tiers: dict[str, int] = {}
    for member in universe.members:
        tiers[member.tier.value] = tiers.get(member.tier.value, 0) + 1
    log.debug(
        "universe.built",
        symbols=len(rules),
        prefiltered=len(ranked),
        members=len(universe.members),
        tiers=tiers,
        excluded=len(universe.excluded),
        delisted=len(delisted),
    )
    return universe
