from __future__ import annotations

from decimal import Decimal
from dataclasses import dataclass
from strategies.types import *

@dataclass(frozen=True, slots=True)
class BracketSpec:
    """A pair of resting exit orders a strategy wants placed once its own
    entry order fills -- take-profit and/or stop-loss, bracketing the entry
    price. trading/orders/bracket.py::BracketManager places whichever
    leg(s) are not None the moment the entry fills; if both are given, it
    cancels whichever leg doesn't fill first (OCO) -- a single-leg spec has
    nothing to cancel, it just rides until that one leg fills or the window
    ends. Both legs (when present) are plain OrderIntents (side=SELL,
    time_in_force=GTC) with their own limit_price -- this type just pairs
    them; it carries no behavior of its own.

    At least one of take_profit/stop_loss must be given -- a strategy that
    wants neither should pass bracket=None on its OrderIntent instead of an
    empty BracketSpec (see strategies/chess.py for a strategy where either
    leg is independently optional).
    """

    take_profit: OrderIntent | None
    stop_loss: OrderIntent | None

    def __post_init__(self) -> None:
        if self.take_profit is None and self.stop_loss is None:
            raise ValueError(
                "BracketSpec needs at least one of take_profit/stop_loss -- use "
                "OrderIntent.bracket=None instead of an empty BracketSpec"
            )

@dataclass(frozen=True, slots=True)
class OrderIntent:
    outcome: Outcome
    side: OrderSide
    token_id: str

    amount_usd: Decimal | None = None
    limit_price: Decimal | None = None
    time_in_force: TimeInForce | None = None

    # Pre-submission checks run by bot/session/execute_signal.py::
    # execute_trade_signal, right before the order is handed to the
    # executor -- both compare a value captured when the strategy decided
    # to trade against a fresh value read right before submission, and
    # only ever block an unfavorable move; a favorable move never blocks,
    # no matter how large.
    # None disables the respective check. See strategies/polina.py for how
    # these get set.
    buy_slippage: Decimal | None = None
    price_difference_slippage: Decimal | None = None

    # Only meaningful on a GTC entry order -- trading/orders/tracker.py
    # reports this order's fill, then trading/orders/bracket.py::
    # BracketManager places these two resting sells. None for every FOK
    # order, and for a GTC order with no exit plan.
    bracket: BracketSpec | None = None

@dataclass(frozen=True, slots=True)
class StrategyResult:
    reason: str
    order: OrderIntent | None = None

    @property
    def should_trade(self) -> bool:
        return self.order is not None
