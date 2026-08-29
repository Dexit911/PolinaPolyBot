
"""Trading rule settings."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TradingSettings:
    """Global, not wallet-specific -- see trading/profiles.py::Profile.
    max_trade_usd for the per-wallet hard order ceiling that used to live
    here as max_live_trade_usd.
    """

    max_trades_per_session: int = 1

    def __post_init__(self) -> None:
        if self.max_trades_per_session <= 0:
            raise ValueError("max_trades_per_session must be greater than 0")

