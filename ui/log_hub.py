"""Single drain point for the bot subprocess's stdout, fanned out to
whichever log views are currently open (the merged Run-tab view, and any
bot's own filtered Logs sub-tab).

Easy idea:
    ui/bot_process.py's output_queue can only be drained once -- whichever
    caller calls get_nowait() first empties it for everyone else. Before
    this, only ui/tabs/run_tab.py ever read it. Now several widgets need
    the same stream (the merged view, and each open per-bot view's own
    filtered copy), so there has to be exactly one thing draining the
    queue and everyone else subscribes to that instead of reading the
    queue directly.

A subscriber gets every new line, unfiltered -- it's each subscriber's
own job to filter for the bot it cares about (see extract_bot_id() below,
matching the `[bot_id]` tag bot/logging_setup.py's format inserts).
"""

from __future__ import annotations

import queue
import re
from collections import deque
from collections.abc import Callable

from ui.bot_process import BotProcess

_MAX_HISTORY_LINES = 5000

# Matches the "[bot_id]" tag bot/logging_setup.py's _LOG_FORMAT inserts
# between the level and the logger name, e.g.:
#   2026-07-13 10:00:00,123 INFO     [btc-5m] trade.btc-5m: ...
_BOT_ID_TAG = re.compile(r"^\S+ \S+ \S+\s+\[(?P<bot_id>\S+)\]")


def extract_bot_id(line: str) -> str | None:
    """The tagged bot_id for one already-formatted log line, or None for
    a line that doesn't match the standard prefix (e.g. a traceback's
    continuation lines) or was tagged "-" (no bot task was active).
    """
    match = _BOT_ID_TAG.match(line)
    if match is None:
        return None
    bot_id = match.group("bot_id")
    return None if bot_id == "-" else bot_id


class LogHub:
    """Owns the one and only queue.get_nowait() loop over a BotProcess's
    output. Call poll() once per UI tick (see ui/app.py); everything else
    reads through subscribe()/history().

    Also derives live shared-trading-slot state (see trading/funds::
    TradingSlotArbiter) purely from the same text stream: the arbiter
    itself is an in-process object inside the bot subprocess and never
    crosses the process boundary (see ui/bot_process.py), so "who holds
    it right now" and "who's recently been blocked" can only ever be
    inferred from the slot_claimed/slot_released/slot_blocked lines
    bot/session/execute_signal.py, bot/runner.py, and bot/supervisor.py
    already log (see bot/logging_setup.py's event schema) -- see
    slot_status().
    """

    def __init__(self, bot_process: BotProcess) -> None:
        self._bot_process = bot_process
        self._history: deque[str] = deque(maxlen=_MAX_HISTORY_LINES)
        self._subscribers: list[Callable[[list[str]], None]] = []
        self._slot_holder: str | None = None
        self._slot_waiters: set[str] = set()

    def reset(self) -> None:
        """Clear history -- called when a fresh bot subprocess starts, so
        a new run's log views don't open pre-seeded with the previous
        run's lines. Also clears the derived slot state for the same
        reason: a new subprocess starts with a fresh, empty
        TradingSlotArbiter, and any holder/waiters inferred from the
        previous run's lines are meaningless once it's gone.
        """
        self._history.clear()
        self._slot_holder = None
        self._slot_waiters = set()

    def slot_status(self) -> tuple[str | None, tuple[str, ...]]:
        """(holder_bot_id, waiting_bot_ids) as last inferred from the log
        stream -- None/() before any bot has ever claimed/been blocked
        this run. waiting_bot_ids is sorted for stable display order, and
        reset whenever the holder changes (see _process_slot_line) since
        a blocked attempt against the *previous* holder says nothing
        about contention for the new one.
        """
        return self._slot_holder, tuple(sorted(self._slot_waiters))

    def _process_slot_line(self, line: str) -> None:
        bot_id = extract_bot_id(line)
        if bot_id is None:
            return
        if "Trading slot claimed" in line:
            self._slot_holder = bot_id
            self._slot_waiters = set()
        elif "Trading slot released" in line:
            if self._slot_holder == bot_id:
                self._slot_holder = None
                self._slot_waiters = set()
        elif "Skipping trade: trading slot unavailable" in line:
            self._slot_waiters.add(bot_id)

    def subscribe(self, callback: Callable[[list[str]], None]) -> None:
        self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[list[str]], None]) -> None:
        if callback in self._subscribers:
            self._subscribers.remove(callback)

    def poll(self) -> None:
        drained: list[str] = []
        try:
            while True:
                drained.append(self._bot_process.output_queue.get_nowait())
        except queue.Empty:
            pass

        if not drained:
            return

        for line in drained:
            self._process_slot_line(line)

        self._history.extend(drained)
        for callback in list(self._subscribers):
            callback(drained)

    def history(self) -> list[str]:
        return list(self._history)
