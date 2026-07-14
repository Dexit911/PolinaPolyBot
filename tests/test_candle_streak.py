"""Tests for strategies/candle_streak.py::CandleStreakStrategy.

No network, no real waiting -- synthetic MarketSnapshots drive every
test, and the persisted state file is always pointed at pytest's own
tmp_path fixture so tests never touch (or depend on) the real
logs/candle_streak_state.json.

Covers the actual rules this strategy is built to (each confirmed with
the user during design, several already exercised interactively before
being turned into permanent tests here): streak detection including a
NONE breaking a streak, fresh-bet sizing off the shared PortfolioBank's
current balance, win banking profit and going idle, loss doubling the
exact dollar amount, the max_doublings give-up cap, immediate
re-eligibility after giving up (no cooldown), the same-session
re-evaluation guard, and state always resetting fresh on every restart
(explicit user choice: even a mid-recovery-cycle pending bet is dropped,
never resumed from disk).

CandleStreakStrategy itself never writes to the bank (see trading/
funds.py::PortfolioBank's docstring on why -- only bot/loop.py's
Gamma-confirmed settlement path may, to avoid double-counting a trade's
P&L). Tests that need the bank to reflect an earlier win/loss call
bank.record_realized_pnl(...) directly, standing in for what that
orchestration layer would have done.
"""

from decimal import Decimal

import pytest

from market.state import MarketSnapshot
from strategies.candle_streak import CandleStreakSettings, CandleStreakStrategy
from strategies.types import Outcome
from trading.funds import PortfolioBank

DEFAULT_ASK = Decimal("0.5")


def make_settings(**overrides) -> CandleStreakSettings:
    defaults = dict(
        streak_length=3,
        bet_percent=Decimal("0.05"),
        max_doublings=3,
        buy_slippage=Decimal("0.05"),
    )
    defaults.update(overrides)
    return CandleStreakSettings(**defaults)


def make_strategy(tmp_path, *, bank: PortfolioBank | None = None, **setting_overrides) -> CandleStreakStrategy:
    return CandleStreakStrategy(
        settings=make_settings(**setting_overrides),
        bank=bank if bank is not None else PortfolioBank(Decimal("100")),
        state_path=tmp_path / "candle_streak_state.json",
    )


def snapshot(
    slug: str,
    history: tuple[Outcome, ...],
    *,
    up_ask: Decimal | None = DEFAULT_ASK,
    down_ask: Decimal | None = DEFAULT_ASK,
    window_start: int = 0,
    window_seconds: int = 300,
) -> MarketSnapshot:
    return MarketSnapshot(
        market_slug=slug,
        market_window_start=window_start,
        market_window_end=window_start + window_seconds,
        price_to_beat=Decimal("100"),
        current_price=None,
        up_best_ask=up_ask,
        down_best_ask=down_ask,
        up_token_id="UP_TOKEN",
        down_token_id="DOWN_TOKEN",
        current_price_timestamp_ms=None,
        up_price_timestamp_ms=1,
        down_price_timestamp_ms=1,
        captured_at_ms=1,
        market_history=history,
    )


def test_no_streak_when_history_too_short(tmp_path):
    strategy = make_strategy(tmp_path)
    result = strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP)))
    assert result.order is None


def test_no_streak_when_directions_mixed(tmp_path):
    strategy = make_strategy(tmp_path)
    result = strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.DOWN, Outcome.UP)))
    assert result.order is None


def test_none_in_the_window_breaks_the_streak(tmp_path):
    strategy = make_strategy(tmp_path)
    result = strategy.evaluate(snapshot("s1", (Outcome.NONE, Outcome.UP, Outcome.UP)))
    assert result.order is None


def test_streak_triggers_a_contrarian_bet_sized_off_bank_balance(tmp_path):
    bank = PortfolioBank(Decimal("100"))
    strategy = make_strategy(tmp_path, bank=bank, bet_percent=Decimal("0.05"))
    result = strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP, Outcome.UP)))

    assert result.order is not None
    assert result.order.outcome == Outcome.DOWN
    assert result.order.token_id == "DOWN_TOKEN"
    assert result.order.amount_usd == Decimal("5.00")


def test_down_streak_triggers_an_up_bet(tmp_path):
    strategy = make_strategy(tmp_path)
    result = strategy.evaluate(snapshot("s1", (Outcome.DOWN, Outcome.DOWN, Outcome.DOWN)))

    assert result.order is not None
    assert result.order.outcome == Outcome.UP
    assert result.order.token_id == "UP_TOKEN"


def test_same_session_reevaluation_does_not_place_a_second_bet(tmp_path):
    strategy = make_strategy(tmp_path)
    history = (Outcome.UP, Outcome.UP, Outcome.UP)

    first = strategy.evaluate(snapshot("s1", history))
    second = strategy.evaluate(snapshot("s1", history))

    assert first.order is not None
    assert second.order is None
    assert second.reason == "Already acted this session"


def test_loss_doubles_the_exact_dollar_amount(tmp_path):
    strategy = make_strategy(tmp_path, bet_percent=Decimal("0.05"))
    # Trigger: 3 UP -> bet DOWN $5 (5% of the $100 bank).
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP, Outcome.UP)))

    # Next session: history still ends in UP -> our DOWN bet lost.
    result = strategy.evaluate(snapshot("s2", (Outcome.UP, Outcome.UP, Outcome.UP)))

    assert result.order is not None
    assert result.order.outcome == Outcome.DOWN
    assert result.order.amount_usd == Decimal("10.00")


def test_win_returns_to_idle(tmp_path):
    strategy = make_strategy(tmp_path, bet_percent=Decimal("0.05"))
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP, Outcome.UP)))  # bet DOWN $5

    # Next session: history ends in DOWN -> our DOWN bet won.
    result = strategy.evaluate(snapshot("s2", (Outcome.UP, Outcome.UP, Outcome.DOWN)))

    assert result.order is None
    assert strategy._pending_direction is None
    assert "won" in result.reason.lower()


def test_max_doublings_gives_up_and_returns_to_idle(tmp_path):
    strategy = make_strategy(tmp_path, streak_length=2, max_doublings=1)
    losing_history = (Outcome.UP, Outcome.UP)

    strategy.evaluate(snapshot("s1", losing_history))  # trigger, bet DOWN
    strategy.evaluate(snapshot("s2", losing_history))  # loss #1 -> double (allowed, max=1)
    result = strategy.evaluate(snapshot("s3", losing_history))  # loss #2 -> exceeds cap

    assert result.order is None
    assert "giving up" in result.reason.lower()
    assert strategy._pending_direction is None
    assert strategy._doublings_so_far == 0


def test_giving_up_allows_immediate_fresh_cycle_against_same_streak(tmp_path):
    """Confirmed design choice: no cooldown after giving up -- if the
    market's real streak is still extended (why we kept losing), the
    very next session can start a brand new, non-doubled cycle against
    it right away, freshly sized off the shared bank's current balance --
    not a further-doubled continuation of the cycle we just gave up on.
    """
    bank = PortfolioBank(Decimal("100"))
    strategy = make_strategy(
        tmp_path, bank=bank, streak_length=2, max_doublings=1, bet_percent=Decimal("0.05"),
    )
    losing_history = (Outcome.UP, Outcome.UP)

    strategy.evaluate(snapshot("s1", losing_history))  # trigger: bet DOWN $5, lost
    # Stand in for bot/loop.py's Gamma-confirmed settlement path, the only
    # thing that ever updates the shared bank (see module docstring).
    bank.record_realized_pnl(Decimal("-5"))
    strategy.evaluate(snapshot("s2", losing_history))  # loss -> double to $10, lost
    bank.record_realized_pnl(Decimal("-10"))
    give_up = strategy.evaluate(snapshot("s3", losing_history))  # loss -> exceeds cap, give up

    assert give_up.order is None
    assert bank.current_balance() == Decimal("85")

    result = strategy.evaluate(snapshot("s4", losing_history))  # still extended -> fresh bet

    assert result.order is not None
    # Fresh sizing: 5% of the bank's current balance = 5% of 85 = 4.25,
    # not a doubled continuation (which would be $20).
    assert result.order.amount_usd == Decimal("4.25")


def test_none_result_while_pending_gives_up_like_the_cap(tmp_path):
    strategy = make_strategy(tmp_path, streak_length=2)
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP)))  # trigger, bet DOWN

    result = strategy.evaluate(snapshot("s2", (Outcome.UP, Outcome.NONE)))

    assert result.order is None
    assert strategy._pending_direction is None


def test_stale_history_while_pending_does_not_advance_or_lose_state(tmp_path):
    strategy = make_strategy(tmp_path, streak_length=2)
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP)))  # trigger, bet DOWN
    pending_before = (strategy._pending_direction, strategy._pending_bet_amount)

    result = strategy.evaluate(snapshot("s2", ()))  # catalog stale this session

    assert result.order is None
    assert (strategy._pending_direction, strategy._pending_bet_amount) == pending_before


def test_no_liquidity_skips_without_losing_state(tmp_path):
    strategy = make_strategy(tmp_path)
    result = strategy.evaluate(
        snapshot("s1", (Outcome.UP, Outcome.UP, Outcome.UP), down_ask=None)
    )

    assert result.order is None
    assert strategy._pending_direction is None


def test_state_always_resets_on_restart(tmp_path):
    """Explicit user choice: a restart always starts CandleStreak fresh,
    even mid-recovery-cycle -- the persisted file is written (in case it's
    useful to inspect) but deliberately never read back.
    """
    state_path = tmp_path / "candle_streak_state.json"
    settings = make_settings(streak_length=2)
    bank = PortfolioBank(Decimal("100"))

    strategy = CandleStreakStrategy(settings=settings, bank=bank, state_path=state_path)
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP)))  # places a bet, persists state

    assert strategy._pending_direction is not None

    # Simulate a restart: brand new instance, same settings, same file.
    resumed = CandleStreakStrategy(settings=settings, bank=bank, state_path=state_path)

    assert resumed._pending_direction is None
    assert resumed._pending_bet_amount is None
    assert resumed._doublings_so_far == 0


def test_missing_state_file_starts_fresh_and_idle(tmp_path):
    strategy = CandleStreakStrategy(
        settings=make_settings(),
        bank=PortfolioBank(Decimal("100")),
        state_path=tmp_path / "does_not_exist.json",
    )
    assert strategy._pending_direction is None


def test_no_warning_when_pending_bet_confirmed_on_schedule(tmp_path):
    """Normal case: checked exactly one window later -- no warning."""
    strategy = make_strategy(tmp_path, streak_length=2)
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP), window_start=0))

    result = strategy.evaluate(snapshot("s2", (Outcome.UP, Outcome.DOWN), window_start=300))

    assert "WARNING" not in result.reason


def test_warning_when_pending_bet_confirmed_much_later_than_scheduled(tmp_path):
    """Real scenario this was built for: several windows got skipped in a
    row (e.g. Polymarket's own market for one of them stuck open=True/
    active=False), so the bet placed at window_start=0 isn't checked
    until window_start=1500 -- 5 windows late, past the 4-window
    threshold. Purely observational: the win/loss decision itself is
    unaffected, only the log message gains a warning prefix.
    """
    strategy = make_strategy(tmp_path, streak_length=2)
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP), window_start=0))

    result = strategy.evaluate(
        snapshot("s2", (Outcome.UP, Outcome.DOWN), window_start=1500)
    )

    assert "WARNING" in result.reason
    # The actual decision (this was a win: bet UP, outcome UP) is untouched.
    assert result.order is None
    assert strategy._pending_direction is None


def test_pending_placed_at_start_does_not_survive_a_restart(tmp_path):
    state_path = tmp_path / "candle_streak_state.json"
    settings = make_settings(streak_length=2)
    bank = PortfolioBank(Decimal("100"))

    strategy = CandleStreakStrategy(settings=settings, bank=bank, state_path=state_path)
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP), window_start=0))
    assert strategy._pending_placed_at_start == 0

    resumed = CandleStreakStrategy(settings=settings, bank=bank, state_path=state_path)
    assert resumed._pending_placed_at_start is None

    # Resumed instance is idle, so this starts a brand new streak check,
    # not a confirmation of the dropped pending bet -- no warning possible.
    result = resumed.evaluate(snapshot("s2", (Outcome.UP, Outcome.DOWN), window_start=1500))
    assert "WARNING" not in result.reason
