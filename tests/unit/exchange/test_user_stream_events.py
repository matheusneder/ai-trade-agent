from decimal import Decimal

from tests.support.user_stream import EXECUTION_REPORT
from trade_agent.exchange.user_stream import (
    AccountPosition,
    BalanceUpdate,
    ExecutionReport,
    ListStatusEvent,
    UnknownEvent,
    parse_user_event,
)


def test_parse_execution_report() -> None:
    event = parse_user_event(EXECUTION_REPORT)
    assert isinstance(event, ExecutionReport)
    assert event.client_order_id == "ta1-mod-abcdef-0-SL"
    assert event.status == "FILLED"
    assert event.quantity == Decimal("0.00999")
    assert event.stop_price == Decimal("60480")
    assert event.cumulative_filled_qty == Decimal("0.00999")
    assert event.commission_asset == "USDT"
    assert event.trailing_delta == 300
    assert event.expiry_reason == "INSUFFICIENT_LIQUIDITY"
    assert event.order_list_id == 7


def test_parse_execution_report_without_optional_fields() -> None:
    minimal = {k: v for k, v in EXECUTION_REPORT.items() if k not in {"d", "eR", "C", "N"}}
    event = parse_user_event(minimal)
    assert isinstance(event, ExecutionReport)
    assert event.trailing_delta is None
    assert event.expiry_reason is None
    assert event.orig_client_order_id == ""
    assert event.commission_asset is None


def test_parse_execution_report_without_client_order_id() -> None:
    for report in (
        {**EXECUTION_REPORT, "c": None},
        {k: v for k, v in EXECUTION_REPORT.items() if k != "c"},
    ):
        event = parse_user_event(report)
        assert isinstance(event, ExecutionReport)
        assert event.client_order_id == ""


def test_parse_demo_pending_leg_without_quantity() -> None:
    """As Demo sends it for the take-profit and stop legs of an OPOCO, pending on the entry."""
    event = parse_user_event(
        {
            "e": "executionReport",
            "E": 1796265054815,
            "s": "BTCUSDT",
            "c": "ta1-tcpv15m-9a3de74b32-0-SL",
            "S": "SELL",
            "o": "STOP_LOSS",
            "f": "GTC",
            "p": "0.00000000",
            "P": "59008.50000000",
            "F": "0.00000000",
            "g": 4873843,
            "C": "",
            "x": "NEW",
            "X": "PENDING_NEW",
            "r": "NONE",
            "i": 88181687342,
            "l": "0.00000000",
            "z": "0.00000000",
            "L": "0.00000000",
            "n": "0",
            "N": None,
            "T": 1796265054815,
            "t": -1,
            "I": 177290892563,
            "w": False,
            "m": False,
            "M": False,
            "O": 1796265054815,
            "Z": "0.00000000",
            "Y": "0.00000000",
            "Q": "0.00000000",
            "V": "EXPIRE_MAKER",
        }
    )
    assert isinstance(event, ExecutionReport)
    assert event.quantity is None
    assert event.client_order_id == "ta1-tcpv15m-9a3de74b32-0-SL"
    assert event.status == "PENDING_NEW"
    assert event.stop_price == Decimal("59008.5")
    assert (event.order_id, event.order_list_id) == (88181687342, 4873843)


def test_parse_execution_report_with_a_null_quantity() -> None:
    event = parse_user_event({**EXECUTION_REPORT, "q": None})
    assert isinstance(event, ExecutionReport)
    assert event.quantity is None


def test_parse_list_status() -> None:
    event = parse_user_event(
        {
            "e": "listStatus",
            "E": 1,
            "s": "BTCUSDT",
            "g": 2,
            "c": "OCO",
            "l": "ALL_DONE",
            "L": "ALL_DONE",
            "r": "NONE",
            "C": "ta1-mod-abcdef-0-L",
            "T": 3,
            "O": [{"s": "BTCUSDT", "i": 17, "c": "a"}, {"s": "BTCUSDT", "i": 18, "c": "b"}],
        }
    )
    assert isinstance(event, ListStatusEvent)
    assert event.orders == ((17, "a"), (18, "b"))
    assert event.list_client_order_id == "ta1-mod-abcdef-0-L"


def test_parse_account_and_balance_updates() -> None:
    position = parse_user_event(
        {"e": "outboundAccountPosition", "E": 1, "u": 2, "B": [{"a": "BTC", "f": "1", "l": "0.5"}]}
    )
    assert isinstance(position, AccountPosition)
    assert position.balances[0].total == Decimal("1.5")
    update = parse_user_event({"e": "balanceUpdate", "E": 1, "a": "USDT", "d": "-10", "T": 2})
    assert isinstance(update, BalanceUpdate)
    assert update.delta == Decimal("-10")


def test_unknown_event_is_preserved() -> None:
    event = parse_user_event({"e": "externalLockUpdate", "E": 1})
    assert isinstance(event, UnknownEvent)
    assert event.event_type == "externalLockUpdate"
    assert parse_user_event({}).event_type == ""  # type: ignore[union-attr]
