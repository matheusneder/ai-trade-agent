"""Support for the execution tests: the protection policy their positions open with, a sleep
that does not wait and the failed lookups that leave an order's outcome unknown."""

from decimal import Decimal

from tests.support.fake_binance import FakeBinance, Fault
from trade_agent.execution.orders import ProtectionPolicy, StopMode, TakeProfitMode

D = Decimal
POLICY = ProtectionPolicy(
    TakeProfitMode.TRAILING, D("3"), StopMode.FIXED, take_profit_trailing_bips=100, stop_pct=D("4")
)


async def no_sleep(_: float) -> None:
    return None


def fail_lookups(fake: FakeBinance, path: str, *, skip: int = 0) -> None:
    """Makes the gateway's 3 confirmation lookups fail (after ``skip`` reads)."""
    fake.inject(Fault("GET", path, "timeout_before", skip=skip))
    fake.inject(Fault("GET", path, "timeout_before"))
    fake.inject(Fault("GET", path, "timeout_before"))
