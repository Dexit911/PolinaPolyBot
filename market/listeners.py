import asyncio
import contextlib
import json
import time
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import aiohttp
import websockets

from configs.markets import MarketConfig
from market.api import REQUEST_TIMEOUT, RTDS_WS, to_decimal
from market.clob import best_ask, get_order_book
from market.live_feeds import LiveFeed
from market.rtds import select_price_from_payload, send_rtds_pings
from market.state import LiveMarketState


@dataclass(frozen=True, slots=True)
class ListenerConfig:
    order_book_poll_seconds: float = 1.0
    reconnect_initial_seconds: float = 2.0
    reconnect_max_seconds: float = 30.0

    def __post_init__(self) -> None:
        if self.order_book_poll_seconds <= 0:
            raise ValueError("order_book_poll_seconds must be greater than 0")
        if self.reconnect_initial_seconds <= 0:
            raise ValueError("reconnect_initial_seconds must be greater than 0")
        if self.reconnect_max_seconds < self.reconnect_initial_seconds:
            raise ValueError(
                "reconnect_max_seconds must be greater than or equal to "
                "reconnect_initial_seconds"
            )


@dataclass(slots=True)
class RunningListeners:
    tasks: list[asyncio.Task[None]]

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()

        for task in self.tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _book_timestamp_ms(book: dict[str, Any]) -> int:
    value = book.get("timestamp")
    if value is None or str(value).strip() == "":
        return _now_ms()
    return int(value)


def _optional_decimal(value: object, field_name: str) -> Decimal | None:
    if value is None:
        return None
    return to_decimal(value, field_name)


async def run_chainlink_price_listener(
        state: LiveMarketState,
        config: MarketConfig,
        listener_config: ListenerConfig,
) -> None:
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
    reconnect_seconds = listener_config.reconnect_initial_seconds
    printed_first_price = False

    while not state.is_finished(int(time.time())):
        try:
            print(f"Connecting Chainlink listener for {config.rtds_symbol}")
            async with websockets.connect(
                    RTDS_WS,
                    open_timeout=10,
                    close_timeout=3,
                    ping_interval=None,
                    max_size=2_000_000,
            ) as websocket:
                print(f"Chainlink listener connected for {config.rtds_symbol}")
                await websocket.send(json.dumps(subscription))
                ping_task = asyncio.create_task(send_rtds_pings(websocket))
                reconnect_seconds = listener_config.reconnect_initial_seconds

                try:
                    while not state.is_finished(int(time.time())):
                        raw_message = await websocket.recv()
                        if isinstance(raw_message, bytes):
                            raw_message = raw_message.decode(
                                "utf-8",
                                errors="replace",
                            )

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

                            selected = select_price_from_payload(payload, _now_ms())
                            if selected is None:
                                continue

                            value, source_timestamp_ms = selected
                            state.update_current_price(
                                to_decimal(value, "current_price"),
                                source_timestamp_ms,
                            )
                            if not printed_first_price:
                                print(
                                    "Chainlink listener received first price "
                                    f"for {config.rtds_symbol}: {value}"
                                )
                                printed_first_price = True
                finally:
                    ping_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await ping_task

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(
                "Chainlink listener disconnected; "
                f"retrying in {reconnect_seconds:.1f}s: {exc}"
            )
            await asyncio.sleep(reconnect_seconds)
            reconnect_seconds = min(
                reconnect_seconds * 2,
                listener_config.reconnect_max_seconds,
            )


async def run_order_book_updater(
        state: LiveMarketState,
        required_feeds: frozenset[LiveFeed],
        listener_config: ListenerConfig,
) -> None:
    wants_up = LiveFeed.UP_BEST_ASK in required_feeds
    wants_down = LiveFeed.DOWN_BEST_ASK in required_feeds
    if not wants_up and not wants_down:
        return

    connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300)

    async with aiohttp.ClientSession(
            timeout=REQUEST_TIMEOUT,
            connector=connector,
    ) as session:
        while not state.is_finished(int(time.time())):
            try:
                if wants_up:
                    up_book = await get_order_book(session, state.up_token_id)
                    state.update_up_best_ask(
                        _optional_decimal(best_ask(up_book), "up_best_ask"),
                        _book_timestamp_ms(up_book),
                    )

                if wants_down:
                    down_book = await get_order_book(session, state.down_token_id)
                    state.update_down_best_ask(
                        _optional_decimal(best_ask(down_book), "down_best_ask"),
                        _book_timestamp_ms(down_book),
                    )

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"Order-book updater failed; retrying next poll: {exc}")

            await asyncio.sleep(listener_config.order_book_poll_seconds)


def start_market_listeners(
        state: LiveMarketState,
        config: MarketConfig,
        required_feeds: Iterable[LiveFeed],
        listener_config: ListenerConfig | None = None,
) -> RunningListeners:
    listener_config = listener_config or ListenerConfig()
    required = frozenset(required_feeds)
    tasks: list[asyncio.Task[None]] = []

    if LiveFeed.CURRENT_PRICE in required:
        tasks.append(
            asyncio.create_task(
                run_chainlink_price_listener(state, config, listener_config),
                name=f"{config.key} Chainlink price listener",
            )
        )

    if LiveFeed.UP_BEST_ASK in required or LiveFeed.DOWN_BEST_ASK in required:
        tasks.append(
            asyncio.create_task(
                run_order_book_updater(state, required, listener_config),
                name=f"{config.key} order-book updater",
            )
        )

    return RunningListeners(tasks=tasks)
