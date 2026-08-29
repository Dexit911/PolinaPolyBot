"""Tests for bot/settlement.py::settle_session -- specifically that it
feeds each wallet's resolved win/loss into that wallet's own optional
LiveLossGuard, without which trading/funds::LiveLossGuard.record_session()
would never be reached by anything.

No network -- resolve_session_outcome (which calls Gamma) is monkeypatched
rather than exercised for real, matching the rest of this suite (no
network calls, no waiting on a real market boundary).
"""

from __future__ import annotations

import asyncio
import functools
from decimal import Decimal

import bot.settlement as settlement_module
from bot.settlement import settle_bracket_fill, settle_session
from strategies.types import Outcome
from trading.execution import PaperExecutor, SwitchableExecutor
from trading.funds import BalanceService, LiveLossGuard, PortfolioBank
from trading.profiles import Profile, ProfileRuntime
from trading.risk_rules import RiskSettings
from trading.risk_state import RiskState
from trading.session_state import EntryContext, SessionState
from trading.trade_history import TradeHistory


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class _StubStrategy:
    def on_session_resolved(self, **kwargs):
        return None


class _StubLiveExecutor:
    async def execute(self, order):  # pragma: no cover - unused here
        raise NotImplementedError

    async def get_balance_usd(self):  # pragma: no cover - unused here
        return None


def _profile(profile_id: str = "main") -> Profile:
    from trading.funds import PortfolioBankSettings

    return Profile(
        profile_id=profile_id,
        display_name=profile_id,
        enabled=True,
        signature_type=3,
        max_trade_usd=Decimal("100"),
        risk_settings=RiskSettings(enabled=False),
        portfolio_bank_settings=PortfolioBankSettings(starting_balance_usd=Decimal("100")),
    )


def _runtime(profile_id: str = "main", *, live_loss_guard: LiveLossGuard | None = None) -> ProfileRuntime:
    profile = _profile(profile_id)
    executor = PaperExecutor()
    return ProfileRuntime(
        profile=profile,
        executor=executor,
        balance_service=BalanceService(executor, profile.risk_settings),
        bank=PortfolioBank(Decimal("100")),
        live_loss_guard=live_loss_guard or LiveLossGuard(executor=None, limit=None),
    )


def _traded_session_state(
    *, profile_id: str = "main", amount_usd: str = "5", entry_price: str = "0.5"
) -> SessionState:
    session_state = SessionState(market_slug="btc-updown-test")
    session_state.record_signal_attempt()
    session_state.record_entry(
        profile_id,
        outcome=Outcome.UP,
        price_difference=None,
        entered_at_ms=0,
        entry_price=Decimal(entry_price),
        amount_usd=Decimal(amount_usd),
    )
    return session_state


async def _settle(session_state, *, resolved_outcome, profile_runtimes):
    async def _fake_resolve(**kwargs):
        return resolved_outcome

    original = settlement_module.resolve_session_outcome
    settlement_module.resolve_session_outcome = _fake_resolve
    try:
        await settle_session(
            session_state=session_state,
            risk_state=RiskState(),
            trade_history=TradeHistory(),
            profile_runtimes=profile_runtimes,
            strategy=_StubStrategy(),
            bot_id="test-bot",
            strategy_key="polina",
            market_key="btc-5m",
        )
    finally:
        settlement_module.resolve_session_outcome = original


@async_test
async def test_settle_session_records_loss_with_live_loss_guard():
    executor = SwitchableExecutor(_StubLiveExecutor(), PaperExecutor())
    guard = LiveLossGuard(executor=executor, limit=1)
    runtimes = {"main": _runtime(live_loss_guard=guard)}

    session_state = _traded_session_state()
    # Held UP, resolved DOWN -- a loss.
    await _settle(session_state, resolved_outcome=Outcome.DOWN, profile_runtimes=runtimes)

    assert not executor.is_live


@async_test
async def test_settle_session_records_win_with_live_loss_guard():
    executor = SwitchableExecutor(_StubLiveExecutor(), PaperExecutor())
    guard = LiveLossGuard(executor=executor, limit=1)
    runtimes = {"main": _runtime(live_loss_guard=guard)}

    session_state = _traded_session_state()
    # Held UP, resolved UP -- a win, never trips the guard.
    await _settle(session_state, resolved_outcome=Outcome.UP, profile_runtimes=runtimes)

    assert executor.is_live


@async_test
async def test_settle_session_with_inactive_live_loss_guard_is_a_no_op():
    """A LiveLossGuard built with executor=None/limit=None (paper-only, or
    the feature off) must not raise -- see LiveLossGuard._active()."""
    runtimes = {"main": _runtime()}
    session_state = _traded_session_state()
    await _settle(session_state, resolved_outcome=Outcome.DOWN, profile_runtimes=runtimes)


@async_test
async def test_settle_session_ignores_untraded_sessions():
    executor = SwitchableExecutor(_StubLiveExecutor(), PaperExecutor())
    guard = LiveLossGuard(executor=executor, limit=1)
    runtimes = {"main": _runtime(live_loss_guard=guard)}

    session_state = SessionState(market_slug="btc-updown-test")  # never traded
    await _settle(session_state, resolved_outcome=None, profile_runtimes=runtimes)

    assert executor.is_live


@async_test
async def test_settle_session_credits_each_wallets_own_bank_independently():
    """Two wallets that filled the same signal at different entry prices
    each get their own realized P&L credited to their own bank -- not a
    shared/aggregate figure."""
    runtime_a = _runtime("alice")
    runtime_b = _runtime("bob")
    runtimes = {"alice": runtime_a, "bob": runtime_b}

    session_state = SessionState(market_slug="btc-updown-test")
    session_state.record_signal_attempt()
    session_state.record_entry(
        "alice",
        outcome=Outcome.UP,
        price_difference=None,
        entered_at_ms=0,
        entry_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
    )
    session_state.record_entry(
        "bob",
        outcome=Outcome.UP,
        price_difference=None,
        entered_at_ms=0,
        entry_price=Decimal("0.25"),
        amount_usd=Decimal("10"),
    )

    await _settle(session_state, resolved_outcome=Outcome.UP, profile_runtimes=runtimes)

    # Alice bought at 0.5 (2x payout), Bob at 0.25 (4x payout) -- their
    # realized profit must differ, and each must only affect its own bank.
    assert runtime_a.bank.current_balance() != runtime_b.bank.current_balance()
    assert runtime_a.bank.current_balance() > Decimal("100")
    assert runtime_b.bank.current_balance() > runtime_a.bank.current_balance()


# --------------------------------------------------------- settle_bracket_fill


@async_test
async def test_settle_bracket_fill_credits_bank_on_profit():
    runtime = _runtime()
    session_state = SessionState(market_slug="btc-updown-test")
    entry = EntryContext(
        outcome=Outcome.UP,
        price_difference=None,
        entered_at_ms=0,
        entry_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
    )

    await settle_bracket_fill(
        session_state=session_state,
        profile_id="main",
        entry=entry,
        exit_price=Decimal("0.6"),
        close_reason="take_profit",
        trade_history=TradeHistory(),
        profile_runtimes={"main": runtime},
        bot_id="test-bot",
        strategy_key="nastradamus",
        market_key="btc-5m",
    )

    # 10 / 0.5 = 20 shares, sold at 0.6 = 12, net +2 over the $100 seed.
    assert runtime.bank.current_balance() == Decimal("102")


@async_test
async def test_settle_bracket_fill_marks_wallet_closed_early():
    runtime = _runtime()
    session_state = SessionState(market_slug="btc-updown-test")
    entry = EntryContext(
        outcome=Outcome.UP,
        price_difference=None,
        entered_at_ms=0,
        entry_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
    )

    await settle_bracket_fill(
        session_state=session_state,
        profile_id="main",
        entry=entry,
        exit_price=Decimal("0.4"),
        close_reason="stop_loss",
        trade_history=TradeHistory(),
        profile_runtimes={"main": runtime},
        bot_id="test-bot",
        strategy_key="nastradamus",
        market_key="btc-5m",
    )

    assert "main" in session_state.closed_early


@async_test
async def test_settle_bracket_fill_writes_ledger_row_with_exit_fields():
    runtime = _runtime()
    session_state = SessionState(market_slug="btc-updown-test")
    entry = EntryContext(
        outcome=Outcome.UP,
        price_difference=None,
        entered_at_ms=0,
        entry_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
    )
    trade_history = TradeHistory()

    await settle_bracket_fill(
        session_state=session_state,
        profile_id="main",
        entry=entry,
        exit_price=Decimal("0.6"),
        close_reason="take_profit",
        trade_history=trade_history,
        profile_runtimes={"main": runtime},
        bot_id="test-bot",
        strategy_key="nastradamus",
        market_key="btc-5m",
    )

    (record,) = trade_history.records
    assert record.close_reason == "take_profit"
    assert record.exit_price == Decimal("0.6")
    assert record.resolved_outcome is None
    assert record.won is True


@async_test
async def test_settle_bracket_fill_trips_live_loss_guard_on_loss():
    executor = SwitchableExecutor(_StubLiveExecutor(), PaperExecutor())
    guard = LiveLossGuard(executor=executor, limit=1)
    runtime = _runtime(live_loss_guard=guard)
    session_state = SessionState(market_slug="btc-updown-test")
    entry = EntryContext(
        outcome=Outcome.UP,
        price_difference=None,
        entered_at_ms=0,
        entry_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
    )

    await settle_bracket_fill(
        session_state=session_state,
        profile_id="main",
        entry=entry,
        exit_price=Decimal("0.4"),
        close_reason="stop_loss",
        trade_history=TradeHistory(),
        profile_runtimes={"main": runtime},
        bot_id="test-bot",
        strategy_key="nastradamus",
        market_key="btc-5m",
    )

    assert not executor.is_live


@async_test
async def test_settle_session_skips_wallets_closed_early():
    """A wallet already settled by settle_bracket_fill must not be
    credited again from resolved_outcome -- that would double-count the
    same position's profit.
    """
    runtime = _runtime()
    session_state = _traded_session_state(entry_price="0.5", amount_usd="10")

    await settle_bracket_fill(
        session_state=session_state,
        profile_id="main",
        entry=session_state.entries["main"],
        exit_price=Decimal("0.6"),
        close_reason="take_profit",
        trade_history=TradeHistory(),
        profile_runtimes={"main": runtime},
        bot_id="test-bot",
        strategy_key="nastradamus",
        market_key="btc-5m",
    )
    balance_after_bracket = runtime.bank.current_balance()

    # Session later resolves UP (a win, if it were re-processed) -- must
    # not touch the bank a second time now that the wallet is closed_early.
    await _settle(session_state, resolved_outcome=Outcome.UP, profile_runtimes={"main": runtime})

    assert runtime.bank.current_balance() == balance_after_bracket
