"""Per-wallet money objects for a multi-bot, multi-wallet process.

Three independent pieces, each constructed once per enabled wallet (see
bot/supervisor.py::run_all_bots and trading/profiles.py::ProfileRuntime)
and threaded into every bot's bot/runner.py::run_bot_loop() call --
re-exported here so callers don't have to know this is a package
(balance.py/bank.py/live_loss_guard.py) rather than a single module:

    - BalanceService (balance.py): the only thing that queries one
      wallet's real balance.

    - PortfolioBank (bank.py): one wallet's simulated bankroll, that
      wallet's own bet sizing can draw from.

    - LiveLossGuard (live_loss_guard.py): optional circuit breaker that
      switches one wallet's executor from live to paper trading once
      real money has lost too many sessions in a row on that wallet.

There is deliberately no shared trading-slot/arbiter here -- every
enabled wallet independently decides whether it can take a given trade
(see bot/session/execute_signal.py's fan-out and CLAUDE.md's
"Multi-wallet" section for why no cross-wallet/cross-bot exclusivity is
needed).
"""

from trading.funds.balance import BalanceService
from trading.funds.bank import PortfolioBank, PortfolioBankSettings
from trading.funds.live_loss_guard import LiveLossGuard

__all__ = [
    "BalanceService",
    "LiveLossGuard",
    "PortfolioBank",
    "PortfolioBankSettings",
]
