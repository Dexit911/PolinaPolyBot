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
from strategies.types import Outcome, OrderSide, TimeInForce
from trading.trade_history import compute_pnl_usd

# How many window-lengths late a pending bet's confirmation can be before
# it's worth a log warning -- e.g. after a Polymarket-side outage skips
# several windows in a row (see the real incident this was built for: a
# window's own market stuck open=True/active=False on Gamma). Observation
# only -- see _pending_age_warning() below, never changes a decision.
_PENDING_WARNING_WINDOW_MULTIPLIER = 4


@dataclass(frozen=True, slots=True)
class CandleStreakSettings:
    # How many consecutive same-direction outcomes trigger a contrarian bet.
    streak_length: int

    # Base capital reference for a fresh cycle's bet sizing.
    start_trade_amount_usd: Decimal

    # Fraction of (start_trade_amount_usd + cumulative_profit) staked on
    # a fresh cycle's first bet -- e.g. 0.05 for 5%.
    bet_percent: Decimal

    # Recovery attempts (doublings) allowed after a loss before giving up.
    max_doublings: int

    # Same guard PolinaSettings uses -- matters more here, since the
    # whole doubling/sizing math assumes prices stay close to 50/50.
    buy_slippage: Decimal

    def __post_init__(self) -> None:
        decimals = {
            "start_trade_amount_usd": self.start_trade_amount_usd,
            "bet_percent": self.bet_percent,
            "buy_slippage": self.buy_slippage,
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

        if self.start_trade_amount_usd <= 0:
            raise ValueError("start_trade_amount_usd must be greater than 0")

        if not (Decimal("0") < self.bet_percent <= Decimal("1")):
            raise ValueError("bet_percent must be greater than 0 and at most 1")

        if self.buy_slippage < 0:
            raise ValueError("buy_slippage must be 0 or greater")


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
        state_path: Path = DEFAULT_CANDLE_STREAK_STATE_PATH,
    ) -> None:
        self.settings = settings
        self._state_path = state_path

        # Deliberately always fresh, never loaded from disk -- per explicit
        # user instruction, every process restart starts CandleStreak at
        # $0 cumulative profit with no pending bet, even mid-recovery-cycle.
        # The file is still written on every state change (see _persist())
        # purely so the current state is visible on disk; it's just never
        # read back.
        state = CandleStreakState()
        self._cumulative_profit = state.cumulative_profit
        self._pending_direction = state.pending_direction
        self._pending_bet_amount = state.pending_bet_amount
        self._pending_entry_price = state.pending_entry_price
        self._doublings_so_far = state.doublings_so_far
        self._pending_placed_at_start = state.pending_placed_at_start

        # Same-session re-evaluation dedup only -- deliberately not
        # persisted (see strategies/candle_streak_state.py's module
        # docstring / the implementation plan): losing this on restart
        # just means one harmless extra re-check on the first heartbeat.
        self._last_evaluated_slug: str | None = None

    @property
    def has_open_trade_cycle(self) -> bool:
        """True from the moment a bet goes out (_place_bet) until it's
        banked as a win or the recovery cap is hit (_reset_to_idle, called
        by both _bank_win and _give_up) -- exactly the window bot/loop.py
        must keep this bot holding the shared trading slot for, since
        interrupting a martingale mid-recovery would lock in its losses
        (see trading/funds.py::TradingSlotArbiter's no-preemption rule).
        """
        return self._pending_direction is not None

    @property
    def required_history_depth(self) -> int:
        return self.settings.streak_length

    def evaluate(self, market: MarketSnapshot) -> StrategyResult:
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
        profit = compute_pnl_usd(
            entry_price=self._pending_entry_price,
            amount_usd=self._pending_bet_amount,
            won=True,
        )
        self._cumulative_profit += profit
        reason = f"Streak bet won: banked ${profit}, cumulative profit ${self._cumulative_profit}"
        self._reset_to_idle()
        self._persist()
        return StrategyResult(reason=reason, order=None)

    def _handle_loss(self, market: MarketSnapshot) -> StrategyResult:
        loss = compute_pnl_usd(
            entry_price=self._pending_entry_price,
            amount_usd=self._pending_bet_amount,
            won=False,
        )
        self._cumulative_profit += loss
        self._doublings_so_far += 1

        if self._doublings_so_far > self.settings.max_doublings:
            return self._give_up(
                f"Recovery cap ({self.settings.max_doublings} doublings) reached -- giving up"
            )

        doubled_amount = self._pending_bet_amount * 2
        return self._place_bet(
            market,
            direction=self._pending_direction,
            amount=doubled_amount,
            reason_prefix=f"Loss #{self._doublings_so_far}, doubling to",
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
        base = self.settings.start_trade_amount_usd + self._cumulative_profit
        amount = base * self.settings.bet_percent

        return self._place_bet(
            market,
            direction=direction,
            amount=amount,
            reason_prefix=f"{streak_length}-streak of {streak_outcome.value.upper()} detected, betting",
        )

    def _place_bet(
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

        self._pending_direction = direction
        self._pending_bet_amount = amount
        self._pending_entry_price = ask
        # Reset every time a bet actually goes out (fresh or doubled) --
        # the warning above is about "is *this* pending bet unusually
        # late to confirm," not the whole recovery cycle's own age.
        self._pending_placed_at_start = market.market_window_start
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

    def _persist(self) -> None:
        save_candle_streak_state(
            CandleStreakState(
                cumulative_profit=self._cumulative_profit,
                pending_direction=self._pending_direction,
                pending_bet_amount=self._pending_bet_amount,
                pending_entry_price=self._pending_entry_price,
                doublings_so_far=self._doublings_so_far,
                pending_placed_at_start=self._pending_placed_at_start,
            ),
            path=self._state_path,
        )
