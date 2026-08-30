"""Tests for market/market_book_hub.py's PeerBookFeed/MarketBookHub logic.

No real network -- MarketBookHub is given a fake connection_runner (a
coroutine that just sleeps until cancelled, recording that it started) so
these tests exercise the ref-counting/dedup logic itself, not the Gamma/CLOB
polling loop. Same async_test-over-asyncio.run pattern as
tests/test_rtds_hub.py.
"""

from __future__ import annotations

import asyncio
import functools

import pytest

from market.market_book_hub import MarketBookHub, PeerBookFeed
from market.state import PeerBookSnapshot


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


def _snapshot(market_key: str = "btc-5m", up=None, down=None, ts=None) -> PeerBookSnapshot:
    return PeerBookSnapshot(
        market_key=market_key,
        market_slug="btc-updown-5m-test",
        up_price=up,
        down_price=down,
        timestamp_ms=ts,
    )


async def _never_ending_runner(feed, market_key, listener_config) -> None:
    try:
        await asyncio.sleep(999)
    except asyncio.CancelledError:
        raise


# ------------------------------------------------------------------- PeerBookFeed


def test_latest_starts_none_then_reflects_most_recent_tick():
    feed = PeerBookFeed("btc-5m", hub=None)
    assert feed.latest() is None

    feed.record_tick(_snapshot(ts=111))
    feed.record_tick(_snapshot(ts=222))

    assert feed.latest().timestamp_ms == 222


def test_watchers_are_notified_synchronously_on_every_tick():
    feed = PeerBookFeed("btc-5m", hub=None)
    seen: list[PeerBookSnapshot] = []

    feed.add_watcher(lambda snapshot: seen.append(snapshot))
    feed.record_tick(_snapshot(ts=111))
    feed.record_tick(_snapshot(ts=222))

    assert [s.timestamp_ms for s in seen] == [111, 222]


def test_removed_watcher_stops_receiving_ticks():
    feed = PeerBookFeed("btc-5m", hub=None)
    seen: list[PeerBookSnapshot] = []
    callback = lambda snapshot: seen.append(snapshot)

    feed.add_watcher(callback)
    feed.record_tick(_snapshot(ts=111))
    feed.remove_watcher(callback)
    feed.record_tick(_snapshot(ts=222))

    assert [s.timestamp_ms for s in seen] == [111]


def test_removing_an_unknown_watcher_is_a_no_op():
    feed = PeerBookFeed("btc-5m", hub=None)
    feed.remove_watcher(lambda snapshot: None)


# ------------------------------------------------------------------- MarketBookHub


@async_test
async def test_subscribe_starts_exactly_one_loop_per_market_key():
    started: list[str] = []

    async def runner(feed, market_key, listener_config) -> None:
        started.append(market_key)
        try:
            await asyncio.sleep(999)
        except asyncio.CancelledError:
            raise

    hub = MarketBookHub(connection_runner=runner)

    feed_a = await hub.subscribe("btc-5m")
    feed_b = await hub.subscribe("btc-5m")
    await asyncio.sleep(0)

    assert feed_a is feed_b
    assert started == ["btc-5m"]
    assert feed_a.subscriber_count == 2


@async_test
async def test_different_market_keys_get_independent_loops():
    started: list[str] = []

    async def runner(feed, market_key, listener_config) -> None:
        started.append(market_key)
        try:
            await asyncio.sleep(999)
        except asyncio.CancelledError:
            raise

    hub = MarketBookHub(connection_runner=runner)

    btc_feed = await hub.subscribe("btc-5m")
    eth_feed = await hub.subscribe("eth-5m")
    await asyncio.sleep(0)

    assert btc_feed is not eth_feed
    assert sorted(started) == ["btc-5m", "eth-5m"]


@async_test
async def test_unsubscribe_keeps_loop_alive_while_others_remain():
    hub = MarketBookHub(connection_runner=_never_ending_runner)

    feed_a = await hub.subscribe("btc-5m")
    await hub.subscribe("btc-5m")

    await feed_a.unsubscribe()

    assert feed_a.subscriber_count == 1
    assert feed_a.connection_task is not None
    assert not feed_a.connection_task.done()


@async_test
async def test_last_unsubscribe_cancels_the_loop_and_forgets_the_feed():
    hub = MarketBookHub(connection_runner=_never_ending_runner)

    feed = await hub.subscribe("btc-5m")
    await feed.unsubscribe()

    assert feed.subscriber_count == 0
    assert feed.connection_task is None
    assert "btc-5m" not in hub._feeds


@async_test
async def test_resubscribing_after_full_unsubscribe_starts_a_new_loop():
    started: list[str] = []

    async def runner(feed, market_key, listener_config) -> None:
        started.append(market_key)
        try:
            await asyncio.sleep(999)
        except asyncio.CancelledError:
            raise

    hub = MarketBookHub(connection_runner=runner)

    first = await hub.subscribe("btc-5m")
    await asyncio.sleep(0)
    await first.unsubscribe()
    second = await hub.subscribe("btc-5m")
    await asyncio.sleep(0)

    assert first is not second
    assert started == ["btc-5m", "btc-5m"]


@async_test
async def test_stop_cancels_every_open_loop():
    hub = MarketBookHub(connection_runner=_never_ending_runner)

    feed_a = await hub.subscribe("btc-5m")
    feed_b = await hub.subscribe("eth-5m")

    await hub.stop()

    assert feed_a.connection_task.cancelled() or feed_a.connection_task.done()
    assert feed_b.connection_task.cancelled() or feed_b.connection_task.done()
