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
re-evaluation guard, an unconfirmed order retrying (not being
misread as a real result) until execute_signal.py confirms it went
through, and state always resetting fresh on every restart (explicit
user choice: even a mid-recovery-cycle pending bet is dropped, never
resumed from disk).

confirm(strategy) stands in for what bot/session/execute_signal.py does
in the real flow once the executor reports a fill -- every test below
that wants evaluate() to treat a decision as a real, resolvable bet
must call it, the same way a paper (always-succeeds) or live executor
would trigger CandleStreakStrategy.on_order_result(submitted=True).

CandleStreakStrategy itself never writes to the bank (see trading/
funds::PortfolioBank's docstring on why -- only bot/settlement.py's
Gamma-confirmed settlement path may, to avoid double-counting a trade's
P&L). Tests that need the bank to reflect an earlier win/loss call
bank.record_realized_pnl(...) directly, standing in for what that
orchestration layer would have done.
"""

from decimal import Decimal

import pytest

from market.state import MarketSnapshot
from strategies.candle_streak import CandleStreakSettings, CandleStreakStrategy
from strategies.types import BetSizingMode, Outcome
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


def confirm(strategy: CandleStreakStrategy) -> None:
    """Stand-in for execute_signal.py reporting a real fill -- see the
    module docstring above."""
    strategy.on_order_result(submitted=True)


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


def test_fixed_bet_sizing_mode_ignores_bank_balance(tmp_path):
    bank = PortfolioBank(Decimal("100"))
    strategy = make_strategy(
        tmp_path,
        bank=bank,
        bet_sizing_mode=BetSizingMode.FIXED,
        fixed_bet_amount=Decimal("7.50"),
    )
    result = strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP, Outcome.UP)))

    assert result.order is not None
    assert result.order.amount_usd == Decimal("7.50")


def test_fixed_bet_sizing_mode_still_doubles_on_loss(tmp_path):
    bank = PortfolioBank(Decimal("100"))
    strategy = make_strategy(
        tmp_path,
        bank=bank,
        bet_sizing_mode=BetSizingMode.FIXED,
        fixed_bet_amount=Decimal("7.50"),
        doubling_multiplier=Decimal("2"),
    )
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP, Outcome.UP)))
    confirm(strategy)

    result = strategy.evaluate(snapshot("s2", (Outcome.UP,), window_start=300))

    assert result.order is not None
    assert result.order.amount_usd == Decimal("15.00")


def test_fixed_bet_sizing_mode_requires_fixed_bet_amount():
    with pytest.raises(ValueError, match="fixed_bet_amount is required"):
        make_settings(bet_sizing_mode=BetSizingMode.FIXED)


def test_fixed_bet_amount_must_be_positive():
    with pytest.raises(ValueError, match="positive"):
        make_settings(bet_sizing_mode=BetSizingMode.FIXED, fixed_bet_amount=Decimal("0"))


def test_bet_sizing_mode_must_be_a_bet_sizing_mode():
    with pytest.raises(TypeError, match="bet_sizing_mode"):
        make_settings(bet_sizing_mode="fixed")


def test_down_streak_triggers_an_up_bet(tmp_path):
    strategy = make_strategy(tmp_path)
    result = strategy.evaluate(snapshot("s1", (Outcome.DOWN, Outcome.DOWN, Outcome.DOWN)))

    assert result.order is not None
    assert result.order.outcome == Outcome.UP
    assert result.order.token_id == "UP_TOKEN"


def test_deciding_to_bet_immediately_opens_the_trade_cycle(tmp_path):
    """has_open_trade_cycle (and so the shared trading slot, see
    trading/funds::TradingSlotArbiter) must go True the instant a bet
    is decided, not once it's confirmed -- otherwise a retry could lose
    the slot to another bot and never get through at all."""
    strategy = make_strategy(tmp_path)
    assert not strategy.has_open_trade_cycle

    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP, Outcome.UP)))

    assert strategy.has_open_trade_cycle


def test_same_session_reevaluation_does_not_place_a_second_bet(tmp_path):
    strategy = make_strategy(tmp_path)
    history = (Outcome.UP, Outcome.UP, Outcome.UP)

    first = strategy.evaluate(snapshot("s1", history))
    confirm(strategy)
    second = strategy.evaluate(snapshot("s1", history))

    assert first.order is not None
    assert second.order is None
    assert second.reason == "Already acted this session"


def test_unconfirmed_bet_retries_within_the_same_session(tmp_path):
    """Without confirmation, the same-session dedup does not apply -- an
    order that never got submitted must not be silently forgotten."""
    strategy = make_strategy(tmp_path)
    history = (Outcome.UP, Outcome.UP, Outcome.UP)

    first = strategy.evaluate(snapshot("s1", history))
    second = strategy.evaluate(snapshot("s1", history))  # never confirmed

    assert first.order is not None
    assert second.order is not None
    assert second.order.outcome == first.order.outcome
    assert second.order.amount_usd == first.order.amount_usd


def test_unconfirmed_bet_keeps_retrying_into_a_new_session(tmp_path):
    """Real-money entries can't be silently dropped -- a submission that
    never confirms keeps retrying the exact same decision even across a
    window boundary, until it actually goes through."""
    strategy = make_strategy(tmp_path)
    history = (Outcome.UP, Outcome.UP, Outcome.UP)

    strategy.evaluate(snapshot("s1", history, window_start=0))
    retry = strategy.evaluate(snapshot("s2", history, window_start=300))

    assert retry.order is not None
    assert retry.order.outcome == Outcome.DOWN
    assert retry.order.amount_usd == Decimal("5.00")  # not doubled -- still the same decision


def test_slot_denial_abandons_the_decision_instead_of_retrying(tmp_path):
    """A bet denied the shared trading slot (lost priority arbitration to
    another bot) never held it in the first place -- unlike a genuine
    order-submission failure, this must not be retried into a future
    session against a streak that's no longer there. See bot/session/
    execute_signal.py's slot_denied=True call and CandleStreakStrategy.
    on_order_result's docstring."""
    strategy = make_strategy(tmp_path)
    history = (Outcome.UP, Outcome.UP, Outcome.UP)

    first = strategy.evaluate(snapshot("s1", history))
    assert first.order is not None
    assert strategy.has_open_trade_cycle

    strategy.on_order_result(submitted=False, slot_denied=True)

    assert strategy._pending_direction is None
    assert not strategy.has_open_trade_cycle

    # No streak in s2 -- must not replay the abandoned UP decision.
    result = strategy.evaluate(snapshot("s2", (Outcome.UP, Outcome.DOWN, Outcome.UP)))
    assert result.order is None
    assert result.reason == "No streak detected"


def test_slot_denial_retries_within_the_same_session_once_freed(tmp_path):
    """A denial doesn't just clear pending_direction -- it must also clear
    _last_evaluated_slug, or the same-session dedup (see
    test_same_session_reevaluation_does_not_place_a_second_bet) wrongly
    swallows every retry for the rest of this window. The other bot
    holding the slot can release it seconds later, still inside this same
    session -- see trading/funds::TradingSlotArbiter's no-preemption
    rule and bot/runner.py's release-on-cycle-end."""
    strategy = make_strategy(tmp_path)
    history = (Outcome.UP, Outcome.UP, Outcome.UP)

    first = strategy.evaluate(snapshot("s1", history))
    assert first.order is not None

    strategy.on_order_result(submitted=False, slot_denied=True)

    # Same market_slug, same streak -- must re-detect it and try again,
    # not report "Already acted this session".
    retry = strategy.evaluate(snapshot("s1", history))
    assert retry.order is not None
    assert retry.order.outcome == first.order.outcome
    assert retry.order.amount_usd == first.order.amount_usd


def test_confirmation_anchors_result_check_to_the_session_it_actually_landed_in(tmp_path):
    """A bet decided in s1 but only confirmed once retried in s2 must have
    its result checked against s2's own outcome (the window it actually
    landed on), not s1's."""
    strategy = make_strategy(tmp_path, streak_length=2)

    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP), window_start=0))
    # Never confirmed in s1 -- retried, and only actually goes through in s2.
    strategy.evaluate(snapshot("s2", (Outcome.UP, Outcome.UP), window_start=300))
    confirm(strategy)

    # s2's own history can't confirm/deny it yet -- that window is still open.
    still_pending = strategy.evaluate(snapshot("s2", (Outcome.UP, Outcome.UP), window_start=300))
    assert still_pending.reason == "Already acted this session"

    # s3: history[-1] is s2's outcome (DOWN) -- our DOWN bet won.
    result = strategy.evaluate(snapshot("s3", (Outcome.UP, Outcome.DOWN), window_start=600))
    assert result.order is None
    assert strategy._pending_direction is None
    assert "won" in result.reason.lower()


def test_loss_doubles_the_exact_dollar_amount(tmp_path):
    strategy = make_strategy(tmp_path, bet_percent=Decimal("0.05"))
    # Trigger: 3 UP -> bet DOWN $5 (5% of the $100 bank).
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP, Outcome.UP)))
    confirm(strategy)

    # Next session: history still ends in UP -> our DOWN bet lost.
    result = strategy.evaluate(snapshot("s2", (Outcome.UP, Outcome.UP, Outcome.UP)))

    assert result.order is not None
    assert result.order.outcome == Outcome.DOWN
    assert result.order.amount_usd == Decimal("10.00")


def test_doubling_multiplier_is_configurable(tmp_path):
    strategy = make_strategy(
        tmp_path, bet_percent=Decimal("0.05"), doubling_multiplier=Decimal("1.5")
    )
    # Trigger: 3 UP -> bet DOWN $5 (5% of the $100 bank).
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP, Outcome.UP)))
    confirm(strategy)

    # Next session: history still ends in UP -> our DOWN bet lost.
    result = strategy.evaluate(snapshot("s2", (Outcome.UP, Outcome.UP, Outcome.UP)))

    assert result.order is not None
    assert result.order.amount_usd == Decimal("7.50")


def test_doubling_multiplier_must_be_greater_than_one(tmp_path):
    with pytest.raises(ValueError):
        make_settings(doubling_multiplier=Decimal("1"))


def test_failed_doubling_submission_retries_without_doubling_again(tmp_path):
    """A doubled recovery bet that fails to submit must not be doubled a
    second time by the retry itself -- doublings_so_far only advances on
    a confirmed loss, never on a failed attempt."""
    strategy = make_strategy(tmp_path, streak_length=2, bet_percent=Decimal("0.05"))
    losing_history = (Outcome.UP, Outcome.UP)

    strategy.evaluate(snapshot("s1", losing_history))  # bet DOWN $5
    confirm(strategy)

    result = strategy.evaluate(snapshot("s2", losing_history))  # confirmed loss -> double to $10
    assert result.order.amount_usd == Decimal("10.00")
    assert strategy._doublings_so_far == 1
    # This doubled attempt is never confirmed (e.g. rejected by the exchange).

    retry = strategy.evaluate(snapshot("s2", losing_history))  # unconfirmed -> retry, same session
    assert retry.order.amount_usd == Decimal("10.00")
    assert strategy._doublings_so_far == 1


def test_win_returns_to_idle(tmp_path):
    strategy = make_strategy(tmp_path, bet_percent=Decimal("0.05"))
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP, Outcome.UP)))  # bet DOWN $5
    confirm(strategy)

    # Next session: history ends in DOWN -> our DOWN bet won.
    result = strategy.evaluate(snapshot("s2", (Outcome.UP, Outcome.UP, Outcome.DOWN)))

    assert result.order is None
    assert strategy._pending_direction is None
    assert "won" in result.reason.lower()


def test_max_doublings_gives_up_and_returns_to_idle(tmp_path):
    strategy = make_strategy(tmp_path, streak_length=2, max_doublings=1)
    losing_history = (Outcome.UP, Outcome.UP)

    strategy.evaluate(snapshot("s1", losing_history))  # trigger, bet DOWN
    confirm(strategy)
    strategy.evaluate(snapshot("s2", losing_history))  # loss #1 -> double (allowed, max=1)
    confirm(strategy)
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
    confirm(strategy)
    # Stand in for bot/settlement.py's Gamma-confirmed settlement path, the
    # only thing that ever updates the shared bank (see module docstring).
    bank.record_realized_pnl(Decimal("-5"))
    strategy.evaluate(snapshot("s2", losing_history))  # loss -> double to $10, lost
    confirm(strategy)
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
    confirm(strategy)

    result = strategy.evaluate(snapshot("s2", (Outcome.UP, Outcome.NONE)))

    assert result.order is None
    assert strategy._pending_direction is None


def test_stale_history_while_pending_does_not_advance_or_lose_state(tmp_path):
    strategy = make_strategy(tmp_path, streak_length=2)
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP)))  # trigger, bet DOWN
    confirm(strategy)
    pending_before = (strategy._pending_direction, strategy._pending_bet_amount)

    result = strategy.evaluate(snapshot("s2", ()))  # catalog stale this session

    assert result.order is None
    assert (strategy._pending_direction, strategy._pending_bet_amount) == pending_before


def test_no_liquidity_commits_and_retries_until_liquidity_returns(tmp_path):
    """Ask unavailable at decision time no longer forgets the decision --
    it commits (holding the shared trading slot) and keeps retrying every
    heartbeat, same as any other failed submission, until liquidity is
    back."""
    strategy = make_strategy(tmp_path)
    history = (Outcome.UP, Outcome.UP, Outcome.UP)

    result = strategy.evaluate(snapshot("s1", history, down_ask=None))
    assert result.order is None
    assert strategy.has_open_trade_cycle

    retry = strategy.evaluate(snapshot("s1", history, down_ask=DEFAULT_ASK))
    assert retry.order is not None
    assert retry.order.outcome == Outcome.DOWN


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
    confirm(strategy)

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
    confirm(strategy)

    result = strategy.evaluate(
        snapshot("s2", (Outcome.UP, Outcome.DOWN), window_start=1500)
    )

    assert "WARNING" in result.reason
    # The actual decision (this was a win: bet UP, outcome UP) is untouched.
    assert result.order is None
    assert strategy._pending_direction is None


def test_pending_placed_at_start_set_on_confirmation_not_on_decision(tmp_path):
    """pending_placed_at_start anchors the age-warning to whichever
    window the bet actually landed on -- unset while merely decided but
    unconfirmed, since a retry can land on a later window than the one
    that first decided to bet (see the confirmation-anchoring test
    above)."""
    strategy = make_strategy(tmp_path, streak_length=2)
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP), window_start=0))
    assert strategy._pending_placed_at_start is None

    confirm(strategy)
    assert strategy._pending_placed_at_start == 0


def test_pending_placed_at_start_does_not_survive_a_restart(tmp_path):
    state_path = tmp_path / "candle_streak_state.json"
    settings = make_settings(streak_length=2)
    bank = PortfolioBank(Decimal("100"))

    strategy = CandleStreakStrategy(settings=settings, bank=bank, state_path=state_path)
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP), window_start=0))
    confirm(strategy)
    assert strategy._pending_placed_at_start == 0

    resumed = CandleStreakStrategy(settings=settings, bank=bank, state_path=state_path)
    assert resumed._pending_placed_at_start is None

    # Resumed instance is idle, so this starts a brand new streak check,
    # not a confirmation of the dropped pending bet -- no warning possible.
    result = resumed.evaluate(snapshot("s2", (Outcome.UP, Outcome.DOWN), window_start=1500))
    assert "WARNING" not in result.reason


# ------------------------------------------------ unconfirmed-retry give-up cap


def test_unconfirmed_retry_keeps_retrying_at_the_giveup_threshold(tmp_path):
    """8 window-lengths (window_seconds=300 here -> 2400s) is still within
    the cap -- must keep retrying the same decision, not give up."""
    strategy = make_strategy(tmp_path)
    history = (Outcome.UP, Outcome.UP, Outcome.UP)

    strategy.evaluate(snapshot("s1", history, window_start=0))  # never confirmed
    retry = strategy.evaluate(snapshot("s9", history, window_start=2400))

    assert retry.order is not None
    assert retry.order.outcome == Outcome.DOWN
    assert strategy.has_open_trade_cycle


def test_unconfirmed_retry_gives_up_past_the_giveup_threshold(tmp_path):
    """Past the cap, an unconfirmed bet is evidently never going to
    confirm -- give up outright and release the shared trading slot,
    rather than retrying forever and starving every other bot."""
    strategy = make_strategy(tmp_path)
    history = (Outcome.UP, Outcome.UP, Outcome.UP)

    strategy.evaluate(snapshot("s1", history, window_start=0))  # never confirmed
    result = strategy.evaluate(snapshot("s10", history, window_start=2700))

    assert result.order is None
    assert "giving up" in result.reason.lower()
    assert strategy._pending_direction is None
    assert not strategy.has_open_trade_cycle


def test_giveup_on_unconfirmed_retry_does_not_count_as_a_doubling(tmp_path):
    """An order that never confirmed never became a real position -- it
    must not advance the martingale doubling counter, unlike a confirmed
    loss (see _handle_loss)."""
    strategy = make_strategy(tmp_path)
    history = (Outcome.UP, Outcome.UP, Outcome.UP)

    strategy.evaluate(snapshot("s1", history, window_start=0))  # never confirmed
    strategy.evaluate(snapshot("s10", history, window_start=2700))  # gives up

    assert strategy._doublings_so_far == 0


def test_giveup_on_unconfirmed_retry_allows_a_fresh_cycle_right_away(tmp_path):
    """Same no-cooldown behavior as any other give-up path -- the very
    next evaluation can start a brand new cycle against a still-extended
    streak."""
    strategy = make_strategy(tmp_path)
    history = (Outcome.UP, Outcome.UP, Outcome.UP)

    strategy.evaluate(snapshot("s1", history, window_start=0))  # never confirmed
    strategy.evaluate(snapshot("s10", history, window_start=2700))  # gives up

    result = strategy.evaluate(snapshot("s11", history, window_start=3000))

    assert result.order is not None
    assert result.order.outcome == Outcome.DOWN
    assert result.order.amount_usd == Decimal("5.00")  # fresh sizing, not doubled


def test_confirmed_pending_bet_is_never_subject_to_the_giveup_cap(tmp_path):
    """Once confirmed, evaluate() no longer takes the unconfirmed-retry
    branch at all -- an old pending_first_attempted_at_start must never
    cause a *confirmed* bet awaiting its result to be given up on, however
    much time has passed (that's what _pending_age_warning is for, and it
    only warns, never gives up -- see the WARNING tests above)."""
    strategy = make_strategy(tmp_path, streak_length=2)
    strategy.evaluate(snapshot("s1", (Outcome.UP, Outcome.UP), window_start=0))
    confirm(strategy)

    result = strategy.evaluate(
        snapshot("s2", (Outcome.UP, Outcome.DOWN), window_start=3000)
    )

    assert result.order is None
    assert "won" in result.reason.lower()