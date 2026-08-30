"""Tests for trading/orders/bracket.py's OCO (one-cancels-other) logic --
placing both exit legs, cancelling whichever leg didn't fill first, and
cleaning up on window-end.
"""

from __future__ import annotations

import asyncio
import functools
from decimal import Decimal

import pytest

from strategies.result import BracketSpec, OrderIntent
from strategies.types import Outcome, OrderSide, TimeInForce
from trading.orders.bracket import BracketHandles, BracketManager
from trading.orders.types import OrderPurpose, RestingOrderHandle, RestingOrderResult


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


def _exit_order(limit_price: str) -> OrderIntent:
    return OrderIntent(
        outcome=Outcome.UP,
        side=OrderSide.SELL,
        token_id="tok-1",
        amount_usd=Decimal("10"),
        limit_price=Decimal(limit_price),
        time_in_force=TimeInForce.GTC,
    )


def _handle(order_id: str, purpose: OrderPurpose) -> RestingOrderHandle:
    return RestingOrderHandle(
        order_id=order_id,
        profile_id="main",
        token_id="tok-1",
        outcome=Outcome.UP,
        side=OrderSide.SELL,
        limit_price=Decimal("0.6") if purpose == OrderPurpose.TAKE_PROFIT else Decimal("0.4"),
        amount_usd=Decimal("10"),
        purpose=purpose,
    )


class _FakeExecutor:
    def __init__(self, *, place_results: dict[OrderPurpose, RestingOrderResult]):
        self._place_results = place_results
        self.cancelled: list[RestingOrderHandle] = []
        self.placed: list[OrderPurpose] = []

    async def place_resting_order(self, order, *, purpose, profile_id):
        self.placed.append(purpose)
        return self._place_results[purpose]

    async def cancel_resting_order(self, handle) -> bool:
        self.cancelled.append(handle)
        return True


@async_test
async def test_open_places_both_legs_and_returns_handles():
    tp_handle = _handle("tp-1", OrderPurpose.TAKE_PROFIT)
    sl_handle = _handle("sl-1", OrderPurpose.STOP_LOSS)
    executor = _FakeExecutor(
        place_results={
            OrderPurpose.TAKE_PROFIT: RestingOrderResult(success=True, reason="ok", handle=tp_handle),
            OrderPurpose.STOP_LOSS: RestingOrderResult(success=True, reason="ok", handle=sl_handle),
        }
    )
    spec = BracketSpec(take_profit=_exit_order("0.6"), stop_loss=_exit_order("0.4"))

    handles = await BracketManager().open(executor=executor, profile_id="main", spec=spec)

    assert handles == BracketHandles(take_profit=tp_handle, stop_loss=sl_handle)
    assert executor.cancelled == []


@async_test
async def test_open_cancels_placed_leg_when_the_other_is_rejected():
    """A single-sided resting exit is worse than none -- if either leg
    fails to place, the one that did must be cancelled.
    """
    tp_handle = _handle("tp-1", OrderPurpose.TAKE_PROFIT)
    executor = _FakeExecutor(
        place_results={
            OrderPurpose.TAKE_PROFIT: RestingOrderResult(success=True, reason="ok", handle=tp_handle),
            OrderPurpose.STOP_LOSS: RestingOrderResult(success=False, reason="rejected", handle=None),
        }
    )
    spec = BracketSpec(take_profit=_exit_order("0.6"), stop_loss=_exit_order("0.4"))

    handles = await BracketManager().open(executor=executor, profile_id="main", spec=spec)

    assert handles is None
    assert executor.cancelled == [tp_handle]


@async_test
async def test_open_returns_none_when_both_legs_are_rejected():
    executor = _FakeExecutor(
        place_results={
            OrderPurpose.TAKE_PROFIT: RestingOrderResult(success=False, reason="rejected", handle=None),
            OrderPurpose.STOP_LOSS: RestingOrderResult(success=False, reason="rejected", handle=None),
        }
    )
    spec = BracketSpec(take_profit=_exit_order("0.6"), stop_loss=_exit_order("0.4"))

    handles = await BracketManager().open(executor=executor, profile_id="main", spec=spec)

    assert handles is None
    assert executor.cancelled == []


@async_test
async def test_on_leg_filled_cancels_sibling():
    filled = _handle("tp-1", OrderPurpose.TAKE_PROFIT)
    sibling = _handle("sl-1", OrderPurpose.STOP_LOSS)
    executor = _FakeExecutor(place_results={})

    await BracketManager().on_leg_filled(executor=executor, filled=filled, sibling=sibling)

    assert executor.cancelled == [sibling]


@async_test
async def test_cancel_all_cancels_both_legs():
    tp_handle = _handle("tp-1", OrderPurpose.TAKE_PROFIT)
    sl_handle = _handle("sl-1", OrderPurpose.STOP_LOSS)
    executor = _FakeExecutor(place_results={})
    handles = BracketHandles(take_profit=tp_handle, stop_loss=sl_handle)

    await BracketManager().cancel_all(executor=executor, handles=handles)

    assert executor.cancelled == [tp_handle, sl_handle]


# ------------------------------------------------------- single-leg brackets
# (stop_loss/take_profit is None -- see strategies/chess.py, which is the
# first strategy that can independently omit either leg.)


def test_bracket_spec_rejects_both_legs_none():
    with pytest.raises(ValueError, match="at least one"):
        BracketSpec(take_profit=None, stop_loss=None)


@async_test
async def test_open_places_only_take_profit_when_stop_loss_is_none():
    tp_handle = _handle("tp-1", OrderPurpose.TAKE_PROFIT)
    executor = _FakeExecutor(
        place_results={
            OrderPurpose.TAKE_PROFIT: RestingOrderResult(success=True, reason="ok", handle=tp_handle),
        }
    )
    spec = BracketSpec(take_profit=_exit_order("0.6"), stop_loss=None)

    handles = await BracketManager().open(executor=executor, profile_id="main", spec=spec)

    assert handles == BracketHandles(take_profit=tp_handle, stop_loss=None)
    assert executor.placed == [OrderPurpose.TAKE_PROFIT]
    assert executor.cancelled == []


@async_test
async def test_open_places_only_stop_loss_when_take_profit_is_none():
    sl_handle = _handle("sl-1", OrderPurpose.STOP_LOSS)
    executor = _FakeExecutor(
        place_results={
            OrderPurpose.STOP_LOSS: RestingOrderResult(success=True, reason="ok", handle=sl_handle),
        }
    )
    spec = BracketSpec(take_profit=None, stop_loss=_exit_order("0.4"))

    handles = await BracketManager().open(executor=executor, profile_id="main", spec=spec)

    assert handles == BracketHandles(take_profit=None, stop_loss=sl_handle)
    assert executor.placed == [OrderPurpose.STOP_LOSS]
    assert executor.cancelled == []


@async_test
async def test_open_returns_none_when_the_only_requested_leg_is_rejected():
    executor = _FakeExecutor(
        place_results={
            OrderPurpose.TAKE_PROFIT: RestingOrderResult(success=False, reason="rejected", handle=None),
        }
    )
    spec = BracketSpec(take_profit=_exit_order("0.6"), stop_loss=None)

    handles = await BracketManager().open(executor=executor, profile_id="main", spec=spec)

    assert handles is None
    assert executor.cancelled == []


@async_test
async def test_on_leg_filled_is_a_no_op_when_there_is_no_sibling():
    filled = _handle("tp-1", OrderPurpose.TAKE_PROFIT)
    executor = _FakeExecutor(place_results={})

    await BracketManager().on_leg_filled(executor=executor, filled=filled, sibling=None)

    assert executor.cancelled == []


@async_test
async def test_cancel_all_skips_the_leg_that_was_never_placed():
    tp_handle = _handle("tp-1", OrderPurpose.TAKE_PROFIT)
    executor = _FakeExecutor(place_results={})
    handles = BracketHandles(take_profit=tp_handle, stop_loss=None)

    await BracketManager().cancel_all(executor=executor, handles=handles)

    assert executor.cancelled == [tp_handle]
