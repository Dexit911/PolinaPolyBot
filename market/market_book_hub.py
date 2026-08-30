"""MarketBookHub: one shared, ref-counted live order-book poll per peer
market_key.

Easy idea:
    Some strategies need to watch a *different* configured market's live
    Up/Down prices, not just their own (see market/live_feeds.py::LiveFeed.
    PEER_MARKET_BOOK and strategies/chess.py). If several bots watch the
    same peer market_key (e.g. several Chess pawns all naming the same
    king), each opening its own independent REST poll loop would mean
    redundant Gamma/CLOB traffic against the same market, with no shared
    dedup -- the same problem market/rtds_hub.py::RTDSHub already solved
    for RTDS price data. MarketBookHub applies the identical recipe here:
    one polling loop per distinct market_key, ref-counted across every
    subscriber, opened on the first subscriber and closed once the last
    one unsubscribes.

    Unlike RTDSHub's connection (a continuous tick stream that doesn't
    care about window boundaries), order-book data is scoped to one window
    at a time -- the loop below tracks rollovers itself: resolve the peer
    market's *own* current window via market/gamma.py::find_current_market,
    poll both tokens' order books until that window ends, then re-resolve
    and repeat, for as long as this feed has at least one subscriber. This
    means a subscriber always sees the peer's *current* live price,
    independent of whether the peer's own timeframe lines up with the
    subscriber's.

What it should not own:
    - strategy/session decisions
    - RTDS/Chainlink price data (that's market/rtds_hub.py)
    - deciding *which* markets to watch (that's each strategy's own
      peer_market_keys, see strategies/base.py)

Constructed once per process (see bot/supervisor.py), passed down through
bot/runner.py -> bot/session/run.py -> market/listeners.py::
start_market_listeners, the same way market/rtds_hub.py::RTDSHub is
threaded down via market/price_service.py::PriceService. Strategies never
talk to this module directly.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from decimal import Decimal

import aiohttp

from configs.market_config import get_market_config
from market.api import REQUEST_TIMEOUT, to_decimal
from market.clob import best_ask, get_order_book
from market.gamma import find_current_market, get_outcome_tokens
from market.listeners import ListenerConfig
from market.state import PeerBookSnapshot

logger = logging.getLogger(__name__)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _optional_decimal(value: object, field_name: str) -> Decimal | None:
    if value is None:
        return None
    return to_decimal(value, field_name)


class PeerBookFeed:
    """One peer market_key's live book, shared by every subscriber.

    Constructed and owned by MarketBookHub -- callers only ever get one
    back from MarketBookHub.subscribe(), never construct it directly.
    """

    def __init__(self, market_key: str, hub: "MarketBookHub") -> None:
        self.market_key = market_key
        self._hub = hub
        self._latest: PeerBookSnapshot | None = None
        self._watchers: list[Callable[[PeerBookSnapshot], None]] = []
        self.subscriber_count = 0
        self.connection_task: asyncio.Task[None] | None = None

    def latest(self) -> PeerBookSnapshot | None:
        """Most recent snapshot, or None if nothing has arrived yet."""
        return self._latest

    def add_watcher(self, callback: Callable[[PeerBookSnapshot], None]) -> None:
        """Register a callback invoked synchronously, in-line with the poll
        loop, for every new snapshot -- how a session's own listener wrapper
        (market/listeners.py::run_peer_market_book_from_hub) pushes ticks
        into its LiveMarketState without polling latest() on its own timer.
        """
        self._watchers.append(callback)

    def remove_watcher(self, callback: Callable[[PeerBookSnapshot], None]) -> None:
        with contextlib.suppress(ValueError):
            self._watchers.remove(callback)

    def record_tick(self, snapshot: PeerBookSnapshot) -> None:
        """Called by the connection loop for every poll -- exposed as its
        own method (rather than folded into the poll loop) so tests can
        drive ticks directly without a real HTTP call.
        """
        self._latest = snapshot
        for watcher in self._watchers:
            watcher(snapshot)

    async def unsubscribe(self) -> None:
        await self._hub._unsubscribe(self)


async def _run_peer_market_loop(
    feed: PeerBookFeed,
    market_key: str,
    listener_config: ListenerConfig,
) -> None:
    """Re-resolve-forever loop for one peer market_key -- runs for as long
    as MarketBookHub keeps this feed's connection_task alive (i.e. until
    the last subscriber unsubscribes). Resolves the peer market's own
    current window via market/gamma.py::find_current_market (the same call
    bot/session/prepare.py::initialize_market_state makes for any bot's own
    market) and re-resolves once that window ends.
    """
    config = get_market_config(market_key)
    connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300)
    async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT, connector=connector) as session:
        while True:
            try:
                market_data, start_ts, _server_time = await find_current_market(session, config)
                tokens, _gamma_prices = get_outcome_tokens(market_data)
                window_end = start_ts + config.window_seconds
                slug = str(market_data.get("_resolved_slug") or market_data.get("slug"))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Peer market book loop: could not resolve %s's current market; retrying",
                    market_key,
                )
                await asyncio.sleep(listener_config.reconnect_initial_seconds)
                continue

            while time.time() < window_end:
                try:
                    up_book = await get_order_book(session, tokens["up"])
                    down_book = await get_order_book(session, tokens["down"])
                    feed.record_tick(
                        PeerBookSnapshot(
                            market_key=market_key,
                            market_slug=slug,
                            up_price=_optional_decimal(best_ask(up_book), "peer_up_best_ask"),
                            down_price=_optional_decimal(best_ask(down_book), "peer_down_best_ask"),
                            timestamp_ms=_now_ms(),
                        )
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "Peer market book loop for %s failed; retrying next poll", market_key
                    )

                await asyncio.sleep(listener_config.order_book_poll_seconds)


ConnectionRunner = Callable[[PeerBookFeed, str, ListenerConfig], Awaitable[None]]


class MarketBookHub:
    """One shared poll loop per market_key, ref-counted across subscribers.

    Constructed once per process (see bot/supervisor.py) and passed into
    market/listeners.py::start_market_listeners -- nothing else should hold
    a reference to it.
    """

    def __init__(
        self,
        *,
        listener_config: ListenerConfig | None = None,
        connection_runner: ConnectionRunner = _run_peer_market_loop,
    ) -> None:
        self._listener_config = listener_config or ListenerConfig()
        self._connection_runner = connection_runner
        self._feeds: dict[str, PeerBookFeed] = {}
        self._lock = asyncio.Lock()

    async def subscribe(self, market_key: str) -> PeerBookFeed:
        """Return the shared PeerBookFeed for market_key, starting its poll
        loop if this is the first subscriber. Each call must be paired with
        exactly one PeerBookFeed.unsubscribe() from the caller.
        """
        async with self._lock:
            feed = self._feeds.get(market_key)
            if feed is None:
                feed = PeerBookFeed(market_key, self)
                feed.connection_task = asyncio.create_task(
                    self._connection_runner(feed, market_key, self._listener_config),
                    name=f"market-book-hub:{market_key}",
                )
                self._feeds[market_key] = feed
            feed.subscriber_count += 1
            return feed

    async def _unsubscribe(self, feed: PeerBookFeed) -> None:
        task: asyncio.Task[None] | None = None
        async with self._lock:
            feed.subscriber_count -= 1
            if feed.subscriber_count <= 0:
                task = feed.connection_task
                feed.connection_task = None
                if self._feeds.get(feed.market_key) is feed:
                    del self._feeds[feed.market_key]

        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def stop(self) -> None:
        """Shut down every open poll loop -- process exit only."""
        async with self._lock:
            feeds = list(self._feeds.values())
            self._feeds.clear()

        for feed in feeds:
            if feed.connection_task is not None:
                feed.connection_task.cancel()
        for feed in feeds:
            if feed.connection_task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await feed.connection_task
