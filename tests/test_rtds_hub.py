"""Tests for market/rtds_hub.py's SymbolFeed/RTDSHub logic.

No real network -- RTDSHub is given a fake connection_runner (a coroutine
that just sleeps until cancelled, recording that it started) so these
tests exercise the ref-counting/dedup logic itself, not the websocket wire
loop (which reuses market/rtds.py's already-covered parsing helpers, see
_run_symbol_connection's docstring). Same async_test-over-asyncio.run
pattern as tests/test_trading_slot.py.
"""

from __future__ import annotations

import asyncio
import functools
import time
from decimal import Decimal

import pytest

from market.rtds_hub import (
    AnchorUnavailableError,
    RTDSHub,
    SymbolFeed,
    _ClosestTickTracker,
)


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class _FakeConfig:
    def __init__(self, rtds_symbol: str) -> None:
        self.rtds_symbol = rtds_symbol


async def _never_ending_runner(feed, config, listener_config) -> None:
    try:
        await asyncio.sleep(999)
    except asyncio.CancelledError:
        raise


# ---------------------------------------------------------- _ClosestTickTracker


def test_closest_tick_tracker_keeps_nearest():
    tracker = _ClosestTickTracker(target_ms=1000)
    tracker.consider(Decimal("100"), 500)
    tracker.consider(Decimal("101"), 950)
    tracker.consider(Decimal("102"), 2000)
    assert tracker.best == (Decimal("101"), 950)


def test_closest_tick_tracker_starts_with_no_best():
    tracker = _ClosestTickTracker(target_ms=1000)
    assert tracker.best is None


# ---------------------------------------------------------------- SymbolFeed


def test_latest_starts_none_then_reflects_most_recent_tick():
    feed = SymbolFeed("btcusd", hub=None)
    assert feed.latest() is None

    feed.record_tick(Decimal("100"), 111)
    feed.record_tick(Decimal("101"), 222)

    assert feed.latest() == (Decimal("101"), 222)


def test_watchers_are_notified_synchronously_on_every_tick():
    feed = SymbolFeed("btcusd", hub=None)
    seen: list[tuple[Decimal, int]] = []

    feed.add_watcher(lambda price, ts: seen.append((price, ts)))
    feed.record_tick(Decimal("100"), 111)
    feed.record_tick(Decimal("101"), 222)

    assert seen == [(Decimal("100"), 111), (Decimal("101"), 222)]


def test_removed_watcher_stops_receiving_ticks():
    feed = SymbolFeed("btcusd", hub=None)
    seen: list[tuple[Decimal, int]] = []
    callback = lambda price, ts: seen.append((price, ts))

    feed.add_watcher(callback)
    feed.record_tick(Decimal("100"), 111)
    feed.remove_watcher(callback)
    feed.record_tick(Decimal("101"), 222)

    assert seen == [(Decimal("100"), 111)]


def test_removing_an_unknown_watcher_is_a_no_op():
    feed = SymbolFeed("btcusd", hub=None)
    feed.remove_watcher(lambda price, ts: None)


@async_test
async def test_wait_for_price_near_returns_closest_tick_observed_in_window():
    feed = SymbolFeed("btcusd", hub=None)
    target_ms = int(time.time() * 1000) + 100

    async def _feed_ticks() -> None:
        await asyncio.sleep(0.01)
        feed.record_tick(Decimal("100"), target_ms - 500)
        await asyncio.sleep(0.01)
        feed.record_tick(Decimal("101"), target_ms + 20)
        await asyncio.sleep(0.01)
        feed.record_tick(Decimal("102"), target_ms + 900)

    capture, _ = await asyncio.gather(
        feed.wait_for_price_near(target_ms, grace_seconds=0),
        _feed_ticks(),
    )

    assert (capture.price, capture.timestamp_ms) == (Decimal("101"), target_ms + 20)
    assert capture.source == "hub_live"
    assert capture.offset_ms == 20
    assert capture.buffer_size_at_start == 0
    assert capture.ticks_seen_during_wait == 3


@async_test
async def test_wait_for_price_near_raises_when_nothing_arrives():
    feed = SymbolFeed("btcusd", hub=None)
    target_ms = int(time.time() * 1000)

    with pytest.raises(AnchorUnavailableError):
        await feed.wait_for_price_near(target_ms, grace_seconds=0)


@async_test
async def test_wait_for_price_near_uses_a_tick_buffered_before_it_started():
    """A tick that arrived before wait_for_price_near() was even called --
    e.g. this feed's connection was already warm from another bot's
    continuous current_price subscription -- must still be found via the
    rolling buffer, not just ticks observed live from here on.
    """
    feed = SymbolFeed("btcusd", hub=None)
    target_ms = int(time.time() * 1000)

    feed.record_tick(Decimal("100"), target_ms - 400)

    capture = await feed.wait_for_price_near(target_ms, grace_seconds=0)

    assert capture.price == Decimal("100")
    assert capture.timestamp_ms == target_ms - 400
    assert capture.source == "hub_buffer"
    assert capture.buffer_size_at_start == 1
    assert capture.ticks_seen_during_wait == 0


@async_test
async def test_wait_for_price_near_uses_a_live_tick_when_buffer_is_empty():
    feed = SymbolFeed("btcusd", hub=None)
    target_ms = int(time.time() * 1000) + 100

    async def _feed_ticks() -> None:
        await asyncio.sleep(0.01)
        feed.record_tick(Decimal("105"), target_ms + 10)

    capture, _ = await asyncio.gather(
        feed.wait_for_price_near(target_ms, grace_seconds=0),
        _feed_ticks(),
    )

    assert capture.price == Decimal("105")
    assert capture.source == "hub_live"
    assert capture.buffer_size_at_start == 0
    assert capture.ticks_seen_during_wait == 1


@async_test
async def test_wait_for_price_near_prefers_closer_live_tick_over_buffered_one():
    """Buffered tick at target-900ms, live tick at target+200ms -> the live
    tick is closer and must win, even though the buffered tick was seeded
    first."""
    feed = SymbolFeed("btcusd", hub=None)
    target_ms = int(time.time() * 1000) + 100

    feed.record_tick(Decimal("100"), target_ms - 900)

    async def _feed_ticks() -> None:
        await asyncio.sleep(0.01)
        feed.record_tick(Decimal("101"), target_ms + 200)

    capture, _ = await asyncio.gather(
        feed.wait_for_price_near(target_ms, grace_seconds=0),
        _feed_ticks(),
    )

    assert capture.price == Decimal("101")
    assert capture.timestamp_ms == target_ms + 200
    assert capture.source == "hub_live"


@async_test
async def test_multiple_waiters_share_the_same_buffered_and_live_ticks():
    """Two concurrent wait_for_price_near() calls on the same feed (e.g.
    this window's session plus the next window's background prep) must
    each see the same buffered tick and the same live ticks -- the feed is
    shared, not consumed by whichever waiter reads it first.
    """
    feed = SymbolFeed("btcusd", hub=None)
    target_ms = int(time.time() * 1000)

    feed.record_tick(Decimal("100"), target_ms - 300)

    capture_a, capture_b = await asyncio.gather(
        feed.wait_for_price_near(target_ms, grace_seconds=0),
        feed.wait_for_price_near(target_ms, grace_seconds=0),
    )

    assert (capture_a.price, capture_a.timestamp_ms) == (Decimal("100"), target_ms - 300)
    assert (capture_b.price, capture_b.timestamp_ms) == (Decimal("100"), target_ms - 300)
    assert capture_a.source == capture_b.source == "hub_buffer"


def test_record_tick_prunes_ticks_older_than_the_buffer_window():
    feed = SymbolFeed("btcusd", hub=None, buffer_window_ms=1_000)

    feed.record_tick(Decimal("100"), 0)
    feed.record_tick(Decimal("101"), 500)
    assert feed.buffer_size == 2

    feed.record_tick(Decimal("102"), 1_500)

    assert feed.buffer_size == 2
    assert [ts for _, ts in feed._buffer] == [500, 1_500]


# ------------------------------------------------------------------- RTDSHub


@async_test
async def test_subscribe_starts_exactly_one_connection_per_symbol():
    started: list[str] = []

    async def runner(feed, config, listener_config) -> None:
        started.append(config.rtds_symbol)
        try:
            await asyncio.sleep(999)
        except asyncio.CancelledError:
            raise

    hub = RTDSHub(connection_runner=runner)
    config = _FakeConfig("btcusd")

    feed_a = await hub.subscribe(config)
    feed_b = await hub.subscribe(config)
    await asyncio.sleep(0)

    assert feed_a is feed_b
    assert started == ["btcusd"]
    assert feed_a.subscriber_count == 2


@async_test
async def test_different_symbols_get_independent_connections():
    started: list[str] = []

    async def runner(feed, config, listener_config) -> None:
        started.append(config.rtds_symbol)
        try:
            await asyncio.sleep(999)
        except asyncio.CancelledError:
            raise

    hub = RTDSHub(connection_runner=runner)

    btc_feed = await hub.subscribe(_FakeConfig("btcusd"))
    eth_feed = await hub.subscribe(_FakeConfig("ethusd"))
    await asyncio.sleep(0)

    assert btc_feed is not eth_feed
    assert sorted(started) == ["btcusd", "ethusd"]


@async_test
async def test_unsubscribe_keeps_connection_alive_while_others_remain():
    hub = RTDSHub(connection_runner=_never_ending_runner)
    config = _FakeConfig("btcusd")

    feed_a = await hub.subscribe(config)
    await hub.subscribe(config)

    await feed_a.unsubscribe()

    assert feed_a.subscriber_count == 1
    assert feed_a.connection_task is not None
    assert not feed_a.connection_task.done()

    await feed_a.unsubscribe()


@async_test
async def test_last_unsubscribe_cancels_the_connection():
    hub = RTDSHub(connection_runner=_never_ending_runner)
    config = _FakeConfig("btcusd")

    feed = await hub.subscribe(config)
    task = feed.connection_task

    await feed.unsubscribe()

    assert feed.connection_task is None
    assert task.cancelled() or task.done()


@async_test
async def test_resubscribing_after_full_unsubscribe_opens_a_fresh_connection():
    started: list[str] = []

    async def runner(feed, config, listener_config) -> None:
        started.append(config.rtds_symbol)
        try:
            await asyncio.sleep(999)
        except asyncio.CancelledError:
            raise

    hub = RTDSHub(connection_runner=runner)
    config = _FakeConfig("btcusd")

    first = await hub.subscribe(config)
    await asyncio.sleep(0)
    await first.unsubscribe()

    second = await hub.subscribe(config)
    await asyncio.sleep(0)

    assert second is not first
    assert started == ["btcusd", "btcusd"]


@async_test
async def test_stop_cancels_every_open_connection():
    hub = RTDSHub(connection_runner=_never_ending_runner)

    btc_feed = await hub.subscribe(_FakeConfig("btcusd"))
    eth_feed = await hub.subscribe(_FakeConfig("ethusd"))

    await hub.stop()

    assert btc_feed.connection_task is None or btc_feed.connection_task.done()
    assert eth_feed.connection_task is None or eth_feed.connection_task.done()
