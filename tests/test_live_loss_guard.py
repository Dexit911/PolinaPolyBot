"""Tests for trading/funds::LiveLossGuard -- the process-wide breaker that
switches the shared executor from live to paper trading after too many
real-money losses in a row, fed both by record_session() (Gamma-
confirmed, authoritative) and record_fast_loss() (RTDS-derived early
signal, see bot/runner.py).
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

    for i in range(10):
        guard.record_session(f"s{i}", won=False)

    assert executor.is_live


def test_no_op_when_executor_is_none():
    guard = LiveLossGuard(executor=None, limit=1)

    guard.record_session("s1", won=False)  # must not raise


def test_ignores_sessions_with_no_resolved_result():
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=2)

    guard.record_session("s1", won=None)
    guard.record_session("s2", won=None)

    assert executor.is_live


def test_trips_after_reaching_the_consecutive_loss_limit():
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=3)

    guard.record_session("s1", won=False)
    guard.record_session("s2", won=False)
    assert executor.is_live  # not yet -- only 2 of 3

    guard.record_session("s3", won=False)
    assert not executor.is_live


def test_a_win_resets_the_streak():
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=2)

    guard.record_session("s1", won=False)
    guard.record_session("s2", won=True)
    guard.record_session("s3", won=False)

    assert executor.is_live  # streak reset by the win, only 1 loss since


def test_stays_tripped_once_switched_even_if_paper_trades_then_lose():
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=1)

    guard.record_session("s1", won=False)
    assert not executor.is_live

    # Further losses (now happening on paper) must not be recounted or
    # otherwise affect an already-tripped guard.
    guard.record_session("s2", won=False)
    guard.record_session("s3", won=False)
    assert not executor.is_live


def test_same_session_id_only_counted_once_via_record_session():
    """A pending session resolved twice (e.g. a retry re-processing it)
    must not double-count -- same session_id, second call is a no-op.
    """
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=2)

    guard.record_session("s1", won=False)
    guard.record_session("s1", won=False)  # same id again -- ignored
    assert executor.is_live  # would have tripped if double-counted


# ------------------------------------------------------------- record_fast_loss


def test_record_fast_loss_counts_toward_the_limit():
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=2)

    guard.record_fast_loss("s1")
    assert executor.is_live  # 1 of 2

    guard.record_fast_loss("s2")
    assert not executor.is_live


def test_record_fast_loss_no_op_when_limit_is_none():
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=None)

    guard.record_fast_loss("s1")

    assert executor.is_live


def test_record_fast_loss_no_op_when_executor_is_none():
    guard = LiveLossGuard(executor=None, limit=1)

    guard.record_fast_loss("s1")  # must not raise


def test_record_fast_loss_then_record_session_same_id_does_not_double_count():
    """The common case: RTDS flags a loss first, Gamma agrees moments
    later -- Gamma's confirmation for the same session_id must be a
    no-op, not a second loss.
    """
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=2)

    guard.record_fast_loss("s1")
    guard.record_session("s1", won=False)  # same session, Gamma agrees
    assert executor.is_live  # still only 1 of 2, not 2

    guard.record_fast_loss("s2")
    assert not executor.is_live


def test_record_session_then_record_fast_loss_same_id_does_not_double_count():
    """The reverse ordering (Gamma resolved before the RTDS check even
    ran) must be equally safe -- whichever claims session_id first wins.
    """
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=2)

    guard.record_session("s1", won=False)
    guard.record_fast_loss("s1")  # same session -- already claimed
    assert executor.is_live  # still only 1 of 2, not 2


def test_record_fast_loss_never_resets_the_streak():
    """Asymmetric by design: record_fast_loss() only ever knows about a
    loss, never a win -- it has no way to reset the streak, unlike
    record_session(won=True).
    """
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=2)

    guard.record_session("s1", won=False)
    guard.record_fast_loss("s2")
    assert not executor.is_live  # 2 of 2 -- tripped


def test_gamma_disagreement_after_fast_loss_leaves_streak_elevated():
    """If RTDS wrongly flagged a loss and Gamma later says it was
    actually a win, record_session() finds the id already claimed by
    record_fast_loss() and does not reset the streak on it -- a
    deliberate trade-off (see LiveLossGuard's own module docstring): an
    occasional early/over-cautious trip is fine, silently erasing a real
    RTDS-flagged loss because Gamma later disagreed is not.
    """
    executor = _switchable()
    guard = LiveLossGuard(executor=executor, limit=2)

    guard.record_fast_loss("s1")  # RTDS: loss
    guard.record_session("s1", won=True)  # Gamma (later): actually a win
    assert executor.is_live  # not tripped yet -- s1 counted once, as a loss

    guard.record_fast_loss("s2")
    assert not executor.is_live  # streak still shows 2 losses, trips here
