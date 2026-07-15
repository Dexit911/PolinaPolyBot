"""Cross-session state for CandleStreakStrategy, written to disk but
deliberately never read back.

Easy idea:
    A martingale recovery cycle spans multiple sessions (a bet placed,
    awaiting its result; if lost, a doubled bet next session; and so
    on), so this needs to survive between evaluate() calls within one
    running process. It's written to disk on every change too -- purely
    so the current state is visible/inspectable on disk -- but per
    explicit user instruction, CandleStreakStrategy.__init__ always
    starts from a fresh CandleStreakState() rather than loading this
    file, so a process restart always resets to no pending bet, even
    mid-recovery-cycle. Bet sizing itself no longer lives here at all --
    see trading/funds::PortfolioBank, the shared bankroll every bot's
    fresh-cycle bet is sized against.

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


def state_path_for_bot(bot_id: str) -> Path:
    """Per-bot state file -- with several candle_streak bots running in
    one process (see trading/instances.py), the single shared
    DEFAULT_CANDLE_STREAK_STATE_PATH would have each bot's writes clobber
    the others'. Passed straight to CandleStreakStrategy's own
    state_path= constructor argument.
    """
    return Path("logs") / f"candle_streak_state.{bot_id}.json"


@dataclass(slots=True)
class CandleStreakState:
    """Everything CandleStreakStrategy tracks across sessions within one
    running process. The default (all-idle) is what every process start
    uses -- see the module docstring for why this is never loaded from
    the file it's saved to.
    """

    pending_direction: Outcome | None = None
    pending_bet_amount: Decimal | None = None
    pending_entry_price: Decimal | None = None
    doublings_so_far: int = 0
    # Unix seconds of the window-start the pending bet was placed during
    # -- purely so a resumed process can still tell (and warn) if a bet
    # has been awaiting confirmation unusually long, e.g. after a
    # Polymarket-side outage skipped several windows in a row. Never
    # affects any trading decision, see strategies/candle_streak.py.
    pending_placed_at_start: int | None = None
    # False from the moment pending_direction is decided until
    # on_order_result(submitted=True) confirms the order actually went
    # through -- see strategies/candle_streak.py::evaluate(). While False,
    # a window's outcome must never be read as this bet's result (there is
    # no real bet yet to have won or lost); the strategy instead retries
    # the same pending_direction/pending_bet_amount on every heartbeat.
    pending_confirmed: bool = False
    # Unix seconds of the window-start the *first* attempt at the current
    # pending bet was made during -- set once in _place_bet and never
    # touched by retries (unlike pending_placed_at_start, which is only
    # ever set once confirmed). This is what an unconfirmed retry's own
    # give-up cap measures its age against -- see strategies/
    # candle_streak.py::_PENDING_GIVEUP_WINDOW_MULTIPLIER.
    pending_first_attempted_at_start: int | None = None

    def to_json_dict(self) -> dict:
        return {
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
            "pending_placed_at_start": self.pending_placed_at_start,
            "pending_confirmed": self.pending_confirmed,
            "pending_first_attempted_at_start": self.pending_first_attempted_at_start,
        }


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
