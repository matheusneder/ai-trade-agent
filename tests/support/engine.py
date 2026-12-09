"""The decision engine on the simulated Binance and PostgreSQL: the market, strategy, clock and
factory its integration tests share, with the pair-local profile (D-044) they run."""

import copy
import math
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pandas as pd
import yaml

from tests.support.candles import HOUR_MS, START_MS, ohlcv, raw_klines, uptrend_with_pullback
from tests.support.claude import FakeClaude, research_config
from tests.support.fake_binance import FakeBinance
from tests.support.local_profiles import FIXTURE, LOCAL_PULLBACK, merge
from tests.support.risk import CONDITIONS
from trade_agent.decision import engine as engine_module
from trade_agent.decision.engine import DecisionEngine, UniverseCache
from trade_agent.decision.tape import DecisionTape
from trade_agent.exchange.api import BinanceSpotApi
from trade_agent.execution.service import PositionService
from trade_agent.leads.tracker import LeadTracker
from trade_agent.market.universe import UniverseConfig
from trade_agent.persistence.db import Database
from trade_agent.persistence.research_store import ResearchStore
from trade_agent.persistence.store import Severity, Store
from trade_agent.research.collector import NewsCollector
from trade_agent.research.config import WebResearchConfig
from trade_agent.research.service import ResearchService
from trade_agent.research.tagging import AssetTagger
from trade_agent.risk.guard import RiskGuard, ScopeSpec
from trade_agent.risk.state import StateStore
from trade_agent.strategy.profiles import StrategyConfig

D = Decimal
FOUR_HOURS = 4 * HOUR_MS
NEUTRAL_VIEW = {
    "market_regime": "neutral", "global_sentiment": 0, "exposure_multiplier": 1,
    "global_risk_flags": [], "assets": [],
}  # fmt: skip
UNIVERSE = UniverseConfig(
    min_quote_volume_24h=D(1000), min_history_days=5, max_spread_bps=D(50), large_rank=5
)
LOCAL_4H = {"timeframe": "4h", "tiers": {"core": 0.7, "large": 0.7, "mid": 0.7, "small": 0.0}}


def strategy_config(**conservador: Any) -> StrategyConfig:
    return StrategyConfig.model_validate(strategy_data(**conservador))


def strategy_data(**conservador: Any) -> dict[str, Any]:
    """The fixture profiles with ``conservador`` open to any score on a trailing target (plus
    ``conservador``'s overrides) and ``moderado`` off."""
    data: dict[str, Any] = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    profile = data["profiles"]["conservador"]
    profile["entry"]["min_score"] = 0.0
    profile["protection"]["take_profit"] = {
        "mode": "trailing", "activation_pct": 10.8, "trailing_delta_bps": 130,
    }  # fmt: skip
    profile.update(conservador)
    data["profiles"]["moderado"]["enabled"] = False
    return data


def twin_profiles() -> StrategyConfig:
    """Two identical enabled profiles on 4h, like swing_trend and momentum_alpha."""
    data = strategy_data()
    twin = copy.deepcopy(data["profiles"]["conservador"])
    data["profiles"]["moderado"] = {**twin, "code": "mod", "capital_share": 0.3}
    return StrategyConfig.model_validate(data)


def klines_4h(closes: list[float]) -> list[list[Any]]:
    return raw_klines(ohlcv(closes, interval_ms=FOUR_HOURS))


def setup_market(fake: FakeBinance, *, sol: list[float] | None = None) -> None:
    fake.prices.update({"ETHUSDT": D(2500), "SOLUSDT": D(150)})
    fake.volumes.update({"BTCUSDT": D(10**9), "ETHUSDT": D(10**8), "SOLUSDT": D(10**7)})
    fake.free["USDT"] = D(10_000)
    for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        fake.candles[(symbol, "1d")] = klines_4h([100.0] * 10)
    fake.candles[("BTCUSDT", "4h")] = klines_4h([100 * math.exp(0.004 * i) for i in range(320)])
    fake.candles[("ETHUSDT", "4h")] = klines_4h([100.0] * 100)  # not enough history
    closes = sol if sol is not None else uptrend_with_pullback()["close"].tolist()
    fake.candles[("SOLUSDT", "4h")] = klines_4h(closes)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 9, 21, 12, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def decision_engine(
    api: BinanceSpotApi,
    service: PositionService,
    store: Store,
    *,
    strategy: StrategyConfig | None = None,
    dry_run: bool = False,
    research: ResearchService | None = None,
    clock: Clock | None = None,
    alerts: list[str] | None = None,
    research_wait: timedelta = engine_module.SHARED_RESEARCH_WAIT,
    scopes: Mapping[str, ScopeSpec] | None = None,
    tape: DecisionTape | None = None,
    leads: Mapping[str, LeadTracker] | None = None,
) -> tuple[DecisionEngine, RiskGuard]:
    async def notify(severity: Severity, text: str) -> None:
        if alerts is not None:
            alerts.append(text)

    clock = clock or Clock()
    guard = RiskGuard(
        conditions=CONDITIONS,
        states=StateStore(store),
        store=store,
        notify=notify,
        clock=clock,
        scopes=scopes,
    )
    engine = DecisionEngine(
        api=api,
        positions=service,
        store=store,
        guard=guard,
        strategy=strategy or strategy_config(),
        universe=UniverseCache(api, UNIVERSE),
        research=research,
        dry_run=dry_run,
        notify=notify,
        clock=clock,
        research_wait=research_wait,
        tape=tape,
        leads=leads,
    )
    guard.set_flattener(engine.flatten)
    return engine, guard


def research_service(db: Database, http: httpx.AsyncClient, claude: FakeClaude) -> ResearchService:
    config = research_config(web=WebResearchConfig(enabled=False))
    return ResearchService(
        store=ResearchStore(db),
        collector=NewsCollector(http, config.sources, AssetTagger([], {})),
        client=claude.client(),
        config=config,
        clock=Clock(),
    )


# ---------------------------------------------------------------- pair-local profile (D-044)
def local_strategy(**local: Any) -> StrategyConfig:
    data = strategy_data()
    data["profiles"]["local"] = merge(LOCAL_PULLBACK, merge(LOCAL_4H, local))
    return StrategyConfig.model_validate(data)


def pair_klines(frame: pd.DataFrame, start_ms: int = START_MS) -> list[list[Any]]:
    """The frame's closes and volumes as raw 4h klines."""
    return raw_klines(
        ohlcv(
            frame["close"].tolist(),
            volumes=frame["volume"].tolist(),
            interval_ms=FOUR_HOURS,
            start_ms=start_ms,
        )
    )


def falling_btc(fake: FakeBinance) -> None:
    fake.candles[("BTCUSDT", "4h")] = klines_4h([100 * math.exp(-0.004 * i) for i in range(320)])
