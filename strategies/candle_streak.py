"""CandleStreak: a martingale contrarian strategy.

Easy idea:
    After a streak of N consecutive same-direction outcomes, bet the
    *opposite* direction, as early as possible in the new session (odds
    are closest to 50/50 right at session start, before price drifts
    away from price_to_beat). If that bet loses, double it next session,
    same direction, no need for a fresh streak -- if it wins, bank the
    profit and go back to watching for the next streak.

Why this needs trading/outcome_catalog/ (LiveFeed.MARKET_HISTORY):
    The whole strategy depends on knowing "did the last bet win or
    lose" essentially instantly, so the next bet can go out right at
    the start of the very next session -- exactly what the self-computed
    RTDS-paired catalog gives us, without waiting on Gamma's slow,
    variable settlement. See required_history_depth below and
    market/live_feeds.py::FEEDS_REQUIRING_BOUNDARY_PREP.

Why on_session_resolved() is not overridden:
    That hook only ever receives the slow, Gamma-confirmed result (see
    strategies/base.py's docstring) and has no access to market_history
    at all -- there's nothing this strategy could safely do there
    without duplicating or conflicting with the decisions evaluate()
    already made from the fast catalog. All cross-session state
    transitions happen inside evaluate() instead.

Two ways to size a fresh cycle's first bet (CandleStreakSettings.
bet_sizing_mode, see _base_bet_amount() below):
    - PERCENT_OF_BANK (default): bet_percent of the shared PortfolioBank's
      current balance -- several bots then all draw from, and grow/shrink
      their stake with, the same shared bankroll.
    - FIXED: always fixed_bet_amount, independent of the shared bank's
      balance -- useful when a bot's stake should not move just because
      other bots sharing the same bank won or lost.
    Either way, _handle_loss's doubling math only ever multiplies whatever
    _base_bet_amount() returned -- the recovery logic itself doesn't know
    or care which mode produced the number it's doubling.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path

from market.live_feeds import LiveFeed
from market.state import MarketSnapshot
from strategies.base import BaseStrategy
from strategies.candle_streak_state import (
    DEFAULT_CANDLE_STREAK_STATE_PATH,
    CandleStreakState,
    save_candle_streak_state,
)
from strategies.result import OrderIntent, StrategyResult
from strategies.types import BetSizingMode, Outcome, OrderSide, TimeInForce
from trading.funds import PortfolioBank
from trading.trade_history import compute_pnl_usd

# How many window-lengths late a pending bet's confirmation can be before
# it's worth a log warning -- e.g. after a Polymarket-side outage skips
# several windows in a row (see the real incident this was built for: a
# window's own market stuck open=True/active=False on Gamma). Observation
# only -- see _pending_age_warning() below, never changes a decision.
_PENDING_WARNING_WINDOW_MULTIPLIER = 4

# How many window-lengths an *unconfirmed* bet may keep retrying before
# giving up outright -- unlike the warning above, this does change the
# decision: past this point, on_order_result(submitted=True) is evidently
# never coming (e.g. the exchange rejecting every FOK attempt), and
# retrying forever would hold the shared trading slot (see
# has_open_trade_cycle below) and starve every other bot indefinitely.
# See _unconfirmed_giveup() below.
_PENDING_GIVEUP_WINDOW_MULTIPLIER = 8

@dataclass(frozen=True, slots=True)
class CandleStreakSettings:
    # How many consecutive same-direction outcomes trigger a contrarian bet.
    streak_length: int

    # Fraction of the shared PortfolioBank's current balance staked on a
    # fresh cycle's first bet -- e.g. 0.05 for 5%. See trading/funds::
    # PortfolioBank. Only actually used when bet_sizing_mode is
    # PERCENT_OF_BANK (the default); still required and validated even in
    # FIXED mode so switching back to PERCENT_OF_BANK later doesn't need a
    # second settings edit.
    bet_percent: Decimal

    # Recovery attempts (doublings) allowed after a loss before giving up.
    max_doublings: int

    # Same guard PolinaSettings uses -- matters more here, since the
    # whole doubling/sizing math assumes prices stay close to 50/50.
    buy_slippage: Decimal

    # Multiplier applied to the losing bet's amount for the next recovery
    # attempt -- "doubling" is the strategy's name and its default (2), but
    # this is configurable so a gentler (e.g. 1.5) or more aggressive
    # recovery curve can be tuned per bot. See _handle_loss below.
    doubling_multiplier: Decimal = Decimal("2")

    # Which of bet_percent/fixed_bet_amount actually sizes a fresh cycle's
    # first bet -- see _base_bet_amount() below. Defaults to the original,
    # bank-relative behavior so existing configs (no bet_sizing_mode/
    # fixed_bet_amount of their own) are unaffected.
    bet_sizing_mode: BetSizingMode = BetSizingMode.PERCENT_OF_BANK

    # Fixed USD amount staked on a fresh cycle's first bet -- required
    # (and must be positive) only when bet_sizing_mode is FIXED; ignored
    # otherwise. Kept independent of the shared PortfolioBank's balance,
    # unlike bet_percent, which is the whole point of this mode: several
    # bots drawing from one shared bank (see trading/funds::PortfolioBank)
    # can still each stake a fixed amount instead of a moving share of a
    # balance the others are also spending from.
    fixed_bet_amount: Decimal | None = None

    def __post_init__(self) -> None:
        decimals = {
            "bet_percent": self.bet_percent,
            "buy_slippage": self.buy_slippage,
            "doubling_multiplier": self.doubling_multiplier,
        }
        for name, value in decimals.items():
            if not isinstance(value, Decimal):
                raise TypeError(f"{name} must be a Decimal")
            if not value.is_finite():
                raise ValueError(f"{name} must be finite")

        if not isinstance(self.streak_length, int):
            raise TypeError("streak_length must be an int")
        if self.streak_length < 1:
            raise ValueError("streak_length must be 1 or greater")

        if not isinstance(self.max_doublings, int):
            raise TypeError("max_doublings must be an int")
        if self.max_doublings < 0:
            raise ValueError("max_doublings must be 0 or greater")

        if not (Decimal("0") < self.bet_percent <= Decimal("1")):
            raise ValueError("bet_percent must be greater than 0 and at most 1")

        if self.buy_slippage < 0:
            raise ValueError("buy_slippage must be 0 or greater")

        if self.doubling_multiplier <= 1:
            raise ValueError("doubling_multiplier must be greater than 1")

        if not isinstance(self.bet_sizing_mode, BetSizingMode):
            raise TypeError("bet_sizing_mode must be a BetSizingMode")

        if self.bet_sizing_mode == BetSizingMode.FIXED:
            if self.fixed_bet_amount is None:
                raise ValueError(
                    "fixed_bet_amount is required when bet_sizing_mode is FIXED"
                )
            if not isinstance(self.fixed_bet_amount, Decimal):
                raise TypeError("fixed_bet_amount must be a Decimal")
            if not self.fixed_bet_amount.is_finite() or self.fixed_bet_amount <= 0:
                raise ValueError("fixed_bet_amount must be a positive, finite Decimal")


class CandleStreakStrategy(BaseStrategy):
    key = "candle_streak"
    display_name = "Candle Streak strategy"
    required_live_feeds = frozenset(
        {
            LiveFeed.UP_BEST_ASK,
            LiveFeed.DOWN_BEST_ASK,
            LiveFeed.MARKET_HISTORY,
        }
    )

    def __init__(
        self,
        settings: CandleStreakSettings,
        *,
        bank: PortfolioBank,
        state_path: Path = DEFAULT_CANDLE_STREAK_STATE_PATH,
    ) -> None:
        self.settings = settings
        self._bank = bank
        self._state_path = state_path

        # Deliberately always fresh, never loaded from disk -- per explicit
        # user instruction, every process restart starts CandleStreak with
        # no pending bet, even mid-recovery-cycle. The file is still
        # written on every state change (see _persist()) purely so the
        # current state is visible on disk; it's just never read back.
        state = CandleStreakState()
        self._pending_direction = state.pending_direction
        self._pending_bet_amount = state.pending_bet_amount
        self._pending_entry_price = state.pending_entry_price
        self._doublings_so_far = state.doublings_so_far
        self._pending_placed_at_start = state.pending_placed_at_start
        self._pending_confirmed = state.pending_confirmed
        self._pending_first_attempted_at_start = state.pending_first_attempted_at_start

        # Same-session re-evaluation dedup only -- deliberately not
        # persisted (see strategies/candle_streak_state.py's module
        # docstring / the implementation plan): losing this on restart
        # just means one harmless extra re-check on the first heartbeat.
        self._last_evaluated_slug: str | None = None

        # Which market the most recent order attempt (_build_order) was
        # actually built against -- read back by on_order_result() once
        # execute_signal.py confirms it. Purely transient, like
        # _last_evaluated_slug: never persisted, never loaded on restart.
        self._last_attempt_market_slug: str | None = None
        self._last_attempt_window_start: int | None = None

    @property
    def has_open_trade_cycle(self) -> bool:
        """True from the moment a bet is decided (_place_bet) until it's
        banked as a win or the recovery cap is hit (_reset_to_idle, called
        by both _bank_win and _give_up) -- exactly the window bot/runner.py
        must keep this bot holding the shared trading slot for, since
        interrupting a martingale mid-recovery would lock in its losses
        (see trading/funds::TradingSlotArbiter's no-preemption rule).
        True even before confirmation/while retrying an unconfirmed
        submission -- releasing early would let another bot take the slot
        and block the retry from ever going through.
        """
        return self._pending_direction is not None

    @property
    def required_history_depth(self) -> int:
        return self.settings.streak_length

    def evaluate(self, market: MarketSnapshot) -> StrategyResult:
        # An already-decided bet that execute_signal.py hasn't confirmed
        # as actually submitted yet (on_order_result was never called, or
        # called with submitted=False) -- checked first and bypasses the
        # session dedup below entirely, since "already acted this
        # session" doesn't apply to a decision that never went through.
        # Real-money entries can't just be silently dropped, so this
        # keeps retrying the exact same direction/amount every heartbeat
        # (fresh ask/token each time) until it's confirmed -- but only up
        # to an explicit cap (_unconfirmed_giveup), not indefinitely: past
        # that cap it's evidently never going to confirm, and holding the
        # shared trading slot for it any longer would starve every other
        # bot -- see _retry_pending_bet/_unconfirmed_giveup.
        if self._pending_direction is not None and not self._pending_confirmed:
            giveup = self._unconfirmed_giveup(market)
            if giveup is not None:
                return giveup
            return self._retry_pending_bet(market)

        if market.market_slug == self._last_evaluated_slug:
            return StrategyResult(reason="Already acted this session", order=None)

        if self._pending_direction is not None:
            return self._handle_pending_result(market)

        return self._check_for_streak(market)

    def _handle_pending_result(self, market: MarketSnapshot) -> StrategyResult:
        # Computed *before* the inner call -- that call can reset
        # _pending_placed_at_start to None (win/give-up both go back to
        # idle), which would make this always see "nothing pending" if
        # checked afterward instead.
        warning = self._pending_age_warning(market)
        result = self._handle_pending_result_inner(market)
        if warning is not None:
            result = replace(result, reason=f"{warning} {result.reason}")
        return result

    def _pending_age_warning(self, market: MarketSnapshot) -> str | None:
        """None in the normal case -- a pending bet is confirmed one
        window after it's placed, every time, unless something skipped
        sessions in between (e.g. the real incident this was built for:
        Polymarket's own market for a window stuck open=True/active=
        False, so that window's session never ran at all). Observation
        only -- never changes what the strategy decides, just makes an
        unusually long wait visible in the log instead of silent.
        """
        if self._pending_placed_at_start is None:
            return None

        window_seconds = market.market_window_end - market.market_window_start
        elapsed = market.market_window_start - self._pending_placed_at_start
        threshold = _PENDING_WARNING_WINDOW_MULTIPLIER * window_seconds
        if elapsed <= threshold:
            return None

        return (
            f"WARNING: pending bet placed {elapsed}s ago (normally ~{window_seconds}s) -- "
            "check whether the market/exchange is having issues."
        )

    def _unconfirmed_giveup(self, market: MarketSnapshot) -> StrategyResult | None:
        """None in the normal case -- an unconfirmed bet keeps retrying
        every heartbeat regardless of how many sessions that spans (see
        evaluate()'s docstring comment). Past
        _PENDING_GIVEUP_WINDOW_MULTIPLIER window-lengths since the first
        attempt, though, on_order_result(submitted=True) is evidently
        never coming (e.g. the exchange rejecting every FOK attempt), and
        this bet gives up outright -- the same has_open_trade_cycle ->
        False transition a resolved loss past max_doublings triggers,
        which lets bot/runner.py release the shared trading slot right
        away instead of starving every other bot indefinitely.

        Not a martingale loss: an order that never confirmed never became
        a real position, so this must not increment _doublings_so_far
        (unlike _handle_loss, which is for a confirmed bet that lost).
        """
        if self._pending_first_attempted_at_start is None:
            return None

        window_seconds = market.market_window_end - market.market_window_start
        elapsed = market.market_window_start - self._pending_first_attempted_at_start
        threshold = _PENDING_GIVEUP_WINDOW_MULTIPLIER * window_seconds
        if elapsed <= threshold:
            return None

        return self._give_up(
            f"Unconfirmed bet still not submitted after {elapsed}s "
            f"(normally ~{window_seconds}s) -- giving up and releasing the trading slot"
        )

    def _handle_pending_result_inner(self, market: MarketSnapshot) -> StrategyResult:
        if not market.market_history:
            # Catalog stale for this session -- don't mark as handled,
            # the next session's history will reference this same
            # window and gets another chance to confirm it.
            return StrategyResult(
                reason="Waiting for history to confirm the previous bet's result",
                order=None,
            )

        self._last_evaluated_slug = market.market_slug
        latest_outcome = market.market_history[-1]

        if latest_outcome == self._pending_direction:
            return self._bank_win()

        if latest_outcome == Outcome.NONE:
            # Genuinely unknown (an anchor-capture gap) -- unlike Gamma,
            # there's no slower fallback that will ever resolve this
            # later via the self-computed path. Treat the same as
            # hitting the recovery cap rather than waiting forever.
            return self._give_up("Previous window's outcome is unknown (gap) -- giving up")

        return self._handle_loss(market)

    def _bank_win(self) -> StrategyResult:
        # compute_pnl_usd here is only for this log line -- it never feeds
        # trading/funds::PortfolioBank, since bot/settlement.py already
        # records this same trade's realized P&L once Gamma confirms it
        # (see PortfolioBank's own docstring on why double-counting would
        # result from also recording it here from this faster, self-
        # computed signal).
        profit = compute_pnl_usd(
            entry_price=self._pending_entry_price,
            amount_usd=self._pending_bet_amount,
            won=True,
        )
        reason = f"Streak bet won: banked ${profit}"
        self._reset_to_idle()
        self._persist()
        return StrategyResult(reason=reason, order=None)

    def _handle_loss(self, market: MarketSnapshot) -> StrategyResult:
        self._doublings_so_far += 1

        if self._doublings_so_far > self.settings.max_doublings:
            return self._give_up(
                f"Recovery cap ({self.settings.max_doublings} doublings) reached -- giving up"
            )

        doubled_amount = self._pending_bet_amount * self.settings.doubling_multiplier
        return self._place_bet(
            market,
            direction=self._pending_direction,
            amount=doubled_amount,
            reason_prefix=f"Loss #{self._doublings_so_far}, "
            f"x{self.settings.doubling_multiplier} to",
        )

    def _give_up(self, reason: str) -> StrategyResult:
        self._reset_to_idle()
        self._persist()
        return StrategyResult(reason=reason, order=None)

    def _reset_to_idle(self) -> None:
        self._pending_direction = None
        self._pending_bet_amount = None
        self._pending_entry_price = None
        self._doublings_so_far = 0
        self._pending_placed_at_start = None
        self._pending_confirmed = False
        self._pending_first_attempted_at_start = None

    def _check_for_streak(self, market: MarketSnapshot) -> StrategyResult:
        self._last_evaluated_slug = market.market_slug
        history = market.market_history
        streak_length = self.settings.streak_length

        if len(history) < streak_length:
            return StrategyResult(reason="Not enough history for a streak yet", order=None)

        recent = history[-streak_length:]
        streak_outcome = recent[0]
        if streak_outcome == Outcome.NONE or any(o != streak_outcome for o in recent):
            return StrategyResult(reason="No streak detected", order=None)

        direction = Outcome.DOWN if streak_outcome == Outcome.UP else Outcome.UP
        amount = self._base_bet_amount()

        return self._place_bet(
            market,
            direction=direction,
            amount=amount,
            reason_prefix=f"{streak_length}-streak of {streak_outcome.value.upper()} detected, betting",
        )

    def _base_bet_amount(self) -> Decimal:
        """A fresh cycle's first bet, before any doubling -- _handle_loss's
        recovery math just multiplies whichever amount this returns, so
        that logic stays identical regardless of how the base was sized.
        """
        if self.settings.bet_sizing_mode == BetSizingMode.FIXED:
            assert self.settings.fixed_bet_amount is not None
            return self.settings.fixed_bet_amount
        return self._bank.current_balance() * self.settings.bet_percent

    def _place_bet(
        self,
        market: MarketSnapshot,
        *,
        direction: Outcome,
        amount: Decimal,
        reason_prefix: str,
    ) -> StrategyResult:
        """Commit to a fresh decision (new streak entry, or a doubled
        recovery bet) and build its first order attempt.

        Commits pending_direction/pending_bet_amount right away --
        has_open_trade_cycle must go True from this instant, not once the
        order is actually confirmed, so the shared trading slot (see
        trading/funds::TradingSlotArbiter) is held through every retry
        this decision takes rather than being lost to another bot
        mid-retry. pending_confirmed starts False and only flips True in
        on_order_result() below, once execute_signal.py reports the order
        actually went through.

        pending_first_attempted_at_start is set here, unconditionally --
        _place_bet is only ever called to start a brand-new order attempt
        (a fresh streak entry, or the next doubled recovery bet once the
        previous one already confirmed and lost), never while an attempt
        is already unconfirmed (that path retries via _retry_pending_bet
        instead) -- so this always marks a genuinely new attempt's start,
        which is exactly what _unconfirmed_giveup measures elapsed time
        against.
        """
        self._pending_direction = direction
        self._pending_bet_amount = amount
        self._pending_confirmed = False
        self._pending_first_attempted_at_start = market.market_window_start
        return self._build_order(market, direction=direction, amount=amount, reason_prefix=reason_prefix)

    def _retry_pending_bet(self, market: MarketSnapshot) -> StrategyResult:
        """Try the already-decided, not-yet-confirmed bet again.

        Reuses the committed direction/amount/doublings exactly as
        decided -- never re-derives them from the current streak or bank
        balance, so a retry can't accidentally turn into a second,
        differently-sized decision. Only the ask/token are re-read from
        market, since those move between heartbeats and across window
        boundaries while a submission keeps failing.
        """
        assert self._pending_direction is not None
        assert self._pending_bet_amount is not None
        return self._build_order(
            market,
            direction=self._pending_direction,
            amount=self._pending_bet_amount,
            reason_prefix="Retrying unconfirmed bet:",
        )

    def _build_order(
        self,
        market: MarketSnapshot,
        *,
        direction: Outcome,
        amount: Decimal,
        reason_prefix: str,
    ) -> StrategyResult:
        ask = market.up_best_ask if direction == Outcome.UP else market.down_best_ask
        if ask is None:
            return StrategyResult(
                reason=f"{direction.value.upper()} ask price is not available",
                order=None,
            )

        token_id = market.up_token_id if direction == Outcome.UP else market.down_token_id

        self._pending_entry_price = ask
        # Which market this attempt actually went out against -- a retry
        # can land on a later session than the one that first decided to
        # bet (see _retry_pending_bet), so on_order_result() needs this
        # to know which window's result the bet, once confirmed, is
        # actually waiting on -- never the original decision's window.
        self._last_attempt_market_slug = market.market_slug
        self._last_attempt_window_start = market.market_window_start
        self._persist()

        return StrategyResult(
            reason=f"{reason_prefix} {direction.value.upper()} ${amount}",
            order=OrderIntent(
                outcome=direction,
                side=OrderSide.BUY,
                token_id=token_id,
                amount_usd=amount,
                time_in_force=TimeInForce.FOK,
                buy_slippage=self.settings.buy_slippage,
                price_difference_slippage=None,
            ),
        )

    def on_order_result(self, *, submitted: bool, slot_denied: bool = False) -> None:
        """Confirms (or leaves unconfirmed) the bet _place_bet/
        _retry_pending_bet just proposed -- see evaluate()'s docstring
        comment for why an unconfirmed bet must never be read as a real
        result.

        slot_denied=True (implies submitted=False) abandons the decision
        outright instead of retrying it: this bet lost the priority
        arbitration and never actually held the shared trading slot (see
        BaseStrategy.on_order_result's docstring -- once granted, the
        arbiter treats every later claim from the same bot_id as "already
        holding," never denied, so this can never cut short a real
        martingale recovery mid-cycle). Denied because it wasn't this
        bot's turn is not the same thing as a real order attempt failing
        -- there's no in-flight submission to protect by retrying, only a
        streak-detection snapshot that's about to go stale. Resetting to
        idle here means the next heartbeat's evaluate() re-checks the
        streak fresh via _check_for_streak() instead of replaying this
        decision against whatever session happens to be active whenever
        the slot eventually frees up -- a bet only ever goes out because
        the strategy evaluated a real streak, never merely because it
        finally became this bot's turn. _last_evaluated_slug must be
        cleared too, not just the pending_* fields: _check_for_streak()
        stamps it before a bet is even placed (so a *confirmed* bet is
        only evaluated once per session), and a denied claim never
        actually held the slot -- leaving it set would make the very
        next heartbeat's "already acted this session" dedup wrongly
        swallow every retry for the rest of this window, even once the
        slot frees up.

        Plain submitted=False (slot_denied=False) intentionally changes
        nothing: pending_direction/pending_bet_amount/doublings_so_far
        all stay exactly as already decided, so the very next heartbeat's
        evaluate() calls _retry_pending_bet() again with the same
        decision -- no state to roll back, because nothing was committed
        as *confirmed* yet. This covers the other submitted=False cause:
        a genuine attempt that reached the executor/slippage guard and
        failed, worth retrying within the same live cycle.

        submitted=True marks _last_attempt_market_slug (set by
        _build_order, right before this call) as "acted on," and starts
        the age-warning clock from _last_attempt_window_start -- both
        anchored to whichever session the order actually landed in, not
        the session that first decided to bet, since a retry can span
        several sessions before finally going through.
        """
        if slot_denied:
            self._reset_to_idle()
            self._last_evaluated_slug = None
            self._persist()
            return
        if not submitted:
            return
        self._pending_confirmed = True
        self._last_evaluated_slug = self._last_attempt_market_slug
        self._pending_placed_at_start = self._last_attempt_window_start
        self._persist()

    def _persist(self) -> None:
        save_candle_streak_state(
            CandleStreakState(
                pending_direction=self._pending_direction,
                pending_bet_amount=self._pending_bet_amount,
                pending_entry_price=self._pending_entry_price,
                doublings_so_far=self._doublings_so_far,
                pending_placed_at_start=self._pending_placed_at_start,
                pending_confirmed=self._pending_confirmed,
                pending_first_attempted_at_start=self._pending_first_attempted_at_start,
            ),
            path=self._state_path,
        )
