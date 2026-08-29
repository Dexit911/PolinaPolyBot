"""Plain data shapes for the resting-order subsystem -- see trading/orders/
__init__.py for the package's overall job.
"""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from strategies.types import Outcome, OrderSide


class OrderStatus(StrEnum):
    OPEN = "open"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class OrderPurpose(StrEnum):
    ENTRY = "entry"
    TAKE_PROFIT = "take_profit"
    STOP_LOSS = "stop_loss"


@dataclass(frozen=True, slots=True)
class RestingOrderHandle:
    """A resting order accepted onto the book (or, for PaperExecutor,
    into its own in-memory simulation) -- not yet known to be filled.
    trading/orders/tracker.py polls these; trading/orders/bracket.py links
    an ENTRY handle's two exit legs together.
    """

    order_id: str
    profile_id: str
    token_id: str
    outcome: Outcome
    side: OrderSide
    limit_price: Decimal
    amount_usd: Decimal
    purpose: OrderPurpose


@dataclass(frozen=True, slots=True)
class RestingOrderResult:
    """Outcome of *submitting* a resting order -- accepted onto the book or
    rejected outright. Mirrors trading/execution.py::ExecutionResult's
    success/reason shape. success=True means the order is resting, not that
    it has filled -- see OrderStatus/RestingOrderTracker for that.
    """

    success: bool
    reason: str
    handle: RestingOrderHandle | None = None


@dataclass(frozen=True, slots=True)
class BestPrices:
    """Top-of-book snapshot for one token, as a plain value -- trading/
    must not depend on market/'s live-feed internals, so the caller
    (RestingOrderTracker) is responsible for turning a real order book
    into this before handing it to an executor.
    """

    best_bid: Decimal | None
    best_ask: Decimal | None
