"""Persisted cross-session state for CandleStreakStrategy.

Easy idea:
    A martingale recovery cycle spans multiple sessions (a bet placed,
    awaiting its result; if lost, a doubled bet next session; and so
    on). Unlike trading/risk_state.py's RiskState (pure in-memory -- a
    restart just resets a circuit-breaker counter, an acceptable
    trade-off there), losing this state on a restart mid-cycle would be
    a real problem: the bot would come back thinking it's idle, silently
    lose track of whether the last bet won or lost, and could size the
    next bet completely wrong. So this is written to disk every time it
    changes.

Why a plain JSON file, not trading/trade_history.py's .jsonl pattern:
    trade_history.jsonl is an append-only log of many records, growing
    forever. This is the opposite -- one small, mutable object, fully
    rewritten every time it changes. Same atomic-write concern as
    ui/config_writer.py::write_config_file (a crash mid-write must never
    leave a truncated/corrupt file behind) -- same fix, a
    temp-file-then-replace sequence.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from strategies.types import Outcome

DEFAULT_CANDLE_STREAK_STATE_PATH = Path("logs") / "candle_streak_state.json"


@dataclass(slots=True)
class CandleStreakState:
    """Everything CandleStreakStrategy needs to resume correctly after a
    restart. The default (all-idle) is always a safe starting point --
    at worst a resumed process just misses continuing one in-progress
    recovery cycle, rather than corrupting anything.
    """

    cumulative_profit: Decimal = Decimal("0")
    pending_direction: Outcome | None = None
    pending_bet_amount: Decimal | None = None
    pending_entry_price: Decimal | None = None
    doublings_so_far: int = 0

    def to_json_dict(self) -> dict:
        return {
            "cumulative_profit": str(self.cumulative_profit),
            "pending_direction": (
                self.pending_direction.value if self.pending_direction is not None else None
            ),
            "pending_bet_amount": (
                str(self.pending_bet_amount) if self.pending_bet_amount is not None else None
            ),
            "pending_entry_price": (
                str(self.pending_entry_price) if self.pending_entry_price is not None else None
            ),
            "doublings_so_far": self.doublings_so_far,
        }

    @classmethod
    def from_json_dict(cls, data: dict) -> "CandleStreakState":
        pending_direction = data.get("pending_direction")
        pending_bet_amount = data.get("pending_bet_amount")
        pending_entry_price = data.get("pending_entry_price")
        return cls(
            cumulative_profit=Decimal(str(data["cumulative_profit"])),
            pending_direction=Outcome(pending_direction) if pending_direction is not None else None,
            pending_bet_amount=(
                Decimal(str(pending_bet_amount)) if pending_bet_amount is not None else None
            ),
            pending_entry_price=(
                Decimal(str(pending_entry_price)) if pending_entry_price is not None else None
            ),
            doublings_so_far=int(data["doublings_so_far"]),
        )


def load_candle_streak_state(
    path: Path = DEFAULT_CANDLE_STREAK_STATE_PATH,
) -> CandleStreakState:
    """Load persisted state, or a fresh (all-idle) one if there's
    nothing there yet or the file is corrupt -- same "don't crash on
    bad data, just don't have it" precedent trading/trade_history.py::
    load_trade_history already sets.
    """
    if not path.exists():
        return CandleStreakState()

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return CandleStreakState.from_json_dict(data)
    except (json.JSONDecodeError, KeyError, ValueError, TypeError):
        return CandleStreakState()


def save_candle_streak_state(
    state: CandleStreakState, path: Path = DEFAULT_CANDLE_STREAK_STATE_PATH
) -> None:
    """Atomically overwrite the persisted state -- see module docstring
    for why this must be atomic (temp-file-then-replace), unlike
    trade_history.jsonl's simple append.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(state.to_json_dict()), encoding="utf-8")
    tmp_path.replace(path)
