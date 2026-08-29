"""Tests for trading/execution.py's response-parsing logic.

This is the boundary where a real order either reaches the exchange or
gets rejected, and where the exchange's response is read back to decide
whether it actually filled -- get that wrong and either real money goes
out on a request that should've been blocked, or a real fill is
misreported as a rejection (which silently defeats
max_trades_per_session, see LiveExecutor._response_indicates_success's
own docstring/comments). No network -- ClobClient is faked with plain
sync methods, matching how asyncio.to_thread calls it.
"""

from __future__ import annotations

import asyncio
import functools
from decimal import Decimal

import pytest
from py_clob_client_v2.exceptions import PolyApiException, PolyException

from strategies.result import OrderIntent
from strategies.types import Outcome, OrderSide, TimeInForce
from trading.execution import ExecutionResult, LiveExecutor, PaperExecutor, SwitchableExecutor
from trading.orders.types import BestPrices, OrderPurpose, OrderStatus, RestingOrderHandle


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


def _order(amount_usd: Decimal | str | None = "10") -> OrderIntent:
    return OrderIntent(
        outcome=Outcome.UP,
        side=OrderSide.BUY,
        token_id="123",
        amount_usd=Decimal(amount_usd) if amount_usd is not None else None,
        limit_price=Decimal("0.5"),
        time_in_force=TimeInForce.FOK,
    )


def _resting_order(
    amount_usd: Decimal | str | None = "10",
    limit_price: Decimal | str | None = "0.5",
    side: OrderSide = OrderSide.BUY,
) -> OrderIntent:
    return OrderIntent(
        outcome=Outcome.UP,
        side=side,
        token_id="123",
        amount_usd=Decimal(amount_usd) if amount_usd is not None else None,
        limit_price=Decimal(limit_price) if limit_price is not None else None,
        time_in_force=TimeInForce.GTC,
    )


class _FakeClient:
    """Stands in for ClobClient. balance_response/order_response can be a
    value to return, or an Exception instance/class to raise instead --
    call_log records what was actually invoked so tests can assert a
    rejected order never reaches create_and_post_market_order.
    """

    def __init__(
        self,
        balance_response=None,
        order_response=None,
        resting_order_response=None,
        cancel_response=None,
        get_order_response=None,
    ):
        self.balance_response = balance_response
        self.order_response = order_response
        self.resting_order_response = resting_order_response
        self.cancel_response = cancel_response
        self.get_order_response = get_order_response
        self.call_log: list[str] = []

    def get_balance_allowance(self, params):
        self.call_log.append("get_balance_allowance")
        if isinstance(self.balance_response, Exception):
            raise self.balance_response
        return self.balance_response

    def create_and_post_market_order(self, *, order_args, order_type):
        self.call_log.append("create_and_post_market_order")
        if isinstance(self.order_response, Exception):
            raise self.order_response
        return self.order_response

    def create_and_post_order(self, *, order_args, order_type):
        self.call_log.append("create_and_post_order")
        if isinstance(self.resting_order_response, Exception):
            raise self.resting_order_response
        return self.resting_order_response

    def cancel_order(self, payload):
        self.call_log.append("cancel_order")
        if isinstance(self.cancel_response, Exception):
            raise self.cancel_response
        return self.cancel_response

    def get_order(self, order_id):
        self.call_log.append("get_order")
        if isinstance(self.get_order_response, Exception):
            raise self.get_order_response
        return self.get_order_response


# --------------------------------------------------------- _extract_balance


def test_extract_balance_converts_raw_usdc_units_to_dollars():
    """Confirmed against a live account: a $13 balance is reported as the
    raw on-chain integer "13000000" (6 decimals), not "13".
    """
    assert LiveExecutor._extract_balance({"balance": "13000000"}) == Decimal("13")


def test_extract_balance_none_for_non_dict_response():
    assert LiveExecutor._extract_balance("not a dict") is None
    assert LiveExecutor._extract_balance(None) is None


def test_extract_balance_none_when_balance_key_missing():
    assert LiveExecutor._extract_balance({"other": "1"}) is None


def test_extract_balance_none_when_balance_value_unparseable():
    assert LiveExecutor._extract_balance({"balance": "not-a-number"}) is None


# --------------------------------------------------- _response_indicates_success


def test_success_true_when_transaction_hash_present():
    assert LiveExecutor._response_indicates_success({"transactionsHashes": ["0xabc"]}) is True


def test_success_true_on_tx_hash_even_if_error_fields_also_set():
    """A transaction hash is proof the trade settled on-chain -- it must
    win over any self-reported error field the API also included.
    """
    response = {"transactionsHashes": ["0xabc"], "error": "something", "errorMsg": "something"}
    assert LiveExecutor._response_indicates_success(response) is True


def test_success_false_when_error_present_without_tx_hash():
    assert LiveExecutor._response_indicates_success({"error": "boom"}) is False


def test_success_false_when_errorMsg_has_content_without_tx_hash():
    assert LiveExecutor._response_indicates_success({"errorMsg": "boom"}) is False


def test_success_true_when_errorMsg_present_but_empty():
    """Polymarket always includes errorMsg, even on success, as "" --
    empty content must not be misread as a rejection.
    """
    assert LiveExecutor._response_indicates_success({"errorMsg": ""}) is True


def test_success_defaults_true_when_no_signal_fields_present():
    assert LiveExecutor._response_indicates_success({}) is True


def test_success_false_when_success_field_explicitly_false():
    assert LiveExecutor._response_indicates_success({"success": False}) is False


def test_success_false_for_non_dict_response():
    assert LiveExecutor._response_indicates_success("not a dict") is False
    assert LiveExecutor._response_indicates_success(None) is False


# ----------------------------------------------------------- _extract_actual_price


def test_extract_actual_price_buy_is_making_over_taking():
    """BUY: makingAmount is USDC paid, takingAmount is shares received --
    price per share is USDC/shares.
    """
    order = _order()
    response = {"makingAmount": "6000000", "takingAmount": "10000000"}
    assert LiveExecutor._extract_actual_price(order, response) == Decimal("0.6")


def test_extract_actual_price_sell_is_taking_over_making():
    """SELL: makingAmount is shares given, takingAmount is USDC received --
    price per share is USDC/shares, i.e. taking/making here.
    """
    order = OrderIntent(
        outcome=Outcome.UP,
        side=OrderSide.SELL,
        token_id="123",
        amount_usd=Decimal("10"),
        limit_price=Decimal("0.5"),
        time_in_force=TimeInForce.FOK,
    )
    response = {"makingAmount": "10000000", "takingAmount": "6000000"}
    assert LiveExecutor._extract_actual_price(order, response) == Decimal("0.6")


def test_extract_actual_price_none_when_response_is_none():
    assert LiveExecutor._extract_actual_price(_order(), None) is None


def test_extract_actual_price_none_when_amounts_missing():
    assert LiveExecutor._extract_actual_price(_order(), {"other": "1"}) is None


def test_extract_actual_price_none_when_amounts_unparseable():
    response = {"makingAmount": "not-a-number", "takingAmount": "10000000"}
    assert LiveExecutor._extract_actual_price(_order(), response) is None


def test_extract_actual_price_none_when_denominator_is_zero():
    response = {"makingAmount": "6000000", "takingAmount": "0"}
    assert LiveExecutor._extract_actual_price(_order(), response) is None


# --------------------------------------------------------------- execute()


@async_test
async def test_execute_rejects_order_without_amount_usd():
    client = _FakeClient()
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.execute(_order(amount_usd=None))

    assert not result.success
    assert client.call_log == []


@async_test
async def test_execute_rejects_order_exceeding_max_live_trade_usd():
    client = _FakeClient()
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("5"))

    result = await executor.execute(_order(amount_usd="10"))

    assert not result.success
    assert "exceeds max_live_trade_usd" in result.reason
    assert client.call_log == []


@async_test
async def test_execute_rejects_when_balance_check_raises():
    client = _FakeClient(balance_response=PolyException("network down"))
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.execute(_order(amount_usd="10"))

    assert not result.success
    assert "Balance check failed" in result.reason
    assert client.call_log == ["get_balance_allowance"]


@async_test
async def test_execute_rejects_when_balance_insufficient():
    client = _FakeClient(balance_response={"balance": "5000000"})  # $5
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.execute(_order(amount_usd="10"))

    assert not result.success
    assert "Insufficient balance" in result.reason
    assert client.call_log == ["get_balance_allowance"]


@async_test
async def test_execute_places_order_and_reports_success_on_fill():
    client = _FakeClient(
        balance_response={"balance": "50000000"},  # $50
        order_response={"transactionsHashes": ["0xdeadbeef"]},
    )
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.execute(_order(amount_usd="10"))

    assert result.success
    assert client.call_log == ["get_balance_allowance", "create_and_post_market_order"]


@async_test
async def test_execute_reports_actual_price_from_fill_amounts():
    """The recorded entry price must come from what the exchange actually
    filled, not the pre-trade snapshot ask -- that's the whole point of
    reading makingAmount/takingAmount back off the response.
    """
    client = _FakeClient(
        balance_response={"balance": "50000000"},
        order_response={
            "transactionsHashes": ["0xdeadbeef"],
            "makingAmount": "6000000",
            "takingAmount": "10000000",
        },
    )
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.execute(_order(amount_usd="10"))

    assert result.actual_price == Decimal("0.6")


@async_test
async def test_execute_actual_price_none_on_rejection():
    client = _FakeClient(
        balance_response={"balance": "50000000"},
        order_response={"error": "order rejected by exchange"},
    )
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.execute(_order(amount_usd="10"))

    assert result.actual_price is None


@async_test
async def test_execute_reports_failure_when_order_response_indicates_rejection():
    client = _FakeClient(
        balance_response={"balance": "50000000"},
        order_response={"error": "order rejected by exchange"},
    )
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.execute(_order(amount_usd="10"))

    assert not result.success


@async_test
async def test_execute_rejects_when_order_post_raises():
    client = _FakeClient(
        balance_response={"balance": "50000000"},
        order_response=PolyApiException(error_msg="exchange rejected"),
    )
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.execute(_order(amount_usd="10"))

    assert not result.success
    assert "Order failed" in result.reason


# ------------------------------------------------------------ get_balance_usd


@async_test
async def test_get_balance_usd_returns_dollar_amount():
    client = _FakeClient(balance_response={"balance": "25000000"})
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    assert await executor.get_balance_usd() == Decimal("25")


@async_test
async def test_get_balance_usd_returns_none_on_api_failure():
    """A transient API hiccup must read as "can't confirm", never as a
    zero balance that would trip the wallet stop-floor.
    """
    client = _FakeClient(balance_response=PolyException("timeout"))
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    assert await executor.get_balance_usd() is None


# --------------------------------------------------- LiveExecutor resting orders


@async_test
async def test_place_resting_order_rejects_without_limit_price():
    client = _FakeClient()
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.place_resting_order(
        _resting_order(limit_price=None), purpose=OrderPurpose.ENTRY, profile_id="main"
    )

    assert not result.success
    assert result.handle is None
    assert client.call_log == []


@async_test
async def test_place_resting_order_rejects_over_ceiling():
    client = _FakeClient()
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("5"))

    result = await executor.place_resting_order(
        _resting_order(amount_usd="10"), purpose=OrderPurpose.ENTRY, profile_id="main"
    )

    assert not result.success
    assert client.call_log == []


@async_test
async def test_place_resting_order_success_returns_handle():
    client = _FakeClient(
        balance_response={"balance": "50000000"},
        resting_order_response={"success": True, "orderID": "order-1"},
    )
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.place_resting_order(
        _resting_order(amount_usd="10", limit_price="0.5"),
        purpose=OrderPurpose.ENTRY,
        profile_id="main",
    )

    assert result.success
    assert result.handle is not None
    assert result.handle.order_id == "order-1"
    assert result.handle.profile_id == "main"
    assert result.handle.purpose == OrderPurpose.ENTRY
    assert client.call_log == ["get_balance_allowance", "create_and_post_order"]


@async_test
async def test_place_resting_order_rejects_when_response_has_no_order_id():
    client = _FakeClient(
        balance_response={"balance": "50000000"},
        resting_order_response={"success": True},
    )
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.place_resting_order(
        _resting_order(), purpose=OrderPurpose.ENTRY, profile_id="main"
    )

    assert not result.success
    assert result.handle is None


@async_test
async def test_place_resting_order_rejects_on_error_response():
    client = _FakeClient(
        balance_response={"balance": "50000000"},
        resting_order_response={"errorMsg": "book crossed self"},
    )
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.place_resting_order(
        _resting_order(), purpose=OrderPurpose.ENTRY, profile_id="main"
    )

    assert not result.success


@async_test
async def test_place_resting_order_rejects_when_post_raises():
    client = _FakeClient(
        balance_response={"balance": "50000000"},
        resting_order_response=PolyApiException(error_msg="exchange rejected"),
    )
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))

    result = await executor.place_resting_order(
        _resting_order(), purpose=OrderPurpose.ENTRY, profile_id="main"
    )

    assert not result.success
    assert "Resting order failed" in result.reason


@async_test
async def test_cancel_resting_order_success():
    client = _FakeClient(cancel_response={"success": True})
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))
    handle = RestingOrderHandle(
        order_id="order-1",
        profile_id="main",
        token_id="123",
        outcome=Outcome.UP,
        side=OrderSide.BUY,
        limit_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
        purpose=OrderPurpose.ENTRY,
    )

    assert await executor.cancel_resting_order(handle) is True
    assert client.call_log == ["cancel_order"]


@async_test
async def test_cancel_resting_order_false_when_raises():
    client = _FakeClient(cancel_response=PolyException("network down"))
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))
    handle = RestingOrderHandle(
        order_id="order-1",
        profile_id="main",
        token_id="123",
        outcome=Outcome.UP,
        side=OrderSide.BUY,
        limit_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
        purpose=OrderPurpose.ENTRY,
    )

    assert await executor.cancel_resting_order(handle) is False


@async_test
async def test_poll_resting_order_maps_matched_to_filled():
    client = _FakeClient(get_order_response={"status": "MATCHED"})
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))
    handle = RestingOrderHandle(
        order_id="order-1",
        profile_id="main",
        token_id="123",
        outcome=Outcome.UP,
        side=OrderSide.BUY,
        limit_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
        purpose=OrderPurpose.ENTRY,
    )

    assert await executor.poll_resting_order(handle) == OrderStatus.FILLED


@async_test
async def test_poll_resting_order_maps_canceled_to_cancelled():
    client = _FakeClient(get_order_response={"status": "CANCELED"})
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))
    handle = RestingOrderHandle(
        order_id="order-1",
        profile_id="main",
        token_id="123",
        outcome=Outcome.UP,
        side=OrderSide.BUY,
        limit_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
        purpose=OrderPurpose.ENTRY,
    )

    assert await executor.poll_resting_order(handle) == OrderStatus.CANCELLED


@async_test
async def test_poll_resting_order_unrecognized_status_stays_open():
    """An unrecognized/missing status must read as still-open, not
    silently mis-close a real position.
    """
    client = _FakeClient(get_order_response={"status": "LIVE"})
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))
    handle = RestingOrderHandle(
        order_id="order-1",
        profile_id="main",
        token_id="123",
        outcome=Outcome.UP,
        side=OrderSide.BUY,
        limit_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
        purpose=OrderPurpose.ENTRY,
    )

    assert await executor.poll_resting_order(handle) == OrderStatus.OPEN


@async_test
async def test_poll_resting_order_stays_open_when_get_order_raises():
    client = _FakeClient(get_order_response=PolyException("timeout"))
    executor = LiveExecutor(client, max_live_trade_usd=Decimal("100"))
    handle = RestingOrderHandle(
        order_id="order-1",
        profile_id="main",
        token_id="123",
        outcome=Outcome.UP,
        side=OrderSide.BUY,
        limit_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
        purpose=OrderPurpose.ENTRY,
    )

    assert await executor.poll_resting_order(handle) == OrderStatus.OPEN


# --------------------------------------------------- PaperExecutor resting orders


@async_test
async def test_paper_place_resting_order_returns_handle():
    executor = PaperExecutor()

    result = await executor.place_resting_order(
        _resting_order(amount_usd="10", limit_price="0.5"),
        purpose=OrderPurpose.ENTRY,
        profile_id="main",
    )

    assert result.success
    assert result.handle is not None
    assert result.handle.profile_id == "main"


@async_test
async def test_paper_poll_resting_order_requires_market_price():
    executor = PaperExecutor()
    result = await executor.place_resting_order(
        _resting_order(), purpose=OrderPurpose.ENTRY, profile_id="main"
    )

    with pytest.raises(ValueError):
        await executor.poll_resting_order(result.handle)


@async_test
async def test_paper_buy_fills_when_ask_crosses_limit_price():
    executor = PaperExecutor()
    result = await executor.place_resting_order(
        _resting_order(limit_price="0.5", side=OrderSide.BUY),
        purpose=OrderPurpose.ENTRY,
        profile_id="main",
    )

    still_open = await executor.poll_resting_order(
        result.handle, market_price=BestPrices(best_bid=None, best_ask=Decimal("0.6"))
    )
    assert still_open == OrderStatus.OPEN

    filled = await executor.poll_resting_order(
        result.handle, market_price=BestPrices(best_bid=None, best_ask=Decimal("0.5"))
    )
    assert filled == OrderStatus.FILLED


@async_test
async def test_paper_sell_fills_when_bid_crosses_limit_price():
    executor = PaperExecutor()
    result = await executor.place_resting_order(
        _resting_order(limit_price="0.6", side=OrderSide.SELL),
        purpose=OrderPurpose.TAKE_PROFIT,
        profile_id="main",
    )

    still_open = await executor.poll_resting_order(
        result.handle, market_price=BestPrices(best_bid=Decimal("0.5"), best_ask=None)
    )
    assert still_open == OrderStatus.OPEN

    filled = await executor.poll_resting_order(
        result.handle, market_price=BestPrices(best_bid=Decimal("0.6"), best_ask=None)
    )
    assert filled == OrderStatus.FILLED


@async_test
async def test_paper_cancel_resting_order_removes_it():
    executor = PaperExecutor()
    result = await executor.place_resting_order(
        _resting_order(), purpose=OrderPurpose.ENTRY, profile_id="main"
    )

    assert await executor.cancel_resting_order(result.handle) is True
    assert (
        await executor.poll_resting_order(
            result.handle, market_price=BestPrices(best_bid=None, best_ask=Decimal("0.1"))
        )
        == OrderStatus.CANCELLED
    )


# ------------------------------------------------------------ SwitchableExecutor


class _RecordingExecutor:
    """Stands in for either side of a SwitchableExecutor -- records every
    execute() call so tests can assert which one actually ran.
    """

    def __init__(self, *, balance: Decimal | None = None) -> None:
        self.executed: list[OrderIntent] = []
        self._balance = balance

    async def execute(self, order: OrderIntent) -> ExecutionResult:
        self.executed.append(order)
        return ExecutionResult(success=True, reason="ok")

    async def get_balance_usd(self) -> Decimal | None:
        return self._balance


@async_test
async def test_switchable_executor_starts_live():
    live = _RecordingExecutor(balance=Decimal("50"))
    paper = _RecordingExecutor(balance=None)
    switchable = SwitchableExecutor(live, paper)

    assert switchable.is_live
    await switchable.execute(_order())
    assert live.executed and not paper.executed
    assert await switchable.get_balance_usd() == Decimal("50")


@async_test
async def test_switchable_executor_trip_to_paper_switches_delegate():
    live = _RecordingExecutor(balance=Decimal("50"))
    paper = _RecordingExecutor(balance=None)
    switchable = SwitchableExecutor(live, paper)

    switchable.trip_to_paper("3 consecutive losses")

    assert not switchable.is_live
    await switchable.execute(_order())
    assert paper.executed and not live.executed
    assert await switchable.get_balance_usd() is None


@async_test
async def test_switchable_executor_trip_to_paper_is_permanent():
    """Once tripped there's no going back for the rest of the run -- a
    second trip_to_paper() call must stay a no-op, not somehow re-arm.
    """
    live = _RecordingExecutor()
    paper = _RecordingExecutor()
    switchable = SwitchableExecutor(live, paper)

    switchable.trip_to_paper("first trip")
    switchable.trip_to_paper("second trip")

    assert not switchable.is_live
    await switchable.execute(_order())
    assert paper.executed and not live.executed


@async_test
async def test_switchable_executor_delegates_real_live_executor():
    """End-to-end with an actual LiveExecutor/PaperExecutor pair, not just
    fakes -- confirms SwitchableExecutor is a drop-in TradeExecutor.
    """
    client = _FakeClient(
        balance_response={"balance": "50000000"},
        order_response={"transactionsHashes": ["0xdeadbeef"]},
    )
    switchable = SwitchableExecutor(
        LiveExecutor(client, max_live_trade_usd=Decimal("100")), PaperExecutor()
    )

    result = await switchable.execute(_order(amount_usd="10"))
    assert result.success
    assert client.call_log == ["get_balance_allowance", "create_and_post_market_order"]

    switchable.trip_to_paper("test")
    result = await switchable.execute(_order(amount_usd="10"))
    assert result.success
    assert "Paper trade accepted" in result.reason
    # No further calls reached the real client after tripping.
    assert client.call_log == ["get_balance_allowance", "create_and_post_market_order"]