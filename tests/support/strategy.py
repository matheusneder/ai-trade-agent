"""The strategy of the stable ``tests/fixtures/profiles.yaml`` and candidates for its planner."""

from dataclasses import replace
from decimal import Decimal

from tests.support.exchange_info import rules_for
from tests.support.local_profiles import FIXTURE
from trade_agent.market.universe import Tier, UniverseMember
from trade_agent.signals import Signal
from trade_agent.strategy.portfolio import Candidate, MarketOpinion
from trade_agent.strategy.profiles import load_strategy_config

D = Decimal
CONFIG = load_strategy_config(FIXTURE)
CONSERVATIVE = CONFIG.profiles["conservador"]


def _member(symbol: str, tier: Tier) -> UniverseMember:
    rules = replace(rules_for("SOLUSDT"), symbol=symbol)
    return UniverseMember(symbol, symbol[:-4], tier, 1, D("1e8"), D("1"), rules)


def candidate_for(
    symbol: str,
    tier: Tier = Tier.CORE,
    *,
    score: float = 0.8,
    setup: str | None = "trend_pullback",
    stop_pct: float = 0.02,
    price: str = "100",
    opinion: MarketOpinion | None = None,
    atr_pct: float = 0.01,
) -> Candidate:
    signal = Signal(
        score=score, setup=setup, stop_pct=stop_pct, atr_pct=atr_pct, close=float(price)
    )
    return Candidate(_member(symbol, tier), signal, bid=D(price), ask=D(price), opinion=opinion)
