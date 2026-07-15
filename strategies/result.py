from decimal import Decimal
from dataclasses import dataclass
from strategies.types import *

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

@dataclass(frozen=True, slots=True)
class StrategyResult:
    reason: str
    order: OrderIntent | None = None

    @property
    def should_trade(self) -> bool:
        return self.order is not None
