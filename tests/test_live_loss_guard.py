"""Tests for trading/funds::LiveLossGuard -- the process-wide breaker that
switches the shared executor from live to paper trading after too many
real-money losses in a row.
"""

from __future__ import annotations

from trading.execution import PaperExecutor, SwitchableExecutor
from trading.funds import LiveLossGuard


class _StubLiveExecutor:
    async def execute(self, order):  # pragma: no cover - unused here
        raise NotImplementedError

    async def get_balance_usd(self):  # pragma: no cover - unused here
        return None


def _switchable() -> SwitchableExecutor:
    return SwitchableExecutor(_StubLiveExecutor(), PaperExecutor())


def test_no_op_when_limit_is_none():
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=None)

    for _ in range(10):
        guard.record_session(won=False)

    assert executor.is_live


def test_no_op_when_executor_is_none():
    guard = LiveLossGuard(executor=None, limit=1)

    guard.record_session(won=False)  # must not raise


def test_ignores_sessions_with_no_resolved_result():
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=2)

    guard.record_session(won=None)
    guard.record_session(won=None)

    assert executor.is_live


def test_trips_after_reaching_the_consecutive_loss_limit():
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=3)

    guard.record_session(won=False)
    guard.record_session(won=False)
    assert executor.is_live  # not yet -- only 2 of 3

    guard.record_session(won=False)
    assert not executor.is_live


def test_a_win_resets_the_streak():
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=2)

    guard.record_session(won=False)
    guard.record_session(won=True)
    guard.record_session(won=False)

    assert executor.is_live  # streak reset by the win, only 1 loss since


def test_stays_tripped_once_switched_even_if_paper_trades_then_lose():
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=1)

    guard.record_session(won=False)
    assert not executor.is_live

    # Further losses (now happening on paper) must not be recounted or
    # otherwise affect an already-tripped guard.
    guard.record_session(won=False)
    guard.record_session(won=False)
    assert not executor.is_live
