"""TradingSlotArbiter: the money model for a shared wallet.

Rather than give each bot its own dollar budget, only ONE bot may be "in
trading" at any moment -- see the class docstring for the
priority/arbitration/no-preemption rules.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass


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
    until that bot releases it (bot/runner.py releases once the holding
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