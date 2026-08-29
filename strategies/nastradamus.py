"""Nastradamus: peeks at the *next* market window's order book while the
current window is still running, and enters early once the highest early
bid has already reached a worthwhile price.

The idea: Polymarket opens next-window betting ahead of the boundary, so
by some point in the current window, early money is already sitting on
the next one -- that early best bid is treated as a signal of which side
the market expects to win, not just a price to react to later.

Entry is a resting (GTC) limit buy on whichever outcome (UP/DOWN) has the
higher next-market best bid, placed at that observed bid, only once it's
reached settings.entry_threshold and only during the strategy's own
window_start-window_end peek window (elapsed seconds since the *current*
session started -- deliberately its own setting, not trading/
timeframes.py::TimeframeConfig.active_windows, which is shared by every
bot on a timeframe; see that module's docstring). Once filled, a take-
profit/stop-loss bracket (trading/orders/bracket.py) closes the position
without waiting for market resolution.
"""

from dataclasses import dataclass
from decimal import Decimal

from market.live_feeds import LiveFeed
from market.state import MarketSnapshot
from strategies.base import BaseStrategy
from strategies.result import BracketSpec, OrderIntent, StrategyResult
from strategies.types import Outcome, OrderSide, TimeInForce
from trading.timeframes import parse_offset


@dataclass(frozen=True, slots=True)
class NastradamusSettings:
    # MM:SS elapsed-since-session-start bounds, same shape as trading/
    # timeframes.py::ActiveWindow -- this strategy's own peek window, not
    # the shared per-timeframe one.
    window_start: str
    window_end: str

    # The minimum next-market best bid worth acting on -- we don't buy at
    # just any observed price, only once early betting has already pushed
    # a side's bid up to this floor.
    entry_threshold: Decimal

    # Take-profit / stop-loss offsets added to (resp. subtracted from) the
    # entry price for the two resting exit legs placed once the entry
    # fills (see trading/orders/bracket.py).
    take_profit_offset: Decimal
    stop_loss_offset: Decimal

    amount_usd: Decimal

    def __post_init__(self) -> None:
        try:
            start_seconds = parse_offset(self.window_start)
            end_seconds = parse_offset(self.window_end)
        except (ValueError, AttributeError) as exc:
            raise ValueError(
                f"window_start/window_end must look like MM:SS: {exc}"
            ) from exc

        if start_seconds < 0 or end_seconds < 0:
            raise ValueError("window_start/window_end must not be negative")
        if end_seconds <= start_seconds:
            raise ValueError("window_end must be after window_start")

        decimal_fields = {
            "entry_threshold": self.entry_threshold,
            "take_profit_offset": self.take_profit_offset,
            "stop_loss_offset": self.stop_loss_offset,
            "amount_usd": self.amount_usd,
        }
        for name, value in decimal_fields.items():
            if not isinstance(value, Decimal):
                raise TypeError(f"{name} must be a Decimal")
            if not value.is_finite():
                raise ValueError(f"{name} must be finite")

        if not Decimal("0") < self.entry_threshold < Decimal("1"):
            raise ValueError("entry_threshold must be between 0 and 1")
        if self.take_profit_offset <= 0:
            raise ValueError("take_profit_offset must be greater than 0")
        if self.stop_loss_offset <= 0:
            raise ValueError("stop_loss_offset must be greater than 0")
        if self.amount_usd <= 0:
            raise ValueError("amount_usd must be greater than 0")

    @property
    def window_start_seconds(self) -> int:
        return parse_offset(self.window_start)

    @property
    def window_end_seconds(self) -> int:
        return parse_offset(self.window_end)


class NastradamusStrategy(BaseStrategy):
    key = "nastradamus"
    display_name = "Nastradamus strategy"
    required_live_feeds = frozenset({LiveFeed.NEXT_MARKET_BOOK})

    def __init__(self, settings: NastradamusSettings) -> None:
        self.settings = settings

    def evaluate(self, market: MarketSnapshot) -> StrategyResult:
        elapsed_seconds = (market.captured_at_ms / 1000) - market.market_window_start
        if not (
            self.settings.window_start_seconds
            <= elapsed_seconds
            <= self.settings.window_end_seconds
        ):
            return StrategyResult(
                reason=(
                    f"Outside peek window ({self.settings.window_start}-"
                    f"{self.settings.window_end}); elapsed={elapsed_seconds:.0f}s"
                ),
                order=None,
            )

        up_bid = market.next_up_best_bid
        down_bid = market.next_down_best_bid
        if up_bid is None and down_bid is None:
            return StrategyResult(reason="Next market order book has no bids yet", order=None)

        if down_bid is None or (up_bid is not None and up_bid >= down_bid):
            highest_bid: Decimal = up_bid  # type: ignore[assignment]
            outcome = Outcome.UP
            token_id = market.next_up_token_id
        else:
            highest_bid = down_bid
            outcome = Outcome.DOWN
            token_id = market.next_down_token_id

        if highest_bid < self.settings.entry_threshold:
            return StrategyResult(
                reason=(
                    f"Highest next-market bid {highest_bid} ({outcome.value.upper()}) "
                    f"has not reached entry_threshold {self.settings.entry_threshold}"
                ),
                order=None,
            )

        if token_id is None:
            return StrategyResult(reason="Next market token id not resolved yet", order=None)

        stop_loss_price = highest_bid - self.settings.stop_loss_offset
        if stop_loss_price <= 0:
            return StrategyResult(
                reason=(
                    f"stop_loss_offset {self.settings.stop_loss_offset} would put "
                    f"the stop at or below 0 from entry {highest_bid}"
                ),
                order=None,
            )
        take_profit_price = highest_bid + self.settings.take_profit_offset

        bracket = BracketSpec(
            take_profit=OrderIntent(
                outcome=outcome,
                side=OrderSide.SELL,
                token_id=token_id,
                amount_usd=self.settings.amount_usd,
                limit_price=take_profit_price,
                time_in_force=TimeInForce.GTC,
            ),
            stop_loss=OrderIntent(
                outcome=outcome,
                side=OrderSide.SELL,
                token_id=token_id,
                amount_usd=self.settings.amount_usd,
                limit_price=stop_loss_price,
                time_in_force=TimeInForce.GTC,
            ),
        )

        return StrategyResult(
            reason=(
                f"Next-market {outcome.value.upper()} bid reached {highest_bid} "
                f">= entry_threshold {self.settings.entry_threshold}"
            ),
            order=OrderIntent(
                outcome=outcome,
                side=OrderSide.BUY,
                token_id=token_id,
                amount_usd=self.settings.amount_usd,
                limit_price=highest_bid,
                time_in_force=TimeInForce.GTC,
                bracket=bracket,
            ),
        )
