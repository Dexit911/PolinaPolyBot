"""Tests for bot/session/execute_signal.py: the per-wallet fan-out.

No network, no real waiting -- PaperExecutor always fills instantly.
"""

from __future__ import annotations

import asyncio
import functools
from decimal import Decimal

from bot.heartbeat import HeartbeatResult, HeartbeatStatus
from bot.session.execute_signal import execute_trade_signal
from market.state import LiveMarketState, MarketSnapshot
from strategies.result import BracketSpec, OrderIntent, StrategyResult
from strategies.types import Outcome, OrderSide, TimeInForce
from trading.execution import ExecutionResult, PaperExecutor
from trading.funds import BalanceService, LiveLossGuard, PortfolioBank
from trading.orders.types import OrderPurpose, RestingOrderHandle, RestingOrderResult
from trading.profiles import Profile, ProfileRuntime
from trading.risk_rules import RiskSettings
from trading.session_state import SessionState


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


def _profile(profile_id: str, *, enabled: bool = True) -> Profile:
    from trading.funds import PortfolioBankSettings

    return Profile(
        profile_id=profile_id,
        display_name=profile_id,
        enabled=enabled,
        signature_type=3,
        max_trade_usd=Decimal("100"),
        risk_settings=RiskSettings(enabled=False),
        portfolio_bank_settings=PortfolioBankSettings(starting_balance_usd=Decimal("50")),
    )


def _runtime(profile_id: str, executor, *, enabled: bool = True) -> ProfileRuntime:
    profile = _profile(profile_id, enabled=enabled)
    return ProfileRuntime(
        profile=profile,
        executor=executor,
        balance_service=BalanceService(executor, profile.risk_settings),
        bank=PortfolioBank(profile.portfolio_bank_settings.starting_balance_usd),
        live_loss_guard=LiveLossGuard(executor=None, limit=None),
    )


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


class _FakeExecutor:
    """Reports a fixed actual_price/success, distinct from the snapshot's
    up_best_ask (0.6), so a test can tell which one session_state actually
    recorded.
    """

    def __init__(self, *, success: bool = True, actual_price: Decimal | None = None) -> None:
        self._success = success
        self._actual_price = actual_price

    async def execute(self, order: OrderIntent) -> ExecutionResult:
        return ExecutionResult(
            success=self._success,
            reason="filled" if self._success else "rejected",
            actual_price=self._actual_price,
        )

    async def get_balance_usd(self) -> Decimal | None:
        return None


@async_test
async def test_fans_out_to_every_enabled_wallet():
    """One signal fills on every enabled wallet independently -- each gets
    its own entry recorded.
    """
    snapshot = _snapshot()
    session_state = SessionState(market_slug=snapshot.market_slug)
    strategy = _RecordingStrategy()
    profile_runtimes = {
        "alice": _runtime("alice", _FakeExecutor(actual_price=Decimal("0.61"))),
        "bob": _runtime("bob", _FakeExecutor(actual_price=Decimal("0.62"))),
    }

    await execute_trade_signal(
        result=_trade_signal(snapshot),
        session_state=session_state,
        live_state=_live_state(snapshot),
        profile_runtimes=profile_runtimes,
        bot_id="test-bot",
        strategy=strategy,
    )

    assert set(session_state.entries) == {"alice", "bob"}
    assert session_state.entries["alice"].entry_price == Decimal("0.61")
    assert session_state.entries["bob"].entry_price == Decimal("0.62")
    assert strategy.submitted_calls == [True]


@async_test
async def test_disabled_wallet_is_skipped():
    snapshot = _snapshot()
    session_state = SessionState(market_slug=snapshot.market_slug)
    strategy = _RecordingStrategy()
    profile_runtimes = {
        "alice": _runtime("alice", _FakeExecutor(), enabled=False),
        "bob": _runtime("bob", _FakeExecutor()),
    }

    await execute_trade_signal(
        result=_trade_signal(snapshot),
        session_state=session_state,
        live_state=_live_state(snapshot),
        profile_runtimes=profile_runtimes,
        bot_id="test-bot",
        strategy=strategy,
    )

    assert set(session_state.entries) == {"bob"}


@async_test
async def test_wallet_blocked_by_its_own_risk_rules_is_skipped_others_still_fill():
    snapshot = _snapshot()
    session_state = SessionState(market_slug=snapshot.market_slug)
    strategy = _RecordingStrategy()

    from trading.funds import PortfolioBankSettings

    blocked_profile = Profile(
        profile_id="blocked",
        display_name="blocked",
        enabled=True,
        signature_type=3,
        max_trade_usd=Decimal("100"),
        risk_settings=RiskSettings(enabled=True, min_wallet_balance_usd=Decimal("1000")),
        portfolio_bank_settings=PortfolioBankSettings(starting_balance_usd=Decimal("50")),
    )
    blocked_executor = PaperExecutor()
    blocked_runtime = ProfileRuntime(
        profile=blocked_profile,
        executor=blocked_executor,
        # PaperExecutor.get_balance_usd() always returns None, so a real
        # floor/ceiling check would normally never trip -- force the block
        # deterministically by making get_balance_usd() report $0 instead.
        balance_service=BalanceService(
            _FakeBalanceExecutor(Decimal("0")), blocked_profile.risk_settings
        ),
        bank=PortfolioBank(Decimal("50")),
        live_loss_guard=LiveLossGuard(executor=None, limit=None),
    )

    profile_runtimes = {
        "blocked": blocked_runtime,
        "bob": _runtime("bob", _FakeExecutor()),
    }

    await execute_trade_signal(
        result=_trade_signal(snapshot),
        session_state=session_state,
        live_state=_live_state(snapshot),
        profile_runtimes=profile_runtimes,
        bot_id="test-bot",
        strategy=strategy,
    )

    assert set(session_state.entries) == {"bob"}


class _FakeBalanceExecutor:
    def __init__(self, balance: Decimal) -> None:
        self._balance = balance

    async def execute(self, order: OrderIntent) -> ExecutionResult:
        raise AssertionError("should never be called on a wallet blocked by risk rules")

    async def get_balance_usd(self) -> Decimal | None:
        return self._balance


@async_test
async def test_rejected_order_on_one_wallet_does_not_block_others():
    snapshot = _snapshot()
    session_state = SessionState(market_slug=snapshot.market_slug)
    strategy = _RecordingStrategy()
    profile_runtimes = {
        "rejects": _runtime("rejects", _FakeExecutor(success=False)),
        "fills": _runtime("fills", _FakeExecutor(success=True, actual_price=Decimal("0.6"))),
    }

    await execute_trade_signal(
        result=_trade_signal(snapshot),
        session_state=session_state,
        live_state=_live_state(snapshot),
        profile_runtimes=profile_runtimes,
        bot_id="test-bot",
        strategy=strategy,
    )

    assert set(session_state.entries) == {"fills"}
    assert strategy.submitted_calls == [True]


@async_test
async def test_no_wallet_filling_reports_submitted_false():
    snapshot = _snapshot()
    session_state = SessionState(market_slug=snapshot.market_slug)
    strategy = _RecordingStrategy()
    profile_runtimes = {
        "rejects": _runtime("rejects", _FakeExecutor(success=False)),
    }

    await execute_trade_signal(
        result=_trade_signal(snapshot),
        session_state=session_state,
        live_state=_live_state(snapshot),
        profile_runtimes=profile_runtimes,
        bot_id="test-bot",
        strategy=strategy,
    )

    assert session_state.entries == {}
    assert strategy.submitted_calls == [False]


@async_test
async def test_records_actual_fill_price_over_the_snapshot_ask():
    """Once a live order reports back the price it actually filled at, that
    -- not the pre-trade ask snapshot -- is what must land in session_state,
    since it's the real number Polymarket charged.
    """
    snapshot = _snapshot()
    actual_price = Decimal("0.65")
    session_state = SessionState(market_slug=snapshot.market_slug)

    await execute_trade_signal(
        result=_trade_signal(snapshot),
        session_state=session_state,
        live_state=_live_state(snapshot),
        profile_runtimes={"a": _runtime("a", _FakeExecutor(actual_price=actual_price))},
        bot_id="test-bot",
        strategy=_RecordingStrategy(),
    )

    assert session_state.entries["a"].entry_price == actual_price
    assert session_state.entries["a"].entry_price != snapshot.up_best_ask


# ------------------------------------------------------------ GTC (resting) path


def _resting_trade_signal(snapshot: MarketSnapshot, *, bracket: BracketSpec | None = None) -> HeartbeatResult:
    order = OrderIntent(
        outcome=Outcome.UP,
        side=OrderSide.BUY,
        token_id=snapshot.up_token_id,
        amount_usd=Decimal("5"),
        limit_price=Decimal("0.5"),
        time_in_force=TimeInForce.GTC,
        bracket=bracket,
    )
    return HeartbeatResult(
        status=HeartbeatStatus.TRADE_SIGNAL,
        reason="test resting signal",
        snapshot=snapshot,
        strategy_result=StrategyResult(reason="test resting signal", order=order),
    )


class _FakeRestingExecutor:
    def __init__(self, *, success: bool = True) -> None:
        self._success = success

    async def execute(self, order: OrderIntent) -> ExecutionResult:
        raise AssertionError("GTC orders must go through place_resting_order, not execute")

    async def get_balance_usd(self) -> Decimal | None:
        return None

    async def place_resting_order(
        self, order: OrderIntent, *, purpose: OrderPurpose, profile_id: str
    ) -> RestingOrderResult:
        if not self._success:
            return RestingOrderResult(success=False, reason="rejected")
        handle = RestingOrderHandle(
            order_id=f"{profile_id}-order",
            profile_id=profile_id,
            token_id=order.token_id,
            outcome=order.outcome,
            side=order.side,
            limit_price=order.limit_price,
            amount_usd=order.amount_usd,
            purpose=purpose,
        )
        return RestingOrderResult(success=True, reason="resting", handle=handle)


@async_test
async def test_gtc_signal_places_resting_order_and_defers_result():
    """A GTC entry mustn't record an entry or notify the strategy
    immediately -- its fate is discovered later by bot/session/run.py's
    tracker loop, see SessionState.awaiting_entry_result.
    """
    snapshot = _snapshot()
    session_state = SessionState(market_slug=snapshot.market_slug)
    strategy = _RecordingStrategy()

    await execute_trade_signal(
        result=_resting_trade_signal(snapshot),
        session_state=session_state,
        live_state=_live_state(snapshot),
        profile_runtimes={"a": _runtime("a", _FakeRestingExecutor())},
        bot_id="test-bot",
        strategy=strategy,
    )

    assert session_state.entries == {}
    assert set(session_state.pending_orders) == {"a"}
    assert session_state.pending_orders["a"].purpose == OrderPurpose.ENTRY
    assert session_state.awaiting_entry_result is True
    assert strategy.submitted_calls == []


@async_test
async def test_gtc_signal_all_rejected_reports_submitted_false_immediately():
    snapshot = _snapshot()
    session_state = SessionState(market_slug=snapshot.market_slug)
    strategy = _RecordingStrategy()

    await execute_trade_signal(
        result=_resting_trade_signal(snapshot),
        session_state=session_state,
        live_state=_live_state(snapshot),
        profile_runtimes={"a": _runtime("a", _FakeRestingExecutor(success=False))},
        bot_id="test-bot",
        strategy=strategy,
    )

    assert session_state.pending_orders == {}
    assert session_state.awaiting_entry_result is False
    assert strategy.submitted_calls == [False]


@async_test
async def test_gtc_signal_attaches_bracket_to_pending_order():
    snapshot = _snapshot()
    session_state = SessionState(market_slug=snapshot.market_slug)
    strategy = _RecordingStrategy()
    exit_order = OrderIntent(
        outcome=Outcome.UP,
        side=OrderSide.SELL,
        token_id=snapshot.up_token_id,
        amount_usd=Decimal("5"),
        limit_price=Decimal("0.6"),
        time_in_force=TimeInForce.GTC,
    )
    bracket = BracketSpec(take_profit=exit_order, stop_loss=exit_order)

    await execute_trade_signal(
        result=_resting_trade_signal(snapshot, bracket=bracket),
        session_state=session_state,
        live_state=_live_state(snapshot),
        profile_runtimes={"a": _runtime("a", _FakeRestingExecutor())},
        bot_id="test-bot",
        strategy=strategy,
    )

    assert session_state.pending_brackets["a"] is bracket
