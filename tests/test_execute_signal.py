"""Tests for bot/session/execute_signal.py: shared-slot release timing.

No network, no real waiting -- PaperExecutor always fills instantly and
TradingSlotArbiter's arbitration_seconds is set tiny.
"""

from __future__ import annotations

import asyncio
import functools
from decimal import Decimal

from bot.heartbeat import HeartbeatResult, HeartbeatStatus
from bot.session.execute_signal import execute_trade_signal
from market.state import LiveMarketState, MarketSnapshot
from strategies.result import OrderIntent, StrategyResult
from strategies.types import Outcome, OrderSide, TimeInForce
from trading.execution import ExecutionResult, PaperExecutor
from trading.funds import BalanceService, TradingSlotArbiter
from trading.risk_rules import RiskSettings
from trading.session_state import SessionState


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class _NoCycleStrategy:
    """Stand-in for a strategy like PolinaStrategy: at most one trade per
    session, no cross-session recovery -- has_open_trade_cycle is always
    False.
    """

    has_open_trade_cycle = False

    def on_order_result(self, *, submitted: bool, slot_denied: bool = False) -> None:
        pass


class _OpenCycleStrategy:
    """Stand-in for a strategy like CandleStreak mid-recovery --
    has_open_trade_cycle stays True across a filled order until its own
    cycle resolves later.
    """

    has_open_trade_cycle = True

    def on_order_result(self, *, submitted: bool, slot_denied: bool = False) -> None:
        pass


def _snapshot() -> MarketSnapshot:
    return MarketSnapshot(
        market_slug="btc-updown-test",
        market_window_start=0,
        market_window_end=300,
        price_to_beat=Decimal("100"),
        current_price=Decimal("101"),
        up_best_ask=Decimal("0.6"),
        down_best_ask=Decimal("0.4"),
        up_token_id="up-token",
        down_token_id="down-token",
        current_price_timestamp_ms=0,
        up_price_timestamp_ms=0,
        down_price_timestamp_ms=0,
        captured_at_ms=0,
    )


def _live_state(snapshot: MarketSnapshot) -> LiveMarketState:
    return LiveMarketState(
        market_slug=snapshot.market_slug,
        price_to_beat=snapshot.price_to_beat,
        market_window_start=snapshot.market_window_start,
        market_window_end=snapshot.market_window_end,
        up_token_id=snapshot.up_token_id,
        down_token_id=snapshot.down_token_id,
        current_price=snapshot.current_price,
        up_best_ask=snapshot.up_best_ask,
        down_best_ask=snapshot.down_best_ask,
        current_price_timestamp_ms=0,
        up_price_timestamp_ms=0,
        down_price_timestamp_ms=0,
    )


def _trade_signal(snapshot: MarketSnapshot) -> HeartbeatResult:
    order = OrderIntent(
        outcome=Outcome.UP,
        side=OrderSide.BUY,
        token_id=snapshot.up_token_id,
        amount_usd=Decimal("5"),
        time_in_force=TimeInForce.FOK,
        buy_slippage=None,
        price_difference_slippage=None,
    )
    return HeartbeatResult(
        status=HeartbeatStatus.TRADE_SIGNAL,
        reason="test signal",
        snapshot=snapshot,
        strategy_result=StrategyResult(reason="test signal", order=order),
    )


async def _execute(strategy, *, bot_id: str, arbiter: TradingSlotArbiter) -> None:
    snapshot = _snapshot()
    balance_service = BalanceService(PaperExecutor(), RiskSettings(enabled=False))
    await execute_trade_signal(
        result=_trade_signal(snapshot),
        executor=PaperExecutor(),
        session_state=SessionState(market_slug=snapshot.market_slug),
        live_state=_live_state(snapshot),
        arbiter=arbiter,
        balance_service=balance_service,
        bot_id=bot_id,
        strategy=strategy,
    )


@async_test
async def test_no_cycle_strategy_releases_slot_immediately_after_a_fill():
    """A strategy with has_open_trade_cycle=False (e.g. PolinaStrategy) must
    give up the shared trading slot the instant its trade fills, not hold
    it until bot/runner.py's post-session check -- otherwise a different-
    timeframe bot sharing the wallet is denied for the rest of this
    session's (possibly much longer) window for no reason. This is what
    used to make two Polina bots on different timeframes look like they
    were stuck waiting on each other.
    """
    arbiter = TradingSlotArbiter(["a", "b"], arbitration_seconds=0.01)

    await _execute(_NoCycleStrategy(), bot_id="a", arbiter=arbiter)

    assert arbiter.holder_id() is None


class _FakeLiveExecutor:
    """Stands in for LiveExecutor: reports a fixed actual_price, distinct
    from the snapshot's up_best_ask (0.6), so a test can tell which one
    session_state actually recorded.
    """

    def __init__(self, actual_price: Decimal) -> None:
        self._actual_price = actual_price

    async def execute(self, order: OrderIntent) -> ExecutionResult:
        return ExecutionResult(success=True, reason="filled", actual_price=self._actual_price)

    async def get_balance_usd(self) -> Decimal | None:
        return None


@async_test
async def test_records_actual_fill_price_over_the_snapshot_ask():
    """Once a live order reports back the price it actually filled at, that
    -- not the pre-trade ask snapshot -- is what must land in session_state,
    since it's the real number Polymarket charged.
    """
    snapshot = _snapshot()
    actual_price = Decimal("0.65")
    arbiter = TradingSlotArbiter(["a"], arbitration_seconds=0.01)
    balance_service = BalanceService(PaperExecutor(), RiskSettings(enabled=False))
    session_state = SessionState(market_slug=snapshot.market_slug)

    await execute_trade_signal(
        result=_trade_signal(snapshot),
        executor=_FakeLiveExecutor(actual_price),
        session_state=session_state,
        live_state=_live_state(snapshot),
        arbiter=arbiter,
        balance_service=balance_service,
        bot_id="a",
        strategy=_NoCycleStrategy(),
    )

    assert session_state.entry is not None
    assert session_state.entry.entry_price == actual_price
    assert session_state.entry.entry_price != snapshot.up_best_ask


@async_test
async def test_open_cycle_strategy_keeps_holding_the_slot_after_a_fill():
    """A strategy mid-cycle (has_open_trade_cycle=True, e.g. CandleStreak
    mid-recovery) must keep the slot after a fill -- only bot/runner.py's
    post-session check (once the cycle itself resolves) may release it.
    """
    arbiter = TradingSlotArbiter(["a", "b"], arbitration_seconds=0.01)

    await _execute(_OpenCycleStrategy(), bot_id="a", arbiter=arbiter)

    assert arbiter.holder_id() == "a"
