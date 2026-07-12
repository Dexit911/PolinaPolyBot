
"""RTDS websocket helpers for live crypto prices.

Easy idea:
    RTDS is Polymarket's live-data websocket. It is where current BTC/ETH
    oracle prices arrive.

This file owns:
    - parsing RTDS price payloads
    - sending RTDS text PING messages
    - one-shot current price fetch used by debug snapshots

What it should not own:
    - strategy decisions
    - market slug discovery
    - order-book fetching
"""

import asyncio
import contextlib
import json
import time
from typing import Any

import websockets

from configs.market_config import MarketConfig
from market.api import RTDS_WS, utc_iso_from_seconds


def select_price_from_payload(
    payload: dict[str, Any],
    target_ms: int,
) -> tuple[float, int] | None:
    """Pick the price point closest to target_ms from an RTDS payload."""
    if payload.get("value") is not None:
        timestamp = int(payload.get("timestamp") or time.time_ns() // 1_000_000)
        return float(payload["value"]), timestamp

    points = payload.get("data")
    if isinstance(points, list) and points:
        valid_points = [
            point
            for point in points
            if isinstance(point, dict)
            and point.get("value") is not None
            and point.get("timestamp") is not None
        ]
        if valid_points:
            closest = min(
                valid_points,
                key=lambda point: abs(int(point["timestamp"]) - target_ms),
            )
            return float(closest["value"]), int(closest["timestamp"])

    return None


async def send_rtds_pings(websocket: Any) -> None:
    """RTDS requires text PING messages, separate from WebSocket ping frames."""
    while True:
        await asyncio.sleep(5)
        await websocket.send("PING")


async def get_chainlink_price_near_start(
    target_ms: int,
    config: MarketConfig,
) -> dict[str, Any]:
    """Open RTDS briefly and return one price near target_ms.

    This is useful for debug snapshots. The main bot should prefer the
    long-running listener in market/listeners.py so it does not reconnect too
    often.
    """
    subscription = {
        "action": "subscribe",
        "subscriptions": [
            {
                "topic": "crypto_prices_chainlink",
                "type": "*",
                "filters": json.dumps(
                    {"symbol": config.rtds_symbol}, separators=(",", ":")
                ),
            }
        ],
    }

    async with websockets.connect(
        RTDS_WS,
        open_timeout=10,
        close_timeout=3,
        ping_interval=None,
        max_size=2_000_000,
    ) as websocket:
        await websocket.send(json.dumps(subscription))
        ping_task = asyncio.create_task(send_rtds_pings(websocket))

        try:
            async with asyncio.timeout(15):
                while True:
                    raw_message = await websocket.recv()
                    if isinstance(raw_message, bytes):
                        raw_message = raw_message.decode("utf-8", errors="replace")

                    raw_text = str(raw_message).strip()
                    if not raw_text or raw_text.upper() == "PONG":
                        continue

                    try:
                        message = json.loads(raw_text)
                    except json.JSONDecodeError:
                        continue

                    messages = message if isinstance(message, list) else [message]
                    for item in messages:
                        if not isinstance(item, dict):
                            continue
                        if item.get("topic") not in {
                            "crypto_prices",
                            "crypto_prices_chainlink",
                        }:
                            continue

                        payload = item.get("payload") or {}
                        if not isinstance(payload, dict):
                            continue
                        if (
                            str(payload.get("symbol", "")).lower()
                            != config.rtds_symbol.lower()
                        ):
                            continue

                        selected = select_price_from_payload(payload, target_ms)
                        if selected is None:
                            continue

                        value, source_timestamp_ms = selected
                        return {
                            "current_price": value,
                            "source_timestamp_ms": source_timestamp_ms,
                            "source_timestamp_utc": utc_iso_from_seconds(
                                source_timestamp_ms / 1000
                            ),
                            "offset_from_program_start_ms": (
                                source_timestamp_ms - target_ms
                            ),
                        }
        finally:
            ping_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ping_task
