"""Tests for trading/funds.py: TradingSlotArbiter and BalanceService.

Same async_test-over-asyncio.run pattern as tests/test_outcome_backfill.py
-- no network, no real waiting; arbitration_seconds is set tiny so tests
run fast without needing to fake the clock for the arbiter itself.
"""

from __future__ import annotations

import asyncio
import functools
from decimal import Decimal

from trading.funds import BalanceService, PortfolioBank, TradingSlotArbiter
from trading.risk_rules import RiskSettings


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class _FakeExecutor:
    """get_balance_usd() returns whatever `balances` yields next, call by
    call, and counts how many times it was actually invoked -- so tests
    can assert the TTL cache is doing its job.
    """

    def __init__(self, balances):
        self._balances = iter(balances)
        self.call_count = 0

    async def get_balance_usd(self):
        self.call_count += 1
        return next(self._balances)

    async def execute(self, order):  # pragma: no cover - unused here
        raise NotImplementedError


def _clock(start: float = 0.0):
    state = {"now": start}

    def tick(seconds: float) -> None:
        state["now"] += seconds

    def now() -> float:
        return state["now"]

    return now, tick


# ---------------------------------------------------------------- Arbiter


@async_test
async def test_single_claimant_on_free_slot_is_granted():
    arbiter = TradingSlotArbiter(["a", "b"], arbitration_seconds=0.01)
    result = await arbiter.try_claim("a")
    assert result.granted
    assert arbiter.holder_id() == "a"


@async_test
async def test_two_simultaneous_claims_the_higher_priority_wins():
    arbiter = TradingSlotArbiter(["a", "b", "c"], arbitration_seconds=0.05)

    results = await asyncio.gather(
        arbiter.try_claim("c"),
        arbiter.try_claim("a"),
        arbiter.try_claim("b"),
    )
    by_bot = dict(zip(["c", "a", "b"], results))

    assert by_bot["a"].granted
    assert not by_bot["b"].granted
    assert not by_bot["c"].granted
    assert arbiter.holder_id() == "a"
    assert by_bot["b"].reason == "slot_held_by:a"
    assert by_bot["c"].reason == "slot_held_by:a"


@async_test
async def test_claim_while_held_is_denied_with_holder_id():
    arbiter = TradingSlotArbiter(["a", "b"], arbitration_seconds=0.01)
    await arbiter.try_claim("a")

    result = await arbiter.try_claim("b")

    assert not result.granted
    assert result.reason == "slot_held_by:a"


@async_test
async def test_release_frees_the_slot_for_the_next_claimant():
    arbiter = TradingSlotArbiter(["a", "b"], arbitration_seconds=0.01)
    await arbiter.try_claim("a")

    await arbiter.release("a")
    assert arbiter.holder_id() is None

    result = await arbiter.try_claim("b")
    assert result.granted
    assert arbiter.holder_id() == "b"


@async_test
async def test_holder_reclaiming_is_an_immediate_no_op_grant():
    """A strategy mid-cycle (has_open_trade_cycle=True) re-claims across
    sessions -- it already holds the slot, so this must return via the
    early-return branch rather than entering arbitration again.
    reason == "already holding" only comes from that branch (the
    arbitration-decided outcomes are always "granted" or
    "slot_held_by:..."), so this is a precise check on which code path
    ran, not a timing guess.
    """
    arbiter = TradingSlotArbiter(["a", "b"], arbitration_seconds=0.01)
    await arbiter.try_claim("a")

    result = await arbiter.try_claim("a")

    assert result.granted
    assert result.reason == "already holding"


@async_test
async def test_release_by_non_holder_is_a_no_op():
    arbiter = TradingSlotArbiter(["a", "b"], arbitration_seconds=0.01)
    await arbiter.try_claim("a")

    await arbiter.release("b")

    assert arbiter.holder_id() == "a"


@async_test
async def test_unregistered_bot_id_loses_to_any_registered_priority():
    arbiter = TradingSlotArbiter(["a"], arbitration_seconds=0.05)

    results = await asyncio.gather(
        arbiter.try_claim("unregistered"),
        arbiter.try_claim("a"),
    )
    by_bot = dict(zip(["unregistered", "a"], results))

    assert by_bot["a"].granted
    assert not by_bot["unregistered"].granted


# ------------------------------------------------------- has_open_trade_cycle


def test_base_strategy_default_has_open_trade_cycle_is_false():
    from strategies.polina import PolinaStrategy
    from configs.polina_config import DEFAULT_POLINA_SETTINGS

    strategy = PolinaStrategy(settings=DEFAULT_POLINA_SETTINGS)
    assert strategy.has_open_trade_cycle is False


def test_candle_streak_has_open_trade_cycle_tracks_pending_state(tmp_path):
    from strategies.candle_streak import CandleStreakSettings, CandleStreakStrategy

    settings = CandleStreakSettings(
        streak_length=3,
        bet_percent=Decimal("0.1"),
        max_doublings=2,
        buy_slippage=Decimal("0.02"),
    )
    strategy = CandleStreakStrategy(
        settings=settings,
        bank=PortfolioBank(Decimal("10")),
        state_path=tmp_path / "state.json",
    )
    assert strategy.has_open_trade_cycle is False

    strategy._pending_direction = None
    from strategies.types import Outcome

    strategy._pending_direction = Outcome.UP
    assert strategy.has_open_trade_cycle is True

    strategy._reset_to_idle()
    assert strategy.has_open_trade_cycle is False


# ------------------------------------------------------------ BalanceService


@async_test
async def test_balance_cached_within_ttl_only_one_real_call():
    now, tick = _clock()
    executor = _FakeExecutor([Decimal("100"), Decimal("999")])
    service = BalanceService(
        executor, RiskSettings(enabled=True), ttl_seconds=5.0, clock=now
    )

    first = await service.current_balance()
    tick(1.0)
    second = await service.current_balance()

    assert first == Decimal("100")
    assert second == Decimal("100")
    assert executor.call_count == 1


@async_test
async def test_balance_refetched_once_ttl_expires():
    now, tick = _clock()
    executor = _FakeExecutor([Decimal("100"), Decimal("90")])
    service = BalanceService(
        executor, RiskSettings(enabled=True), ttl_seconds=5.0, clock=now
    )

    await service.current_balance()
    tick(5.0)
    second = await service.current_balance()

    assert second == Decimal("90")
    assert executor.call_count == 2


@async_test
async def test_force_refresh_bypasses_ttl_immediately():
    now, _tick = _clock()
    executor = _FakeExecutor([Decimal("100"), Decimal("50")])
    service = BalanceService(
        executor, RiskSettings(enabled=True), ttl_seconds=999.0, clock=now
    )

    await service.current_balance()
    refreshed = await service.force_refresh()

    assert refreshed == Decimal("50")
    assert executor.call_count == 2


@async_test
async def test_check_global_risk_reports_wallet_floor_breach():
    now, _tick = _clock()
    executor = _FakeExecutor([Decimal("5")])
    settings = RiskSettings(enabled=True, min_wallet_balance_usd=Decimal("10"))
    service = BalanceService(executor, settings, ttl_seconds=5.0, clock=now)

    result = await service.check_global_risk()

    assert not result.allowed
    assert "stop floor" in result.reason


@async_test
async def test_check_global_risk_skips_wallet_rules_in_paper_mode():
    """PaperExecutor.get_balance_usd() returns None -- wallet rules must
    not block trading just because there's no real balance to check.
    """
    now, _tick = _clock()

    class _PaperLikeExecutor:
        async def get_balance_usd(self):
            return None

    settings = RiskSettings(enabled=True, min_wallet_balance_usd=Decimal("10"))
    service = BalanceService(_PaperLikeExecutor(), settings, ttl_seconds=5.0, clock=now)

    result = await service.check_global_risk()

    assert result.allowed
