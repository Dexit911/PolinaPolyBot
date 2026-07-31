"""Smart-money trade logger: one small JSON record per real Polymarket fill.

Confirmed against live traffic (see raw_log/ captured by listen_trades.py)
that Polymarket's CLOB market-channel websocket emits a "last_trade_price"
event per executed trade, shaped like:

    {
      "market": "0xe2b9...",                 # condition id (hex), not the slug
      "asset_id": "321027...",               # CLOB token id -- one per outcome
      "price": "0.46",                       # price per share, string
      "size": "2.173912",                    # shares, string
      "fee_rate_bps": "0",
      "side": "BUY",                         # BUY or SELL -- fresh bet vs exit
      "timestamp": "1785328351008",          # unix ms, string
      "event_type": "last_trade_price",
      "transaction_hash": "0x780b..."
    }

There is no UP/DOWN field and no wallet address in the feed itself:
    - side (UP/DOWN) has to be derived by matching asset_id against the
      window's own up/down token ids (resolved via Gamma once per window --
      see ws_common.resolve_current_window).
    - wallet address isn't in this event at all. transaction_hash is a real
      on-chain tx hash, so it could be resolved to a wallet later via a
      Polygon RPC/explorer lookup, but that's a separate enrichment step,
      not something this websocket feed provides directly.

Run:
    python data_analysis/smart_money/trade_logger.py [--duration SECONDS] [--market btc-5m]

Writes to trades_log/trades_<market_key>_<YYYYMMDD>.jsonl, one line per
trade: {ts_utc, market_slug, side, action, price, size, notional_usd,
timestamp_ms, asset_id, transaction_hash}.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ws_common import now_iso, stream_market_channel

TRADES_LOG_DIR = Path(__file__).resolve().parent / "trades_log"


class TradeLogger:
    def __init__(self, market_key: str) -> None:
        self._market_key = market_key
        self._path: Path | None = None
        self._fh = None

    def _ensure_open(self) -> None:
        TRADES_LOG_DIR.mkdir(parents=True, exist_ok=True)
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        path = TRADES_LOG_DIR / f"trades_{self._market_key}_{day}.jsonl"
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


def build_trade_record(window: dict[str, Any], event: dict[str, Any]) -> dict[str, Any] | None:
    if event.get("event_type") != "last_trade_price":
        return None

    asset_id = event.get("asset_id")
    if asset_id == window["up_token_id"]:
        side = "UP"
    elif asset_id == window["down_token_id"]:
        side = "DOWN"
    else:
        side = "UNKNOWN"

    try:
        price = float(event["price"])
        size = float(event["size"])
        timestamp_ms = int(event["timestamp"])
    except (KeyError, TypeError, ValueError):
        return None

    return {
        "ts_utc": now_iso(),
        "market_slug": window["slug"],
        "side": side,
        "action": event.get("side"),  # BUY/SELL -- fresh bet vs exit
        "price": price,
        "size": size,
        "notional_usd": round(price * size, 6),
        "timestamp_ms": timestamp_ms,
        "asset_id": asset_id,
        "transaction_hash": event.get("transaction_hash"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", default="btc-5m", help="Market key from configs/market_config.py")
    parser.add_argument(
        "--duration",
        type=float,
        default=0,
        help="Seconds to run before stopping (0 = run until Ctrl+C, the default -- meant to run continuously).",
    )
    args = parser.parse_args()
    duration = None if args.duration == 0 else args.duration

    logger = TradeLogger(args.market)

    def on_event(window: dict[str, Any], item: dict[str, Any]) -> None:
        record = build_trade_record(window, item)
        if record is None:
            return
        logger.write(record)
        print(
            f"[{record['ts_utc']}] {record['market_slug']} {record['side']:<5} "
            f"{record['action']:<4} {record['size']:.2f} shares @ {record['price']:.3f} "
            f"(${record['notional_usd']:.2f})",
            flush=True,
        )

    print(f"[{now_iso()}] starting trade logger for {args.market}, duration={duration or 'unlimited'}s", flush=True)
    try:
        asyncio.run(stream_market_channel(args.market, on_event, duration_seconds=duration))
    except KeyboardInterrupt:
        pass
    finally:
        logger.close()


if __name__ == "__main__":
    main()
