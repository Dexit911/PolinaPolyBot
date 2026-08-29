"""Tests for bot/session/resting_orders.py -- the orchestration glue that
interprets trading/orders/tracker.py's fill events: promoting a filled
entry, opening/closing exit brackets, and routing a closed position to
settlement. Uses real PaperExecutor instances (they already implement the
full resting-order Protocol) rather than fakes, so BracketManager's own
place/cancel calls exercise real behavior too.
"""

from __future__ import annotations

import asyncio
import functools
from decimal import Decimal

from bot.session.resting_orders import (
    cleanup_unfilled_orders,
    gather_open_handles,
    handle_resting_order_events,
)
from strategies.result import BracketSpec, OrderIntent
from strategies.types import Outcome, OrderSide, TimeInForce
from trading.execution import PaperExecutor
from trading.funds import BalanceService, LiveLossGuard, PortfolioBank, PortfolioBankSettings
from trading.orders.bracket import BracketHandles, BracketManager
from trading.orders.tracker import OrderFillEvent
from trading.orders.types import OrderPurpose, OrderStatus, RestingOrderHandle
from trading.profiles import Profile, ProfileRuntime
from trading.risk_rules import RiskSettings
from trading.session_state import EntryContext, SessionState
from trading.trade_history import TradeHistory


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class _RecordingStrategy:
    def __init__(self) -> None:
        self.submitted_calls: list[bool] = []

    def on_order_result(self, *, submitted: bool) -> None:
        self.submitted_calls.append(submitted)


def _runtime(profile_id: str = "main") -> ProfileRuntime:
    profile = Profile(
        profile_id=profile_id,
        display_name=profile_id,
        enabled=True,
        signature_type=3,
        max_trade_usd=Decimal("100"),
        risk_settings=RiskSettings(enabled=False),
        portfolio_bank_settings=PortfolioBankSettings(starting_balance_usd=Decimal("100")),
    )
    executor = PaperExecutor()
    return ProfileRuntime(
        profile=profile,
        executor=executor,
        balance_service=BalanceService(executor, profile.risk_settings),
        bank=PortfolioBank(Decimal("100")),
        live_loss_guard=LiveLossGuard(executor=None, limit=None),
    )


def _entry_handle(profile_id: str = "main") -> RestingOrderHandle:
    return RestingOrderHandle(
        order_id=f"{profile_id}-entry",
        profile_id=profile_id,
        token_id="tok-1",
        outcome=Outcome.UP,
        side=OrderSide.BUY,
        limit_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
        purpose=OrderPurpose.ENTRY,
    )


def _exit_order(limit_price: str) -> OrderIntent:
    return OrderIntent(
        outcome=Outcome.UP,
        side=OrderSide.SELL,
        token_id="tok-1",
        amount_usd=Decimal("10"),
        limit_price=Decimal(limit_price),
        time_in_force=TimeInForce.GTC,
    )


# ---------------------------------------------------------- gather_open_handles


def test_gather_open_handles_combines_pending_and_bracket_legs():
    session_state = SessionState(market_slug="btc-updown-test")
    entry_handle = _entry_handle()
    session_state.pending_orders["other"] = entry_handle
    tp = RestingOrderHandle(
        order_id="tp", profile_id="main", token_id="tok-1", outcome=Outcome.UP,
        side=OrderSide.SELL, limit_price=Decimal("0.6"), amount_usd=Decimal("10"),
        purpose=OrderPurpose.TAKE_PROFIT,
    )
    sl = RestingOrderHandle(
        order_id="sl", profile_id="main", token_id="tok-1", outcome=Outcome.UP,
        side=OrderSide.SELL, limit_price=Decimal("0.4"), amount_usd=Decimal("10"),
        purpose=OrderPurpose.STOP_LOSS,
    )
    session_state.open_brackets["main"] = BracketHandles(take_profit=tp, stop_loss=sl)

    handles = gather_open_handles(session_state)

    assert set(handles) == {entry_handle, tp, sl}


# ----------------------------------------------------- handle_resting_order_events


@async_test
async def test_entry_fill_promotes_to_session_entries_and_notifies_strategy():
    runtime = _runtime()
    session_state = SessionState(market_slug="btc-updown-test")
    handle = _entry_handle()
    session_state.pending_orders["main"] = handle
    session_state.awaiting_entry_result = True
    strategy = _RecordingStrategy()

    await handle_resting_order_events(
        events=[OrderFillEvent(handle=handle, status=OrderStatus.FILLED)],
        session_state=session_state,
        profile_runtimes={"main": runtime},
        strategy=strategy,
        bracket_manager=BracketManager(),
        trade_history=TradeHistory(),
        bot_id="test-bot",
        strategy_key="nastradamus",
        market_key="btc-5m",
        now_ms=1000,
    )

    assert session_state.pending_orders == {}
    assert session_state.entries["main"].entry_price == Decimal("0.5")
    assert session_state.entries["main"].amount_usd == Decimal("10")
    assert session_state.awaiting_entry_result is False
    assert strategy.submitted_calls == [True]


@async_test
async def test_entry_fill_opens_bracket_when_spec_attached():
    runtime = _runtime()
    session_state = SessionState(market_slug="btc-updown-test")
    handle = _entry_handle()
    session_state.pending_orders["main"] = handle
    spec = BracketSpec(take_profit=_exit_order("0.6"), stop_loss=_exit_order("0.4"))
    session_state.pending_brackets["main"] = spec

    await handle_resting_order_events(
        events=[OrderFillEvent(handle=handle, status=OrderStatus.FILLED)],
        session_state=session_state,
        profile_runtimes={"main": runtime},
        strategy=_RecordingStrategy(),
        bracket_manager=BracketManager(),
        trade_history=TradeHistory(),
        bot_id="test-bot",
        strategy_key="nastradamus",
        market_key="btc-5m",
        now_ms=1000,
    )

    assert "main" not in session_state.pending_brackets
    assert "main" in session_state.open_brackets
    opened = session_state.open_brackets["main"]
    assert opened.take_profit.limit_price == Decimal("0.6")
    assert opened.stop_loss.limit_price == Decimal("0.4")


@async_test
async def test_entry_cancelled_with_nothing_else_pending_reports_submitted_false():
    runtime = _runtime()
    session_state = SessionState(market_slug="btc-updown-test")
    handle = _entry_handle()
    session_state.pending_orders["main"] = handle
    session_state.awaiting_entry_result = True
    strategy = _RecordingStrategy()

    await handle_resting_order_events(
        events=[OrderFillEvent(handle=handle, status=OrderStatus.CANCELLED)],
        session_state=session_state,
        profile_runtimes={"main": runtime},
        strategy=strategy,
        bracket_manager=BracketManager(),
        trade_history=TradeHistory(),
        bot_id="test-bot",
        strategy_key="nastradamus",
        market_key="btc-5m",
        now_ms=1000,
    )

    assert session_state.entries == {}
    assert session_state.awaiting_entry_result is False
    assert strategy.submitted_calls == [False]


@async_test
async def test_exit_leg_fill_settles_bracket_and_cancels_sibling():
    runtime = _runtime()
    session_state = SessionState(market_slug="btc-updown-test")
    session_state.entries["main"] = EntryContext(
        outcome=Outcome.UP,
        price_difference=None,
        entered_at_ms=0,
        entry_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
    )
    tp_handle = RestingOrderHandle(
        order_id="tp", profile_id="main", token_id="tok-1", outcome=Outcome.UP,
        side=OrderSide.SELL, limit_price=Decimal("0.6"), amount_usd=Decimal("10"),
        purpose=OrderPurpose.TAKE_PROFIT,
    )
    sl_handle = RestingOrderHandle(
        order_id="sl", profile_id="main", token_id="tok-1", outcome=Outcome.UP,
        side=OrderSide.SELL, limit_price=Decimal("0.4"), amount_usd=Decimal("10"),
        purpose=OrderPurpose.STOP_LOSS,
    )
    session_state.open_brackets["main"] = BracketHandles(take_profit=tp_handle, stop_loss=sl_handle)
    trade_history = TradeHistory()

    await handle_resting_order_events(
        events=[OrderFillEvent(handle=tp_handle, status=OrderStatus.FILLED)],
        session_state=session_state,
        profile_runtimes={"main": runtime},
        strategy=_RecordingStrategy(),
        bracket_manager=BracketManager(),
        trade_history=trade_history,
        bot_id="test-bot",
        strategy_key="nastradamus",
        market_key="btc-5m",
        now_ms=1000,
    )

    assert "main" in session_state.closed_early
    assert "main" not in session_state.open_brackets
    # 10 / 0.5 = 20 shares, sold at 0.6 = 12, net +2 over the $100 seed.
    assert runtime.bank.current_balance() == Decimal("102")
    (record,) = trade_history.records
    assert record.close_reason == "take_profit"


# --------------------------------------------------------- cleanup_unfilled_orders


@async_test
async def test_cleanup_cancels_leftovers_and_notifies_false_once():
    runtime = _runtime()
    session_state = SessionState(market_slug="btc-updown-test")
    session_state.pending_orders["main"] = _entry_handle()
    session_state.awaiting_entry_result = True
    strategy = _RecordingStrategy()

    await cleanup_unfilled_orders(
        session_state=session_state,
        profile_runtimes={"main": runtime},
        strategy=strategy,
        bracket_manager=BracketManager(),
    )

    assert session_state.pending_orders == {}
    assert session_state.awaiting_entry_result is False
    assert strategy.submitted_calls == [False]


@async_test
async def test_cleanup_cancels_open_bracket_legs_and_leaves_entry_untouched():
    """A bracket that never resolved by window end falls back to holding
    to resolution -- the entry itself must stay in session_state.entries,
    only the two exit legs get cancelled.
    """
    runtime = _runtime()
    session_state = SessionState(market_slug="btc-updown-test")
    session_state.entries["main"] = EntryContext(
        outcome=Outcome.UP,
        price_difference=None,
        entered_at_ms=0,
        entry_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
    )
    tp_handle = RestingOrderHandle(
        order_id="tp", profile_id="main", token_id="tok-1", outcome=Outcome.UP,
        side=OrderSide.SELL, limit_price=Decimal("0.6"), amount_usd=Decimal("10"),
        purpose=OrderPurpose.TAKE_PROFIT,
    )
    sl_handle = RestingOrderHandle(
        order_id="sl", profile_id="main", token_id="tok-1", outcome=Outcome.UP,
        side=OrderSide.SELL, limit_price=Decimal("0.4"), amount_usd=Decimal("10"),
        purpose=OrderPurpose.STOP_LOSS,
    )
    session_state.open_brackets["main"] = BracketHandles(take_profit=tp_handle, stop_loss=sl_handle)

    await cleanup_unfilled_orders(
        session_state=session_state,
        profile_runtimes={"main": runtime},
        strategy=_RecordingStrategy(),
        bracket_manager=BracketManager(),
    )

    assert session_state.open_brackets == {}
    assert "main" in session_state.entries
    assert "main" not in session_state.closed_early
