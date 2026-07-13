"""UI-only snapshot of the catalog's most recent entries.

Easy idea:
    ui/tabs/run_tab.py runs in a completely separate process from the
    bot (see ui/bot_process.py) and only ever sees the bot's stdout as
    plain text -- there's no shared memory, and that text can even be
    translated (the "Translate logs" checkbox) before a human reads it.
    Parsing a colored-arrow strip out of that formatted, possibly-
    translated text would be fragile. Same fix as ui/tabs/stats_tab.py
    reading trading/trade_history.py's JSONL file directly instead of
    scraping the trade log: write a small, separate, structured file
    just for this UI widget to read.

Deliberately separate from logs/outcomes.log (bot/logging_setup.py's
log_outcome_event calls): that file's format is unchanged by this and
stays the human-readable source of truth. This is UI plumbing only --
raw (end_ts, outcome) pairs, no source tag (the compact strip only shows
direction + time, not provenance -- the full text log still has that for
anyone who wants it), capped at the last `limit` entries since that's
all the widget ever shows.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from strategies.types import Outcome

DEFAULT_OUTCOME_SNAPSHOT_PATH = Path("logs") / "outcome_catalog_snapshot.json"


def snapshot_path_for_bot(bot_id: str) -> Path:
    """Per-bot snapshot file -- with several bots each running their own
    market/catalog (see trading/instances.py), a single shared
    DEFAULT_OUTCOME_SNAPSHOT_PATH would have each bot's writes clobber the
    others'. Callers pass the result straight through to save/load's own
    path= parameter; nothing here changes the file's shape.
    """
    return Path("logs") / f"outcome_catalog_snapshot.{bot_id}.json"


def save_outcome_catalog_snapshot(
    entries: Sequence[tuple[int, Outcome]] | Sequence[tuple[int, Outcome, object]],
    *,
    window_seconds: int,
    limit: int = 10,
    path: Path = DEFAULT_OUTCOME_SNAPSHOT_PATH,
) -> None:
    """Persist the last `limit` entries as (window-end timestamp, outcome)
    pairs. Accepts either (start_ts, outcome) or (start_ts, outcome,
    source) tuples -- callers already have whichever shape their own
    entries are in (e.g. OutcomeCatalog.all_with_start_ts() includes
    source) and shouldn't need to strip fields themselves.

    Atomic write (temp-file-then-replace), same pattern as ui/
    config_writer.py::write_config_file -- a crash mid-write must never
    leave the UI reading a truncated file.
    """
    recent = list(entries)[-limit:]
    data = [
        {"end_ts": entry[0] + window_seconds, "outcome": entry[1].value}
        for entry in recent
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data), encoding="utf-8")
    tmp_path.replace(path)


def load_outcome_catalog_snapshot(
    path: Path = DEFAULT_OUTCOME_SNAPSHOT_PATH,
) -> list[tuple[int, Outcome]]:
    """Read back what save_outcome_catalog_snapshot() wrote, oldest
    first. Empty list (not an error) if there's nothing there yet or the
    file is corrupt -- same "don't crash on bad data" precedent
    trading/trade_history.py::load_trade_history already sets, since
    this is purely a visual nicety, never load-bearing.
    """
    if not path.exists():
        return []

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [(int(item["end_ts"]), Outcome(item["outcome"])) for item in data]
    except (json.JSONDecodeError, KeyError, ValueError, TypeError):
        return []
