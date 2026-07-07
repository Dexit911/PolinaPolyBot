"""Compatibility and debug snapshot helpers.

Easy idea:
    The app should not use this file as the main market engine anymore.
    Real ownership now lives in smaller files:

    - market/api.py for shared API plumbing
    - market/clob.py for order books
    - market/gamma.py for slug/token discovery
    - market/price_to_beat.py for the anchor price
    - market/rtds.py for websocket price helpers
    - bot/session.py for creating LiveMarketState once per slug

Why keep this file:
    It is still useful for one-shot debug snapshots and old imports while the
    project is being refactored.
"""

import asyncio
import contextlib
import json
import time
from typing import Any

import aiohttp

from configs.markets import DEFAULT_MARKET_KEY, MarketConfig, get_market_config
from market.api import REQUEST_TIMEOUT, json_ready, to_decimal, utc_iso_from_seconds
from market.clob import best_ask, best_bid, get_order_book
from market.gamma import find_current_market, get_outcome_tokens
from market.price_to_beat import get_price_to_beat
from market.rtds import get_chainlink_price_near_start
from bot.session import initialize_market_state
from .state import LiveMarketState


async def fetch_market_snapshot(
    market: str | MarketConfig = DEFAULT_MARKET_KEY,
) -> dict[str, Any]:
    """Fetch a full one-shot snapshot for debugging.

    The main bot loop should prefer initialize_market_state() plus listeners.
    This function intentionally opens short-lived live-data requests, so it is
    not the scalable runtime path.
    """
    config = get_market_config(market)
    program_started_ns = time.time_ns()
    program_started_ms = program_started_ns // 1_000_000
    connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300)

    async with aiohttp.ClientSession(
        timeout=REQUEST_TIMEOUT,
        connector=connector,
    ) as session:
        chainlink_task = asyncio.create_task(
            get_chainlink_price_near_start(program_started_ms, config),
            name=f"{config.key} Chainlink RTDS current price",
        )

        try:
            market_data, market_start_ts, server_time = await find_current_market(
                session,
                config,
            )
            tokens, gamma_prices = get_outcome_tokens(market_data)

            up_book_task = asyncio.create_task(
                get_order_book(session, tokens["up"]), name="Up order book"
            )
            down_book_task = asyncio.create_task(
                get_order_book(session, tokens["down"]), name="Down order book"
            )

            ptb_task = asyncio.create_task(
                get_price_to_beat(session, market_start_ts, config),
                name="Price to beat",
            )

            up_book, down_book, ptb, chainlink = await asyncio.gather(
                up_book_task,
                down_book_task,
                ptb_task,
                chainlink_task,
            )
        except Exception:
            chainlink_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await chainlink_task
            raise

    finished_ns = time.time_ns()
    return {
        "market_key": config.key,
        "program_started_unix_ms": program_started_ms,
        "program_started_utc": utc_iso_from_seconds(program_started_ms / 1000),
        "snapshot_completed_unix_ms": finished_ns // 1_000_000,
        "snapshot_duration_ms": round((finished_ns - program_started_ns) / 1_000_000, 3),
        "polymarket_server_time_unix": server_time,
        "market_slug": market_data.get("_resolved_slug") or market_data.get("slug"),
        "market_window_start_unix": market_start_ts,
        "market_window_start_utc": utc_iso_from_seconds(market_start_ts),
        "market_window_end_unix": market_start_ts + config.window_seconds,
        "market_window_end_utc": utc_iso_from_seconds(
            market_start_ts + config.window_seconds
        ),
        "price_to_beat": ptb["price_to_beat"],
        "current_price": chainlink["current_price"],
        "current_price_source_timestamp_ms": chainlink["source_timestamp_ms"],
        "current_price_source_timestamp_utc": chainlink["source_timestamp_utc"],
        "current_price_offset_from_program_start_ms": chainlink[
            "offset_from_program_start_ms"
        ],
        "up_price": best_ask(up_book),
        "down_price": best_ask(down_book),
        "up_best_bid": best_bid(up_book),
        "down_best_bid": best_bid(down_book),
        "up_book_timestamp": up_book.get("timestamp"),
        "down_book_timestamp": down_book.get("timestamp"),
        "up_token_id": tokens["up"],
        "down_token_id": tokens["down"],
        "gamma_up_outcome_price": gamma_prices["up"],
        "gamma_down_outcome_price": gamma_prices["down"],
    }


async def fetch_initial_market_state(
    market: str | MarketConfig = DEFAULT_MARKET_KEY,
) -> LiveMarketState:
    """Compatibility helper that returns a state with one-shot live values filled."""
    raw = await fetch_market_snapshot(market)
    return LiveMarketState(
        market_slug=str(raw["market_slug"]),
        price_to_beat=to_decimal(
            raw["price_to_beat"],
            "price_to_beat",
        ),
        market_window_start=int(raw["market_window_start_unix"]),
        market_window_end=int(raw["market_window_end_unix"]),
        up_token_id=str(raw["up_token_id"]),
        down_token_id=str(raw["down_token_id"]),
        current_price=to_decimal(
            raw["current_price"],
            "current_price",
        ),
        up_best_ask=to_decimal(
            raw["up_price"],
            "up_price",
        ),
        down_best_ask=to_decimal(
            raw["down_price"],
            "down_price",
        ),
        current_price_timestamp_ms=int(raw["current_price_source_timestamp_ms"]),
        up_price_timestamp_ms=int(raw["up_book_timestamp"]),
        down_price_timestamp_ms=int(raw["down_book_timestamp"]),
    )


async def main() -> None:
    market_state = await fetch_initial_market_state(DEFAULT_MARKET_KEY)
    print(json.dumps(json_ready(market_state), indent=2))


if __name__ == "__main__":
    asyncio.run(main())
