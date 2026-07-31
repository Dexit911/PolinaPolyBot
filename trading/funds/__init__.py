"""Shared-wallet coordination for a multi-bot process.

Four independent pieces, each constructed once (main.py or bot/
supervisor.py) and threaded into every bot's bot/runner.py::run_bot_loop()
call -- re-exported here so callers don't have to know this is a package
(balance.py/arbiter.py/bank.py/live_loss_guard.py) rather than a single
module:

    - BalanceService (balance.py): the only thing that queries the real
      wallet balance.

    - TradingSlotArbiter (arbiter.py): the money model for a shared
      wallet -- only ONE bot may be "in trading" at any moment.

    - PortfolioBank (bank.py): a shared, simulated bankroll every bot's
      bet sizing can draw from.

    - LiveLossGuard (live_loss_guard.py): optional circuit breaker that
      switches the shared executor from live to paper trading once real
      money has lost too many sessions in a row.
"""

from trading.funds.arbiter import ClaimResult, TradingSlotArbiter
from trading.funds.balance import BalanceService
from trading.funds.bank import PortfolioBank, PortfolioBankSettings
from trading.funds.live_loss_guard import LiveLossGuard

__all__ = [
    "BalanceService",
    "ClaimResult",
    "LiveLossGuard",
    "PortfolioBank",
    "PortfolioBankSettings",
    "TradingSlotArbiter",
]