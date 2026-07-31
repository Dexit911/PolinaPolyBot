"""Raw debug capture of every Polymarket CLOB market-channel event.

Why this exists:
    Confirms the wire format before trusting field names in real parsing
    logic. This dumps everything -- book snapshots, price_change deltas,
    last_trade_price fills -- to raw_log/. Confirmed once (see
    data_analysis/smart_money/README.md-equivalent notes in ws_common.py's
    docstring): each 5-minute window is its own market with its own token
    ids, so the connection is rebuilt every window.

    For an always-on lightweight trade log (not a firehose of book/
    price_change spam), use trade_logger.py instead -- it filters down to
    just last_trade_price and writes one small JSON record per real trade.

Run:
    python data_analysis/smart_money/listen_trades.py [--duration SECONDS] [--market btc-5m]

Defaults to running for 1800 seconds (30 minutes). Pass --duration 0 to run
until Ctrl+C.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ws_common import now_iso, stream_market_channel

RAW_LOG_DIR = Path(__file__).resolve().parent / "raw_log"


class RawLogger:
    """Appends one JSON line per event, flushed immediately -- this is a
    debug capture tool, not part of the live trading path, so durability
    (flush every line) matters more than throughput.
    """

    def __init__(self) -> None:
        self._path: Path | None = None
        self._fh = None

    def _ensure_open(self) -> None:
        RAW_LOG_DIR.mkdir(parents=True, exist_ok=True)
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        path = RAW_LOG_DIR / f"ws_raw_{day}.jsonl"
        if path != self._path:
            if self._fh is not None:
                self._fh.close()
            self._path = path
            self._fh = path.open("a", encoding="utf-8")

    def write(self, record: dict[str, Any]) -> None:
        self._ensure_open()
        self._fh.write(json.dumps(record, separators=(",", ":")) + "\n")
        self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", default="btc-5m", help="Market key from configs/market_config.py")
    parser.add_argument(
        "--duration",
        type=float,
        default=1800,
        help="Seconds to run before stopping (0 = run until Ctrl+C). Default 1800 (30 min).",
    )
    args = parser.parse_args()
    duration = None if args.duration == 0 else args.duration

    logger = RawLogger()

    def on_event(window: dict[str, Any], item: dict[str, Any]) -> None:
        logger.write({"recv_ts_utc": now_iso(), "market_slug": window["slug"], "event": item})
        event_type = item.get("event_type")
        if event_type and event_type != "book":
            print(
                f"[{now_iso()}] NON-BOOK EVENT event_type={event_type!r} "
                f"in {window['slug']}: {json.dumps(item)[:500]}",
                flush=True,
            )

    print(f"[{now_iso()}] starting raw capture for {args.market}, duration={duration or 'unlimited'}s", flush=True)
    try:
        asyncio.run(stream_market_channel(args.market, on_event, duration_seconds=duration))
    except KeyboardInterrupt:
        pass
    finally:
        logger.close()


if __name__ == "__main__":
    main()
