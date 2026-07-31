"""LiveLossGuard: the process-wide "stop risking real money" breaker.

Every bot in a process shares one TradeExecutor (see trading/execution.py),
so a losing streak while trading real money isn't a per-bot concern the way
BotInstance.max_consecutive_losses is -- it's a property of the shared
wallet. One guard, constructed once by bot/supervisor.py alongside
BalanceService/TradingSlotArbiter/PortfolioBank, is threaded into every
bot's bot/runner.py::run_bot_loop() call and fed each session's resolved
result via record_session().

Optional: if RiskSettings.switch_to_paper_after_losses is None, or the
executor in play isn't a SwitchableExecutor (e.g. the process was started
without --live, so there's no real money at risk to begin with), every
record_session() call is a no-op.
"""

from __future__ import annotations

from trading.execution import SwitchableExecutor


class LiveLossGuard:
    def __init__(
        self,
        *,
        executor: SwitchableExecutor | None,
        limit: int | None,
    ) -> None:
        self._executor = executor
        self._limit = limit
        self._consecutive_losses = 0

    def record_session(self, won: bool | None) -> None:
        """Update the streak from one session's resolved trade result.

        won=None covers both "this session never traded" and "traded but
        the outcome couldn't be resolved" -- bot/settlement.py's own
        _resolve_trade_result() already collapses both to None, and
        neither should move this streak either way.
        """
        if self._limit is None or self._executor is None or not self._executor.is_live:
            return

        if won is None:
            return

        if won:
            self._consecutive_losses = 0
            return

        self._consecutive_losses += 1
        if self._consecutive_losses < self._limit:
            return

        reason = (
            f"{self._consecutive_losses} consecutive real-money losses reached the limit "
            f"{self._limit}"
        )
        self._executor.trip_to_paper(reason)
