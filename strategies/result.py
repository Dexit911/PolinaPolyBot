from decimal import Decimal
from dataclasses import dataclass
from strategies.types import *

@dataclass(frozen=True, slots=True)
class OrderIntent:
    outcome: Outcome
    side: OrderSide

    amount_usd: Decimal | None = None

    # Used later for limit orders
    #limit_price: Decimal | None = None
    #time_in_force: TimeInForce | None = None

@dataclass(frozen=True, slots=True)
class StrategyResult:
    reason: str
    order: OrderIntent | None = None

    @property
    def should_trade(self) -> bool:
        return self.order is not None
