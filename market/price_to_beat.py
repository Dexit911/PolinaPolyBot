"""Price-to-beat fetching and validation.

Easy idea:
    Price to beat is the fixed anchor price for the current market window.
    Your strategy compares live BTC/ETH price against this value.

Why this file matters:
    If price_to_beat comes from the wrong window, the whole strategy can make
    bad decisions. This file should become the safety gate for that.

Current contents:
    get_price_to_beat() has been moved out of market/fetcher.py. Other modules
    should import price-to-beat fetching from here.

Later safety step:
    Return more than just the price:
        - price_to_beat
        - raw API response
        - source timestamp/window if available
        - verified true/false
"""

import asyncio
import contextlib
import time
from decimal import Decimal
from typing import Any

import aiohttp

from configs.market_config import MarketConfig
from market.api import CRYPTO_PRICE_API, api_iso_from_seconds, request_json
from market.listeners import ListenerConfig, run_chainlink_price_listener


async def get_price_to_beat(
    session: aiohttp.ClientSession,
    market_start_ts: int,
    config: MarketConfig,
    *,
    retry_attempts: int = 5,
    retry_seconds: float = 1.0,
) -> dict[str, Any]:
    """Fetch the fixed anchor price for one market window.

    Right at a window's own boundary this endpoint can briefly answer for
    the new candle before it's actually computed one --
    `{"openPrice": None, "completed": False, "incomplete": True, ...}` --
    which self-resolves within a second or two. Retried in place a few
    times for that specific shape so a lost race here doesn't have to
    fall all the way back to bot/runner.py's much coarser whole-session
    retry (which also re-does market lookup from scratch). A response
    that's missing openPrice for any other reason still raises immediately
    on the first attempt.
    """
    start_iso = api_iso_from_seconds(market_start_ts)
    end_iso = api_iso_from_seconds(market_start_ts + config.window_seconds)

    data: dict[str, Any] = {}
    for attempt in range(retry_attempts):
        data = await request_json(
            session,
            "GET",
            CRYPTO_PRICE_API,
            params={
                "symbol": config.symbol,
                "eventStartTime": start_iso,
                "variant": config.price_variant,
                "endDate": end_iso,
            },
            headers={
                "Accept": "application/json",
                "Referer": "https://polymarket.com/",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/142 Safari/537.36",
            },
        )

        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected price-to-beat response: {data!r}")

        open_price = data.get("openPrice")
        if open_price is not None:
            return {"price_to_beat": float(open_price), "raw": data}

        if not data.get("incomplete") or attempt == retry_attempts - 1:
            break
        await asyncio.sleep(retry_seconds)

    raise RuntimeError(f"Price-to-beat response has no openPrice: {data!r}")


class _ClosestPriceTracker:
    """Keeps whichever observed tick lands closest to a target timestamp.

    Chainlink ticks arrive asynchronously, not phase-locked to window
    boundaries, so "the value at the exact boundary instant" is almost
    always the last tick *before* it unless a post-boundary tick is also
    given a chance to arrive and be compared. This tracker keeps the single
    closest tick seen on either side of target_ms, not just the latest one.
    """

    def __init__(self, target_ms: int, stop_at_unix: int) -> None:
        self._target_ms = target_ms
        self._stop_at_unix = stop_at_unix
        self.best_price: Decimal | None = None
        self.best_timestamp_ms: int | None = None
        self._best_distance_ms: int | None = None

    def is_finished(self, current_unix: int) -> bool:
        return current_unix >= self._stop_at_unix

    def update_current_price(self, price: Decimal, timestamp_ms: int) -> None:
        distance_ms = abs(timestamp_ms - self._target_ms)
        if self._best_distance_ms is None or distance_ms < self._best_distance_ms:
            self.best_price = price
            self.best_timestamp_ms = timestamp_ms
            self._best_distance_ms = distance_ms


async def get_price_to_beat_from_rtds(
    config: MarketConfig,
    listener_config: ListenerConfig,
    target_start_ts: int,
    grace_seconds: int = 3,
) -> tuple[Decimal, int]:
    """Capture the anchor price for a window boundary from the live Chainlink
    feed instead of the REST endpoint.

    The REST price-to-beat value is unreliable right at the start of a
    window for some timeframes (e.g. 5m). This reuses the same long-running
    listener the live session uses for current_price, started slightly
    before target_start_ts so the socket/subscription is already warm, and
    kept running a few seconds past target_start_ts (grace_seconds) so a
    post-boundary tick gets a chance to arrive too. Whichever single tick
    lands closest to target_start_ts -- before or after it -- is returned.
    """
    tracker = _ClosestPriceTracker(
        target_ms=target_start_ts * 1000,
        stop_at_unix=target_start_ts + grace_seconds,
    )

    listener_task = asyncio.create_task(
        run_chainlink_price_listener(tracker, config, listener_config),
        name=f"{config.key} pre-window anchor capture",
    )

    try:
        remaining = (target_start_ts + grace_seconds) - int(time.time())
        if remaining > 0:
            await asyncio.sleep(remaining)
    finally:
        listener_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listener_task

    if tracker.best_price is None or tracker.best_timestamp_ms is None:
        raise RuntimeError(
            f"Could not capture an anchor price for {config.key} at window "
            f"start {target_start_ts}"
        )

    return tracker.best_price, tracker.best_timestamp_ms
