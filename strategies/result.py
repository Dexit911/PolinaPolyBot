from __future__ import annotations

from decimal import Decimal
from dataclasses import dataclass
from strategies.types import *

@dataclass(frozen=True, slots=True)
class BracketSpec:
    """A pair of resting exit orders a strategy wants placed once its own
    entry order fills -- take-profit and stop-loss, bracketing the entry
    price. trading/orders/bracket.py::BracketManager places both the
    moment the entry fills and cancels whichever leg doesn't fill first
    (OCO). Both legs are plain OrderIntents (side=SELL, time_in_force=GTC)
    with their own limit_price -- this type just pairs them; it carries no
    behavior of its own.
    """

    take_profit: OrderIntent
    stop_loss: OrderIntent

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
