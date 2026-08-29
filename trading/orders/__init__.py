"""Resting (GTC limit) order infrastructure.

trading/execution.py::TradeExecutor.execute() covers one-shot FOK market
orders, which is all any strategy has ever needed until now. This package
is the other half: an order that goes on the book and waits -- place it,
poll it until it fills/gets cancelled, and optionally bracket an entry
with a take-profit/stop-loss exit pair. Reusable by any future strategy,
not specific to any one of them.

Only trading.orders.types is re-exported here -- trading.orders.bracket and
trading.orders.tracker both import TradeExecutor from trading.execution,
which itself imports trading.orders.types for the Protocol's type hints;
re-exporting them from this package's own __init__ would make that a real
import cycle (trading.execution -> trading.orders -> trading.execution).
Import them directly: `from trading.orders.bracket import BracketManager`,
`from trading.orders.tracker import RestingOrderTracker`.
"""

from trading.orders.types import (
    BestPrices,
    OrderPurpose,
    OrderStatus,
    RestingOrderHandle,
    RestingOrderResult,
)

__all__ = [
    "BestPrices",
    "OrderPurpose",
    "OrderStatus",
    "RestingOrderHandle",
    "RestingOrderResult",
]
