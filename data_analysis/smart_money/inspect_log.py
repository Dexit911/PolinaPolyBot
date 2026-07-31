"""Summarize a raw_log/ws_raw_*.jsonl file captured by listen_trades.py.

Prints, per event_type: a count and one full example -- the point is to
confirm real field names/shapes before trusting them in parsing logic,
rather than guessing from docs/memory.

Run:
    python data_analysis/smart_money/inspect_log.py [path/to/ws_raw_*.jsonl]

Defaults to the most recently modified file under raw_log/.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

RAW_LOG_DIR = Path(__file__).resolve().parent / "raw_log"


def latest_log() -> Path:
    candidates = sorted(RAW_LOG_DIR.glob("ws_raw_*.jsonl"), key=lambda p: p.stat().st_mtime)
    if not candidates:
        raise SystemExit(f"No log files found under {RAW_LOG_DIR}")
    return candidates[-1]


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else latest_log()
    print(f"Reading {path}\n")

    counts: Counter[str] = Counter()
    examples: dict[str, dict] = {}
    markets_seen: set[str] = set()
    total_lines = 0
    meta_lines = 0

    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            total_lines += 1
            record = json.loads(line)

            if "meta" in record:
                meta_lines += 1
                continue

            event = record.get("event")
            if not isinstance(event, dict):
                counts["<non-dict-event>"] += 1
                continue

            markets_seen.add(record.get("market_slug", "?"))
            event_type = event.get("event_type", "<no event_type field>")
            counts[event_type] += 1
            if event_type not in examples:
                examples[event_type] = record

    print(f"Total lines: {total_lines} (meta/subscribe lines: {meta_lines})")
    print(f"Distinct market windows seen: {len(markets_seen)} -> {sorted(markets_seen)}")
    print()
    print("Event type counts:")
    for event_type, count in counts.most_common():
        print(f"  {event_type:<25} {count}")
    print()

    for event_type, record in examples.items():
        print(f"--- Example of event_type={event_type!r} ---")
        print(json.dumps(record, indent=2))
        print()

    non_book = {k: v for k, v in examples.items() if k not in ("book",)}
    if non_book:
        print("=== Non-book event field names (for parsing logic) ===")
        for event_type, record in non_book.items():
            event = record["event"]
            print(f"{event_type}: {sorted(event.keys())}")
    else:
        print("No non-book events captured yet -- run listen_trades.py longer.")


if __name__ == "__main__":
    main()
