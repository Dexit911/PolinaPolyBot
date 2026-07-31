"""Shared plumbing for talking to Polymarket's CLOB market-channel websocket.

Confirmed against real traffic (see raw_log/ captured by listen_trades.py):
each 5-minute BTC Up/Down window is its own market with its own pair of
CLOB token ids, so a subscription only lives for one window -- the caller
must reconnect with a fresh subscription every window.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from configs.market_config import get_market_config  # noqa: E402
from market.api import REQUEST_TIMEOUT  # noqa: E402
from market.gamma import find_current_market, get_outcome_tokens  # noqa: E402

CLOB_MARKET_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"

OnEvent = Callable[[dict[str, Any], dict[str, Any]], Awaitable[None] | None]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def resolve_current_window(session: aiohttp.ClientSession, market_key: str) -> dict[str, Any]:
    config = get_market_config(market_key)
    market, start_ts, _server_time = await find_current_market(session, config)
    tokens, _gamma_prices = get_outcome_tokens(market)
    slug = market.get("_resolved_slug") or market.get("slug")
    return {
        "slug": slug,
        "start_ts": start_ts,
        "end_ts": start_ts + config.window_seconds,
        "up_token_id": tokens["up"],
        "down_token_id": tokens["down"],
    }


async def _stream_one_window(window: dict[str, Any], on_event: OnEvent, deadline: float) -> None:
    subscription = {
        "type": "market",
        "assets_ids": [window["up_token_id"], window["down_token_id"]],
    }
    print(
        f"[{now_iso()}] connecting for {window['slug']} "
        f"(up={window['up_token_id']} down={window['down_token_id']}), "
        f"streaming until unix {deadline:.0f}",
        flush=True,
    )

    async with websockets.connect(
        CLOB_MARKET_WS,
        open_timeout=10,
        close_timeout=3,
        max_size=5_000_000,
    ) as ws:
        await ws.send(json.dumps(subscription))

        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return
            try:
                raw_message = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except asyncio.TimeoutError:
                return

            if isinstance(raw_message, bytes):
                raw_message = raw_message.decode("utf-8", errors="replace")
            raw_text = str(raw_message).strip()
            if not raw_text:
                continue

            try:
                message = json.loads(raw_text)
            except json.JSONDecodeError:
                continue

            items = message if isinstance(message, list) else [message]
            for item in items:
                if not isinstance(item, dict):
                    continue
                result = on_event(window, item)
                if asyncio.iscoroutine(result):
                    await result


async def stream_market_channel(
    market_key: str,
    on_event: OnEvent,
    *,
    duration_seconds: float | None,
) -> None:
    """Reconnect-forever loop across market windows until duration_seconds
    elapses (None = run until cancelled/Ctrl+C). Calls on_event(window, item)
    for every individual event received (book/price_change/last_trade_price/
    whatever else Polymarket sends) -- filtering and enrichment is entirely
    the caller's job.
    """
    stop_at = time.time() + duration_seconds if duration_seconds else None
    connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300)

    async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT, connector=connector) as session:
        while stop_at is None or time.time() < stop_at:
            try:
                window = await resolve_current_window(session, market_key)
            except Exception as exc:
                print(f"[{now_iso()}] failed to resolve current market: {exc!r}, retrying in 2s", flush=True)
                await asyncio.sleep(2)
                continue

            window_deadline = window["end_ts"] + 1
            deadline = min(window_deadline, stop_at) if stop_at is not None else window_deadline

            try:
                await _stream_one_window(window, on_event, deadline)
            except (websockets.exceptions.ConnectionClosed, OSError) as exc:
                print(f"[{now_iso()}] websocket dropped: {exc!r}, reconnecting", flush=True)
                await asyncio.sleep(1)

    print(f"[{now_iso()}] stopped", flush=True)
