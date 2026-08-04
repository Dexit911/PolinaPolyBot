"""Tests for bot/settlement.py::settle_session -- specifically that it
feeds each session's resolved win/loss into the optional LiveLossGuard,
without which trading/funds::LiveLossGuard.record_session() would never
be reached by anything.

No network -- resolve_session_outcome (which calls Gamma) is monkeypatched
rather than exercised for real, matching the rest of this suite (no
network calls, no waiting on a real market boundary).
"""

from __future__ import annotations

import asyncio
import functools
import logging
from decimal import Decimal

import bot.settlement as settlement_module
from bot.logging_setup import TRADE_LOGGER_NAME
from bot.settlement import settle_session
from strategies.types import Outcome
from trading.execution import PaperExecutor, SwitchableExecutor
from trading.funds import LiveLossGuard, PortfolioBank
from trading.risk_state import RiskState
from trading.session_state import SessionState
from trading.trade_history import TradeHistory


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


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


def _traded_session_state(*, amount_usd: str = "5", entry_price: str = "0.5") -> SessionState:
    session_state = SessionState(market_slug="btc-updown-test")
    session_state.record_trade(
        outcome=Outcome.UP,
        entered_at_ms=0,
        entry_price=Decimal(entry_price),
        amount_usd=Decimal(amount_usd),
    )
    return session_state


async def _settle(session_state, *, resolved_outcome, live_loss_guard, is_live=False):
    async def _fake_resolve(**kwargs):
        return resolved_outcome

    original = settlement_module.resolve_session_outcome
    settlement_module.resolve_session_outcome = _fake_resolve
    try:
        await settle_session(
            session_state=session_state,
            risk_state=RiskState(),
            trade_history=TradeHistory(),
            bank=PortfolioBank(Decimal("100")),
            strategy=_StubStrategy(),
            bot_id="test-bot",
            strategy_key="polina",
            market_key="btc-5m",
            live_loss_guard=live_loss_guard,
            is_live=is_live,
        )
    finally:
        settlement_module.resolve_session_outcome = original


@async_test
async def test_settle_session_records_loss_with_live_loss_guard():
    executor = SwitchableExecutor(_StubLiveExecutor(), PaperExecutor())
    guard = LiveLossGuard(executor=executor, limit=1)

    session_state = _traded_session_state()
    # Held UP, resolved DOWN -- a loss.
    await _settle(session_state, resolved_outcome=Outcome.DOWN, live_loss_guard=guard)

    assert not executor.is_live


@async_test
async def test_settle_session_records_win_with_live_loss_guard():
    executor = SwitchableExecutor(_StubLiveExecutor(), PaperExecutor())
    guard = LiveLossGuard(executor=executor, limit=1)

    session_state = _traded_session_state()
    # Held UP, resolved UP -- a win, never trips the guard.
    await _settle(session_state, resolved_outcome=Outcome.UP, live_loss_guard=guard)

    assert executor.is_live


@async_test
async def test_settle_session_without_live_loss_guard_is_a_no_op():
    """live_loss_guard is optional -- omitting it must not raise."""
    session_state = _traded_session_state()
    await _settle(session_state, resolved_outcome=Outcome.DOWN, live_loss_guard=None)


@async_test
async def test_settle_session_ignores_untraded_sessions():
    executor = SwitchableExecutor(_StubLiveExecutor(), PaperExecutor())
    guard = LiveLossGuard(executor=executor, limit=1)

    session_state = SessionState(market_slug="btc-updown-test")  # never traded
    await _settle(session_state, resolved_outcome=None, live_loss_guard=guard)

    assert executor.is_live


def _capture_trade_records() -> _CaptureHandler:
    parent = logging.getLogger(TRADE_LOGGER_NAME)
    parent.setLevel(logging.INFO)
    parent.propagate = False
    handler = _CaptureHandler()
    parent.addHandler(handler)
    return handler


def _remove(handler: logging.Handler) -> None:
    logging.getLogger(TRADE_LOGGER_NAME).removeHandler(handler)


@async_test
async def test_settle_session_emits_session_resolved_with_is_live_tag():
    """notifications/handler.py only notifies session_resolved when
    is_live=True -- this is what settle_session must set correctly from
    the caller's is_live argument (see bot/runner.py::_is_live).
    """
    handler = _capture_trade_records()
    try:
        session_state = _traded_session_state(amount_usd="10", entry_price="0.5")
        # Held UP, resolved UP -- a win.
        await _settle(
            session_state, resolved_outcome=Outcome.UP, live_loss_guard=None, is_live=True
        )
        resolved = [r for r in handler.records if r.event == "trade_resolved"]
        assert len(resolved) == 1
        record = resolved[0]
        assert record.is_live is True
        assert record.won is True
        assert record.market_slug == "btc-updown-test"
        assert record.outcome_held == "up"
        assert record.resolved_outcome == "up"
        assert record.profit_usd == "10"
    finally:
        _remove(handler)


@async_test
async def test_settle_session_defaults_is_live_to_false():
    handler = _capture_trade_records()
    try:
        session_state = _traded_session_state()
        await _settle(session_state, resolved_outcome=Outcome.DOWN, live_loss_guard=None)
        (record,) = [r for r in handler.records if r.event == "trade_resolved"]
        assert record.is_live is False
        assert record.won is False
    finally:
        _remove(handler)


@async_test
async def test_settle_session_no_session_resolved_event_when_untraded():
    handler = _capture_trade_records()
    try:
        session_state = SessionState(market_slug="btc-updown-test")  # never traded
        await _settle(session_state, resolved_outcome=None, live_loss_guard=None, is_live=True)
        assert [r for r in handler.records if r.event == "trade_resolved"] == []
    finally:
        _remove(handler)
