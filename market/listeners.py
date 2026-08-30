from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

import aiohttp

from configs.market_config import MarketConfig
from market.api import REQUEST_TIMEOUT, to_decimal
from market.clob import best_ask, best_bid, get_order_book
from market.gamma import get_market_for_start, get_outcome_tokens
from market.live_feeds import LiveFeed
from market.rtds import run_rtds_connection_loop
from market.state import LiveMarketState

if TYPE_CHECKING:
    from market.market_book_hub import MarketBookHub
    from market.price_service import PriceService

logger = logging.getLogger(__name__)


class PriceUpdateSink(Protocol):
    """Anything run_chainlink_price_listener can report ticks into.

    LiveMarketState satisfies this structurally. A dedicated tracker (see
    market/price_to_beat.py::get_price_to_beat_from_rtds) also satisfies it,
    so the same listener can be reused for both the live current_price feed
    and one-off anchor-price capture around a window boundary.
    """

    def is_finished(self, current_unix: int) -> bool: ...

    def update_current_price(self, price: Decimal, timestamp_ms: int) -> None: ...


@dataclass(frozen=True, slots=True)
class ListenerConfig:
    order_book_poll_seconds: float = 1.0
    reconnect_initial_seconds: float = 2.0
    reconnect_max_seconds: float = 30.0
    # recv() has no timeout of its own, and RTDS_WS is opened with
    # ping_interval=None (see run_chainlink_price_listener), so a socket
    # that goes quiet -- e.g. a NAT/router dropping an idle connection
    # during machine idle, with no close frame -- would otherwise hang
    # forever instead of hitting the reconnect path below. We already send
    # an app-level PING every 5s (see rtds.py::send_rtds_pings), so getting
    # nothing back -- not even a PONG -- for this long means the connection
    # is dead. Used by this module's own one-shot/per-session listener,
    # which wants to fail fast; market/rtds_hub.py's shared, long-running
    # connection uses hub_recv_timeout_seconds below instead.
    recv_timeout_seconds: float = 15.0
    # RTDSHub's connection is shared by every bot subscribed to a symbol --
    # reconnecting it every time it goes recv_timeout_seconds without a
    # message would drop every one of those bots' feeds at once, mid-anchor
    # -capture, over what may just be a quiet tick period rather than an
    # actually dead socket. Kept deliberately much longer than
    # recv_timeout_seconds; a genuinely dead connection is still caught,
    # just not as eagerly.
    hub_recv_timeout_seconds: float = 60.0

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
        if self.recv_timeout_seconds <= 0:
            raise ValueError("recv_timeout_seconds must be greater than 0")
        if self.hub_recv_timeout_seconds <= 0:
            raise ValueError("hub_recv_timeout_seconds must be greater than 0")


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
        state: PriceUpdateSink,
        config: MarketConfig,
        listener_config: ListenerConfig,
) -> None:
    """One session's own standalone RTDS connection for its continuous
    current_price feed -- stops once state.is_finished() says the session
    is over. See market/rtds.py::run_rtds_connection_loop for the shared
    wire-parsing/reconnect implementation (also used by market/
    rtds_hub.py's shared-across-bots connection).
    """
    await run_rtds_connection_loop(
        config.rtds_symbol,
        reconnect_initial_seconds=listener_config.reconnect_initial_seconds,
        reconnect_max_seconds=listener_config.reconnect_max_seconds,
        recv_timeout_seconds=listener_config.recv_timeout_seconds,
        on_tick=state.update_current_price,
        should_stop=lambda: state.is_finished(int(time.time())),
        log_label="Chainlink listener",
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
    up_has_no_ask_reported = False
    down_has_no_ask_reported = False

    async with aiohttp.ClientSession(
            timeout=REQUEST_TIMEOUT,
            connector=connector,
    ) as session:
        while not state.is_finished(int(time.time())):
            try:
                if wants_up:
                    up_book = await get_order_book(session, state.up_token_id)
                    up_price = best_ask(up_book)
                    state.update_up_best_ask(
                        _optional_decimal(up_price, "up_best_ask"),
                        _book_timestamp_ms(up_book),
                    )
                    if up_price is None:
                        if not up_has_no_ask_reported:
                            logger.info(
                                "Up order book has no asks (likely trading "
                                "near 100%)"
                            )
                            up_has_no_ask_reported = True
                    else:
                        up_has_no_ask_reported = False

                if wants_down:
                    down_book = await get_order_book(session, state.down_token_id)
                    down_price = best_ask(down_book)
                    state.update_down_best_ask(
                        _optional_decimal(down_price, "down_best_ask"),
                        _book_timestamp_ms(down_book),
                    )
                    if down_price is None:
                        if not down_has_no_ask_reported:
                            logger.info(
                                "Down order book has no asks (likely trading "
                                "near 100%)"
                            )
                            down_has_no_ask_reported = True
                    else:
                        down_has_no_ask_reported = False

            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Order-book updater failed; retrying next poll")

            await asyncio.sleep(listener_config.order_book_poll_seconds)


async def run_next_market_book_listener(
        state: LiveMarketState,
        config: MarketConfig,
        listener_config: ListenerConfig,
) -> None:
    """Polls the *next* window's order book (both outcomes' best bid)
    while the current window is still running -- see LiveFeed.
    NEXT_MARKET_BOOK / strategies/nastradamus.py.

    Resolves the next window's own token IDs once via Gamma (market/
    gamma.py::get_market_for_start), independently of bot/runner.py's own
    next-window prep task -- that one exists for anchor-price boundary
    capture (see FEEDS_REQUIRING_BOUNDARY_PREP) and is never threaded into
    a currently-running session, so this listener does its own, separate
    lookup rather than depending on it.
    """
    connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300)
    async with aiohttp.ClientSession(
            timeout=REQUEST_TIMEOUT,
            connector=connector,
    ) as session:
        next_start_ts = state.market_window_end
        try:
            market, _start_ts, _server_time = await get_market_for_start(
                session, config, next_start_ts
            )
            tokens, _gamma_prices = get_outcome_tokens(market)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Next-market book listener: could not resolve next window's tokens; "
                "giving up for this session"
            )
            return

        next_slug = str(market.get("_resolved_slug") or config.slug_for_start(next_start_ts))
        up_token_id = tokens["up"]
        down_token_id = tokens["down"]
        state.update_next_market(next_slug, up_token_id, down_token_id)

        while not state.is_finished(int(time.time())):
            try:
                up_book = await get_order_book(session, up_token_id)
                down_book = await get_order_book(session, down_token_id)
                state.update_next_market_book(
                    _optional_decimal(best_bid(up_book), "next_up_best_bid"),
                    _optional_decimal(best_bid(down_book), "next_down_best_bid"),
                    _book_timestamp_ms(up_book),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Next-market book listener failed; retrying next poll")

            await asyncio.sleep(listener_config.order_book_poll_seconds)


async def run_current_price_from_hub(
        state: LiveMarketState,
        config: MarketConfig,
        price_service: "PriceService",
) -> None:
    """Continuous current_price feed, sourced from the shared RTDSHub via
    PriceService instead of this session opening its own RTDS connection
    (see market/rtds_hub.py's module docstring for why several sessions on
    the same symbol used to mean several redundant sockets). Ticks are
    pushed into state the instant the hub's shared connection receives
    them (SymbolFeed.add_watcher), matching the same immediacy
    run_chainlink_price_listener gave a session talking to its own
    connection -- this task itself just blocks until start_market_
    listeners' caller cancels it via RunningListeners.stop().
    """
    feed = await price_service.subscribe_current_price(config)
    try:
        initial = feed.latest()
        if initial is not None:
            state.update_current_price(*initial)

        def _on_tick(price: Decimal, timestamp_ms: int) -> None:
            state.update_current_price(price, timestamp_ms)

        feed.add_watcher(_on_tick)
        try:
            await asyncio.Event().wait()
        finally:
            feed.remove_watcher(_on_tick)
    finally:
        await feed.unsubscribe()


async def run_peer_market_book_from_hub(
        state: LiveMarketState,
        peer_market_key: str,
        market_book_hub: "MarketBookHub",
) -> None:
    """Continuous peer-market book feed for one declared market_key,
    sourced from the shared MarketBookHub instead of this session opening
    its own poll loop -- see market/market_book_hub.py's module docstring
    for why several sessions watching the same peer market_key used to mean
    (or would otherwise mean) several redundant poll loops. Same
    subscribe -> push-into-state -> unsubscribe-in-finally shape as
    run_current_price_from_hub above.
    """
    feed = await market_book_hub.subscribe(peer_market_key)
    try:
        initial = feed.latest()
        if initial is not None:
            state.update_peer_book(initial)

        def _on_tick(snapshot) -> None:
            state.update_peer_book(snapshot)

        feed.add_watcher(_on_tick)
        try:
            await asyncio.Event().wait()
        finally:
            feed.remove_watcher(_on_tick)
    finally:
        await feed.unsubscribe()


def start_market_listeners(
        state: LiveMarketState,
        config: MarketConfig,
        required_feeds: Iterable[LiveFeed],
        price_service: "PriceService",
        listener_config: ListenerConfig | None = None,
        market_book_hub: "MarketBookHub | None" = None,
        peer_market_keys: Iterable[str] = (),
) -> RunningListeners:
    listener_config = listener_config or ListenerConfig()
    required = frozenset(required_feeds)
    tasks: list[asyncio.Task[None]] = []

    if LiveFeed.CURRENT_PRICE in required:
        tasks.append(
            asyncio.create_task(
                run_current_price_from_hub(state, config, price_service),
                name=f"{config.key} current-price (hub)",
            )
        )

    if LiveFeed.UP_BEST_ASK in required or LiveFeed.DOWN_BEST_ASK in required:
        tasks.append(
            asyncio.create_task(
                run_order_book_updater(state, required, listener_config),
                name=f"{config.key} order-book updater",
            )
        )

    if LiveFeed.NEXT_MARKET_BOOK in required:
        tasks.append(
            asyncio.create_task(
                run_next_market_book_listener(state, config, listener_config),
                name=f"{config.key} next-market book listener",
            )
        )

    if LiveFeed.PEER_MARKET_BOOK in required and market_book_hub is not None:
        for peer_market_key in peer_market_keys:
            tasks.append(
                asyncio.create_task(
                    run_peer_market_book_from_hub(state, peer_market_key, market_book_hub),
                    name=f"{config.key} peer-market book ({peer_market_key})",
                )
            )

    return RunningListeners(tasks=tasks)
