"""PortfolioBank: a shared, simulated bankroll every bot's bet sizing can
draw from.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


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
    resolved trade -- bot/settlement.py::settle_session, called once by
    bot/runner.py after each session ends (see its module docstring) --
    never from inside a strategy. A strategy that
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