
"""Trading rule settings."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class TradingSettings:
    max_trades_per_session: int = 1

    # Hard ceiling enforced by LiveExecutor regardless of what a strategy
    # requests -- defense in depth against a strategy bug or misconfigured
    # trade_amount_usd placing an oversized real order.
    max_live_trade_usd: Decimal = Decimal("10")

    def __post_init__(self) -> None:
        if self.max_trades_per_session <= 0:
            raise ValueError("max_trades_per_session must be greater than 0")

        if self.max_live_trade_usd <= 0:
            raise ValueError("max_live_trade_usd must be greater than 0")

