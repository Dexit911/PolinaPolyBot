"""BalanceService: the only thing that queries the real wallet balance.

Cached briefly so N bots each checking it every loop iteration collapses to
about one real balance query per ttl_seconds instead of one per bot per
iteration (see bot/runner.py's risk gate). Also runs the global wallet
floor/ceiling rules (trading/risk_rules.py::check_wallet_rules) against
that cached balance.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from decimal import Decimal

from trading.execution import TradeExecutor
from trading.risk_rules import RiskRuleResult, RiskSettings, check_wallet_rules


class BalanceService:
    """Caches the shared wallet's balance so it's queried roughly once per
    ttl_seconds no matter how many bots are checking it.
    """

    def __init__(
        self,
        executor: TradeExecutor,
        settings: RiskSettings,
        *,
        ttl_seconds: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._executor = executor
        self._settings = settings
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._cached_balance: Decimal | None = None
        self._cached_at: float | None = None
        self._lock = asyncio.Lock()

    async def current_balance(self) -> Decimal | None:
        """The cached balance, refreshed first if the cache has gone stale."""
        async with self._lock:
            now = self._clock()
            if self._cached_at is None or now - self._cached_at >= self._ttl_seconds:
                self._cached_balance = await self._executor.get_balance_usd()
                self._cached_at = now
            return self._cached_balance

    async def force_refresh(self) -> Decimal | None:
        """Refresh immediately, bypassing the TTL -- call right after a
        fill, so the next bot's risk check sees the spent funds rather
        than a stale higher balance for up to ttl_seconds.
        """
        async with self._lock:
            self._cached_balance = await self._executor.get_balance_usd()
            self._cached_at = self._clock()
            return self._cached_balance

    async def check_global_risk(self) -> RiskRuleResult:
        """Wallet floor/ceiling, checked against the cached balance --
        the same check every bot's loop iteration runs, but backed by one
        shared cache instead of each bot's own executor.get_balance_usd()
        call.
        """
        balance = await self.current_balance()
        return check_wallet_rules(self._settings, balance)