
from dataclasses import dataclass
from decimal import Decimal

from .result import StrategyResult, OrderIntent
from .types import Decision, OrderSide, TimeInForce, Outcome

from market.live_feeds import LiveFeed
from market.state import MarketSnapshot

from strategies.base import BaseStrategy


# === Polina ===

@dataclass(frozen=True, slots=True)
class PolinaSettings:
    # Required movement away from Price To Beat.
    threshold_up: Decimal
    threshold_down: Decimal

    # Current V1 interpretation:
    # the permitted Up/Down contract buying-price range.
    min_stake_value: Decimal
    max_stake_value: Decimal

    # Amount to spend when a valid signal is found.
    trade_amount_usd: Decimal

    # Max amount the ask price may drop between the strategy's decision and
    # the order actually reaching the exchange, before the trade is skipped
    # entirely. A rise never blocks the trade, no matter how large -- this
    # only guards against buying into a fading signal, not against paying
    # more. Checked in bot/session/execute_signal.py::execute_trade_signal,
    # since the exchange's own order price can only express a ceiling,
    # never a floor.
    buy_slippage: Decimal

    # Same idea, but on price_difference (current price vs price_to_beat)
    # rather than the ask price -- guards against the underlying signal
    # itself weakening past this amount before the order reaches the
    # exchange. Also checked in bot/session/execute_signal.py::
    # execute_trade_signal.
    price_difference_slippage: Decimal

    def __post_init__(self) -> None:
        values = {
            "threshold_up": self.threshold_up,
            "threshold_down": self.threshold_down,
            "min_stake_value": self.min_stake_value,
            "max_stake_value": self.max_stake_value,
            "trade_amount_usd": self.trade_amount_usd,
            "buy_slippage": self.buy_slippage,
            "price_difference_slippage": self.price_difference_slippage,
        }

        for name, value in values.items():
            if not isinstance(value, Decimal):
                raise TypeError(f"{name} must be a Decimal")

            if not value.is_finite():
                raise ValueError(f"{name} must be finite")

        if self.threshold_up < 0:
            raise ValueError("threshold_up must be 0 or greater")

        if self.threshold_down < 0:
            raise ValueError("threshold_down must be 0 or greater")

        if not Decimal("0") <= self.min_stake_value <= Decimal("1"):
            raise ValueError(
                "min_stake_value must be between 0 and 1"
            )

        if not Decimal("0") <= self.max_stake_value <= Decimal("1"):
            raise ValueError(
                "max_stake_value must be between 0 and 1"
            )

        if self.max_stake_value <= self.min_stake_value:
            raise ValueError(
                "max_stake_value must be greater than "
                "min_stake_value"
            )

        if self.trade_amount_usd <= 0:
            raise ValueError(
                "trade_amount_usd must be greater than 0"
            )

        if self.buy_slippage < 0:
            raise ValueError(
                "buy_slippage must be 0 or greater"
            )

        if self.price_difference_slippage < 0:
            raise ValueError(
                "price_difference_slippage must be 0 or greater"
            )

class PolinaStrategy(BaseStrategy):
    key = "polina"
    display_name = "Polina strategy"
    required_live_feeds = frozenset(
        {
            LiveFeed.CURRENT_PRICE,
            LiveFeed.UP_BEST_ASK,
            LiveFeed.DOWN_BEST_ASK,
        }
    )

    def __init__(self, settings: PolinaSettings) -> None:
        self.settings = settings

    def evaluate(self, market: MarketSnapshot) -> StrategyResult:
        price_difference = market.price_difference

        if price_difference == 0:
            return StrategyResult(
                reason="Current price equals the price to beat",
                order=None,
            )

        # Decide which side is relevant.
        if price_difference > 0:
            if price_difference < self.settings.threshold_up:
                return StrategyResult(
                    reason=(
                        f"Positive difference {price_difference} has not reached "
                        f"UP threshold {self.settings.threshold_up}"
                    ),
                    order=None,
                )

            selected_price = market.up_best_ask
            selected_outcome = Outcome.UP
            selected_token_id = market.up_token_id

        else:
            if price_difference > -self.settings.threshold_down:
                return StrategyResult(
                    reason=(
                        f"Negative difference {price_difference} has not reached "
                        f"DOWN threshold -{self.settings.threshold_down}"
                    ),
                    order=None,
                )

            selected_price = market.down_best_ask
            selected_outcome = Outcome.DOWN
            selected_token_id = market.down_token_id


        if selected_price is None:
            return StrategyResult(
                reason=f"{selected_outcome.value.upper()} ask price is not available",
                order=None,
            )

        # Check only the price of the selected outcome.
        if not (
                self.settings.min_stake_value
                <= selected_price
                <= self.settings.max_stake_value
        ):
            return StrategyResult(
                reason=(
                    f"{selected_outcome.value.upper()} ask price "
                    f"{selected_price} is outside the allowed range "
                    f"[{self.settings.min_stake_value}, "
                    f"{self.settings.max_stake_value}]"
                ),
                order=None,
            )

        return StrategyResult(
            reason=(
                f"{selected_outcome.value.upper()} entry conditions were met: "
                f"difference={price_difference}, ask={selected_price}"
            ),
            order=OrderIntent(
                side=OrderSide.BUY,
                outcome=selected_outcome,
                token_id=selected_token_id,
                amount_usd=self.settings.trade_amount_usd,
                # No limit_price set -- no ceiling on how high the ask may
                # rise before submission (see PolinaSettings.buy_slippage).
                # LiveExecutor/py_clob_client_v2 auto-prices a market order
                # from the live book when limit_price is None.
                time_in_force=TimeInForce.FOK,
                buy_slippage=self.settings.buy_slippage,
                price_difference_slippage=self.settings.price_difference_slippage,
            ),
        )
