"""RTDSHub: one shared, deduplicated RTDS websocket connection per symbol.

Easy idea:
    Every bot session that needs Chainlink prices used to open its own RTDS
    socket: one long-running connection per session for the continuous
    current_price feed (market/listeners.py::run_chainlink_price_listener),
    plus a second, separate one-shot connection for each window's anchor
    price capture (market/price_to_beat.py::get_price_to_beat_from_rtds).
    With several bots trading the same underlying symbol at different
    timeframes (e.g. btc-5m and btc-15m both watching Chainlink BTC), that's
    several redundant sockets against the same feed, each with its own
    reconnect logic and no shared rate-limit/staleness control.

    RTDSHub keeps exactly one connection open per distinct rtds_symbol,
    shared by every subscriber -- continuous current_price listeners and
    one-shot anchor-price boundary captures alike -- ref-counted so the
    connection opens on the first subscriber and closes once the last one
    unsubscribes. market/price_service.py is the only intended caller;
    bots/strategies never talk to this module directly.

What it should not own:
    - strategy/session decisions
    - order-book polling (that's REST, per-token-id, not RTDS -- see
      market/listeners.py::run_order_book_updater)
    - market slug/metadata discovery (Gamma, untouched)

Wire parsing/reconnect is not reinvented here -- _run_symbol_connection
below is a thin wrapper around market/rtds.py::run_rtds_connection_loop,
the same shared implementation market/listeners.py::
run_chainlink_price_listener wraps, just reporting ticks into a shared
SymbolFeed instead of one session's own LiveMarketState.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal

from configs.market_config import MarketConfig
from market.listeners import ListenerConfig
from market.rtds import run_rtds_connection_loop

logger = logging.getLogger(__name__)

# How far back SymbolFeed.record_tick() keeps ticks in its rolling buffer.
# Exists so a wait_for_price_near() call that starts *after* the tick that
# was actually closest to its target already arrived (e.g. joining a
# connection another bot's continuous current_price subscription already
# has warm, or simple scheduling jitter around a window boundary) can still
# see it, instead of only ever considering ticks that happen to arrive
# after the waiter itself started watching.
DEFAULT_BUFFER_WINDOW_MS = 30_000


class AnchorUnavailableError(RuntimeError):
    """Raised by SymbolFeed.wait_for_price_near() when no tick -- buffered
    or live -- was observed near target_ms at all."""


class _ClosestTickTracker:
    """Keeps whichever tick lands closest to target_ms while it's active --
    same idea as market/price_to_beat.py::_ClosestPriceTracker, kept as its
    own small helper here since SymbolFeed can serve several concurrent
    wait_for_price_near() callers (e.g. this window's current session plus
    the next window's background prep), each tracking its own target.
    """

    __slots__ = ("target_ms", "best", "considered_count", "epsilon_ms", "close_enough")

    def __init__(self, target_ms: int, epsilon_ms: int | None = None) -> None:
        self.target_ms = target_ms
        self.best: tuple[Decimal, int] | None = None
        self.considered_count = 0
        # When set, close_enough fires as soon as the current best lands
        # within epsilon_ms of target_ms -- lets wait_for_price_near()
        # below stop waiting the instant a good-enough tick is in hand,
        # instead of always sleeping out the full grace_seconds. None (the
        # default) never fires it, preserving the original always-wait
        # behavior every existing caller/test relies on.
        self.epsilon_ms = epsilon_ms
        self.close_enough = asyncio.Event()

    def consider(self, price: Decimal, timestamp_ms: int) -> None:
        self.considered_count += 1
        if self.best is None or abs(timestamp_ms - self.target_ms) < abs(
            self.best[1] - self.target_ms
        ):
            self.best = (price, timestamp_ms)
        if (
            self.epsilon_ms is not None
            and self.best is not None
            and abs(self.best[1] - self.target_ms) <= self.epsilon_ms
        ):
            self.close_enough.set()


@dataclass(frozen=True, slots=True)
class AnchorCapture:
    """What SymbolFeed.wait_for_price_near() actually found, plus enough
    metadata for the caller (market/price_service.py::PriceService) to log
    whether the anchor came from a tick that was already buffered before
    the wait started or one that arrived live during it, and how many
    candidate ticks it had to choose from either way.
    """

    price: Decimal
    timestamp_ms: int
    source: str  # "hub_buffer" or "hub_live"
    offset_ms: int
    ticks_seen_during_wait: int
    buffer_size_at_start: int


class SymbolFeed:
    """One symbol's live tick stream, shared by every subscriber.

    Constructed and owned by RTDSHub -- callers only ever get one back from
    RTDSHub.subscribe(), never construct it directly.
    """

    def __init__(
        self,
        rtds_symbol: str,
        hub: "RTDSHub",
        buffer_window_ms: int = DEFAULT_BUFFER_WINDOW_MS,
    ) -> None:
        self.rtds_symbol = rtds_symbol
        self._hub = hub
        self._latest: tuple[Decimal, int] | None = None
        self._buffer: deque[tuple[Decimal, int]] = deque()
        self._buffer_window_ms = buffer_window_ms
        self._trackers: list[_ClosestTickTracker] = []
        self._watchers: list[Callable[[Decimal, int], None]] = []
        self.subscriber_count = 0
        self.connection_task: asyncio.Task[None] | None = None

    def latest(self) -> tuple[Decimal, int] | None:
        """Most recent (price, timestamp_ms) tick, or None if nothing has
        arrived yet."""
        return self._latest

    @property
    def buffer_size(self) -> int:
        """How many recent ticks are currently held in the rolling buffer
        -- logged alongside every anchor attempt so a thin buffer (e.g.
        right after this feed's connection was just opened) is visible as
        a plausible reason an anchor came from a live tick instead of one
        already buffered.
        """
        return len(self._buffer)

    def add_watcher(self, callback: Callable[[Decimal, int], None]) -> None:
        """Register a callback invoked synchronously, in-line with the
        connection loop, for every tick from now on -- how a continuous
        subscriber (market/listeners.py's current_price feed) gets the
        same instant-push behavior a dedicated per-session connection used
        to give it, without polling this feed's latest() on a timer.
        """
        self._watchers.append(callback)

    def remove_watcher(self, callback: Callable[[Decimal, int], None]) -> None:
        with contextlib.suppress(ValueError):
            self._watchers.remove(callback)

    def record_tick(self, price: Decimal, timestamp_ms: int) -> None:
        """Called by the connection loop for every tick that arrives --
        exposed as its own method (rather than folded into the recv loop)
        so tests can drive ticks directly without a real socket.
        """
        self._latest = (price, timestamp_ms)
        self._buffer.append((price, timestamp_ms))
        cutoff = timestamp_ms - self._buffer_window_ms
        while self._buffer and self._buffer[0][1] < cutoff:
            self._buffer.popleft()
        for tracker in self._trackers:
            tracker.consider(price, timestamp_ms)
        for watcher in self._watchers:
            watcher(price, timestamp_ms)

    async def wait_for_price_near(
        self,
        target_ms: int,
        grace_seconds: int = 3,
        early_exit_epsilon_ms: int | None = None,
    ) -> AnchorCapture:
        """Wait until target_ms + grace_seconds (wall clock), then return
        whichever tick -- buffered before this call started, or observed
        live during it -- landed closest to target_ms, before or after it.

        Ticks already sitting in the rolling buffer when this is called
        are considered first (a waiter joining an already-warm connection,
        e.g. another bot's continuous current_price subscription for the
        same symbol, must not ignore a tick that arrived just before it
        started watching), then live ticks are tracked the same way the
        old latest-only implementation did until the grace deadline.

        early_exit_epsilon_ms, when given, lets this return as soon as the
        closest tick seen so far (buffered or live) lands within that many
        ms of target_ms, instead of always sleeping out the full
        grace_seconds -- such a tick is already about as good an anchor as
        waiting longer could produce. None (the default) preserves the
        original always-wait-the-full-window behavior.

        Raises AnchorUnavailableError if nothing -- buffered or live --
        was ever near target_ms at all.
        """
        tracker = _ClosestTickTracker(target_ms, epsilon_ms=early_exit_epsilon_ms)
        buffer_snapshot = list(self._buffer)
        for price, timestamp_ms in buffer_snapshot:
            tracker.consider(price, timestamp_ms)
        seeded_best = tracker.best
        buffer_size_at_start = len(buffer_snapshot)

        self._trackers.append(tracker)
        try:
            stop_at = (target_ms / 1000) + grace_seconds
            remaining = stop_at - time.time()
            if remaining > 0 and not tracker.close_enough.is_set():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        tracker.close_enough.wait(), timeout=remaining
                    )
        finally:
            self._trackers.remove(tracker)

        if tracker.best is None:
            raise AnchorUnavailableError(
                f"No RTDS tick observed near target for {self.rtds_symbol}"
            )

        price, timestamp_ms = tracker.best
        source = "hub_buffer" if tracker.best == seeded_best else "hub_live"
        ticks_seen_during_wait = tracker.considered_count - buffer_size_at_start
        return AnchorCapture(
            price=price,
            timestamp_ms=timestamp_ms,
            source=source,
            offset_ms=timestamp_ms - target_ms,
            ticks_seen_during_wait=ticks_seen_during_wait,
            buffer_size_at_start=buffer_size_at_start,
        )

    async def unsubscribe(self) -> None:
        await self._hub._unsubscribe(self)


async def _run_symbol_connection(
    feed: SymbolFeed,
    config: MarketConfig,
    listener_config: ListenerConfig,
) -> None:
    """Reconnect-forever loop for one symbol's shared connection -- runs
    for as long as RTDSHub keeps this feed's connection_task alive (i.e.
    until the last subscriber unsubscribes), unlike market/listeners.py::
    run_chainlink_price_listener, which stops once its one session ends.
    Both share their actual wire-parsing/reconnect implementation -- see
    market/rtds.py::run_rtds_connection_loop.

    Uses listener_config.hub_recv_timeout_seconds, not recv_timeout_seconds
    -- a single, long-running, shared connection reconnecting every time it
    goes 15s without a message (recv_timeout_seconds's default, tuned for a
    one-shot per-session listener that wants to fail fast) is much more
    disruptive here: every bot subscribed to this symbol loses its feed at
    once, mid-anchor-capture, for what may just be a quiet tick period.
    """
    await run_rtds_connection_loop(
        config.rtds_symbol,
        reconnect_initial_seconds=listener_config.reconnect_initial_seconds,
        reconnect_max_seconds=listener_config.reconnect_max_seconds,
        recv_timeout_seconds=listener_config.hub_recv_timeout_seconds,
        on_tick=feed.record_tick,
        log_label="RTDSHub",
    )


ConnectionRunner = Callable[[SymbolFeed, MarketConfig, ListenerConfig], Awaitable[None]]


class RTDSHub:
    """One shared connection per rtds_symbol, ref-counted across
    subscribers. Constructed once per process (see bot/supervisor.py) and
    passed into market/price_service.py::PriceService -- nothing else
    should hold a reference to it.
    """

    def __init__(
        self,
        *,
        listener_config: ListenerConfig | None = None,
        connection_runner: ConnectionRunner = _run_symbol_connection,
    ) -> None:
        self._listener_config = listener_config or ListenerConfig()
        self._connection_runner = connection_runner
        self._feeds: dict[str, SymbolFeed] = {}
        self._lock = asyncio.Lock()

    async def subscribe(self, config: MarketConfig) -> SymbolFeed:
        """Return the shared SymbolFeed for config.rtds_symbol, starting
        its connection if this is the first subscriber. Each call must be
        paired with exactly one SymbolFeed.unsubscribe() from the caller.
        """
        async with self._lock:
            feed = self._feeds.get(config.rtds_symbol)
            if feed is None:
                feed = SymbolFeed(config.rtds_symbol, self)
                feed.connection_task = asyncio.create_task(
                    self._connection_runner(feed, config, self._listener_config),
                    name=f"rtds-hub:{config.rtds_symbol}",
                )
                self._feeds[config.rtds_symbol] = feed
            feed.subscriber_count += 1
            return feed

    async def _unsubscribe(self, feed: SymbolFeed) -> None:
        task: asyncio.Task[None] | None = None
        async with self._lock:
            feed.subscriber_count -= 1
            if feed.subscriber_count <= 0:
                task = feed.connection_task
                feed.connection_task = None
                if self._feeds.get(feed.rtds_symbol) is feed:
                    del self._feeds[feed.rtds_symbol]

        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def stop(self) -> None:
        """Shut down every open connection -- process exit only."""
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
