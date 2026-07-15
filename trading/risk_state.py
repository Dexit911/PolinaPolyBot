"""Mutable risk-tracking state that persists across market sessions.

Unlike SessionState (recreated fresh for every market window), this lives
for the life of the bot process -- it's what lets a rule reason about "N
losses in a row" across sessions, not just within one. Created once in
bot/runner.py and threaded through every iteration.
"""

from dataclasses import dataclass


@dataclass(slots=True)
class RiskState:
    consecutive_losses: int = 0

    def record_win(self) -> None:
        self.consecutive_losses = 0

    def record_loss(self) -> None:
        self.consecutive_losses += 1