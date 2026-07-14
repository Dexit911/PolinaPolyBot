"""Shared-wallet coordination for a multi-bot process.

Two independent pieces, both constructed once (main.py or bot/supervisor.py)
and threaded into every bot's bot/loop.py::run_bot_loop() call:

    - BalanceService: the only thing that queries the real wallet balance.
      Cached briefly so N bots each checking it every loop iteration
      collapses to about one real balance query per ttl_seconds instead
      of one per bot per iteration (see bot/loop.py's risk gate). Also
      runs the global wallet floor/ceiling rules (trading/risk_rules.py::
      check_wallet_rules) against that cached balance.

    - TradingSlotArbiter: the money model for a shared wallet. Rather than
      give each bot its own dollar budget, only ONE bot may be "in
      trading" at any moment -- see the class docstring for the
      priority/arbitration/no-preemption rules.

    - PortfolioBank: a shared, simulated bankroll every bot's bet sizing
      can draw from -- see its own docstring below.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class ClaimResult:
    granted: bool
    reason: str


class _ArbitrationBatch:
    """One free-slot arbitration window: every bot_id that claims while
    the window is open competes together, decided once by whoever started
    it, after arbitration_seconds.
    """

    __slots__ = ("claimants", "winner", "done")

    def __init__(self) -> None:
        self.claimants: set[str] = set()
        self.winner: str | None = None
        self.done = asyncio.Event()


class TradingSlotArbiter:
    """One exclusive trading slot for the whole bot roster.

    All bots share one wallet; rather than give each its own dollar
    budget, only ONE bot may be "in trading" at any moment. Priority is
    the position passed in bot_ids_in_priority_order (index 0 highest --
    mirrors the manifest order in trading/instances.py).

    Arbitration: when the slot is free and a bot claims it, the claim
    isn't granted immediately -- it opens (or joins) a short arbitration
    window (arbitration_seconds, deliberately shorter than a heartbeat
    interval). Every claim that arrives before the window closes competes
    together; the highest-priority claimant among them wins, and every
    other claimant in that same window is denied -- this is what makes
    "two bots signal at once, priority decides" actually true, since bots
    evaluate independently and can signal within the same instant.

    No preemption, ever: once granted, the slot stays with its holder
    until that bot releases it (bot/loop.py releases once the holding
    strategy's own has_open_trade_cycle turns False -- see strategies/
    base.py). A higher-priority bot claiming while the slot is held is
    simply denied and skips that window's trade; it never interrupts an
    open cycle (e.g. a CandleStreak martingale recovery), since doing so
    would lock in its losses.
    """

    def __init__(
        self,
        bot_ids_in_priority_order: Sequence[str],
        *,
        arbitration_seconds: float = 1.0,
    ) -> None:
        self._priorities: dict[str, int] = {
            bot_id: index for index, bot_id in enumerate(bot_ids_in_priority_order)
        }
        self._arbitration_seconds = arbitration_seconds
        self._holder: str | None = None
        self._batch: _ArbitrationBatch | None = None
        self._lock = asyncio.Lock()

    def holder_id(self) -> str | None:
        return self._holder

    def _priority_of(self, bot_id: str) -> int:
        # Unregistered bot_id (shouldn't happen once trading/instances.py
        # validation runs) sorts last rather than crashing arbitration.
        return self._priorities.get(bot_id, len(self._priorities))

    async def try_claim(self, bot_id: str) -> ClaimResult:
        """Claim the slot for a trade this bot wants to place right now.

        Returns immediately (no arbitration wait) if bot_id already holds
        the slot -- a mid-cycle strategy re-claiming across sessions is
        not competing with anyone, it's just confirming what it already
        has. Returns immediately, denied, if someone else holds it.
        Otherwise participates in (or starts) the current arbitration
        window and awaits its outcome.
        """
        async with self._lock:
            if self._holder == bot_id:
                return ClaimResult(granted=True, reason="already holding")
            if self._holder is not None:
                return ClaimResult(granted=False, reason=f"slot_held_by:{self._holder}")

            starting = self._batch is None
            if starting:
                self._batch = _ArbitrationBatch()
            batch = self._batch
            assert batch is not None
            batch.claimants.add(bot_id)

        if starting:
            await asyncio.sleep(self._arbitration_seconds)
            async with self._lock:
                winner = min(batch.claimants, key=self._priority_of)
                batch.winner = winner
                self._holder = winner
                self._batch = None
                batch.done.set()
        else:
            await batch.done.wait()

        assert batch.winner is not None
        if batch.winner == bot_id:
            return ClaimResult(granted=True, reason="granted")
        return ClaimResult(granted=False, reason=f"slot_held_by:{batch.winner}")

    async def release(self, bot_id: str) -> None:
        """Give up the slot. No-op if bot_id isn't the current holder
        (e.g. a claim that never actually got the slot, or a second
        release from a supervisor cleaning up after a crash).
        """
        async with self._lock:
            if self._holder == bot_id:
                self._holder = None


@dataclass(frozen=True, slots=True)
class PortfolioBankSettings:
    """Starting deposit for the shared PortfolioBank -- set once, before
    a run starts (see PortfolioBank below); not live-editable mid-run.
    """

    starting_balance_usd: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.starting_balance_usd, Decimal):
            raise TypeError("starting_balance_usd must be a Decimal")
        if not self.starting_balance_usd.is_finite():
            raise ValueError("starting_balance_usd must be finite")
        if self.starting_balance_usd <= 0:
            raise ValueError("starting_balance_usd must be greater than 0")


class PortfolioBank:
    """One shared, simulated bankroll for the whole bot roster.

    Bet sizing that wants to be "N% of our portfolio" (see strategies/
    candle_streak.py) reads current_balance() instead of each bot tracking
    its own private capital figure -- so one bot's win immediately grows
    the base every other bot's next bet is sized from, and vice versa on a
    loss.

    Deliberately synchronous, unlike BalanceService: BaseStrategy.
    evaluate() is called synchronously (bot/heartbeat.py), never awaited,
    and both current_balance() and record_realized_pnl() are plain
    Decimal arithmetic with no await in between -- on one event loop, no
    other task can interleave mid-statement, so no lock is needed the way
    BalanceService needs one around its real network call.

    record_realized_pnl() must be called from exactly one place per
    resolved trade -- bot/loop.py's own settlement-confirmation path (see
    its module docstring) -- never from inside a strategy. A strategy that
    also computes its own win/loss for other reasons (e.g. CandleStreak's
    faster self-computed catalog signal, used to decide when to place its
    next bet) must not also feed that number in here, or the same trade's
    P&L would be double-counted.
    """

    def __init__(self, starting_balance_usd: Decimal) -> None:
        self._starting_balance_usd = starting_balance_usd
        self._cumulative_realized_pnl = Decimal("0")

    def current_balance(self) -> Decimal:
        return self._starting_balance_usd + self._cumulative_realized_pnl

    def record_realized_pnl(self, amount_usd: Decimal) -> None:
        self._cumulative_realized_pnl += amount_usd
