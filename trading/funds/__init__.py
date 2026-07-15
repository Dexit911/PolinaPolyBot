"""Shared-wallet coordination for a multi-bot process.

Three independent pieces, each constructed once (main.py or bot/
supervisor.py) and threaded into every bot's bot/runner.py::run_bot_loop()
call -- re-exported here so callers don't have to know this is a package
(balance.py/arbiter.py/bank.py) rather than a single module:

    - BalanceService (balance.py): the only thing that queries the real
      wallet balance.

    - TradingSlotArbiter (arbiter.py): the money model for a shared
      wallet -- only ONE bot may be "in trading" at any moment.

    - PortfolioBank (bank.py): a shared, simulated bankroll every bot's
      bet sizing can draw from.
"""

from trading.funds.arbiter import ClaimResult, TradingSlotArbiter
from trading.funds.balance import BalanceService
from trading.funds.bank import PortfolioBank, PortfolioBankSettings

__all__ = [
    "BalanceService",
    "ClaimResult",
    "PortfolioBank",
    "PortfolioBankSettings",
    "TradingSlotArbiter",
]