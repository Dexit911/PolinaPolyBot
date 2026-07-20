"""Tests for market/price_service.py::PriceService.

No real network, no real RTDSHub -- a fake hub/feed pair stands in so
these tests isolate PriceService's own logic (hub-first, fallback on
failure, always unsubscribe) from market/rtds_hub.py's own connection/
ref-counting behavior (covered separately in tests/test_rtds_hub.py).
"""

from __future__ import annotations

import asyncio
import functools
from decimal import Decimal

import pytest

import market.price_service as price_service_module
from market.price_service import PriceService, UnsafeAnchorError
from market.rtds_hub import AnchorCapture, AnchorUnavailableError


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class _FakeConfig:
    key = "btc-5m"
    rtds_symbol = "btcusd"


def _capture(
    price: Decimal,
    timestamp_ms: int,
    target_ms: int,
    *,
    source: str = "hub_buffer",
    ticks_seen_during_wait: int = 0,
    buffer_size_at_start: int = 1,
) -> AnchorCapture:
    return AnchorCapture(
        price=price,
        timestamp_ms=timestamp_ms,
        source=source,
        offset_ms=timestamp_ms - target_ms,
        ticks_seen_during_wait=ticks_seen_during_wait,
        buffer_size_at_start=buffer_size_at_start,
    )


class _FakeFeed:
    def __init__(
        self,
        result: AnchorCapture | None = None,
        error: Exception | None = None,
        latest: tuple[Decimal, int] | None = None,
        buffer_size: int = 0,
    ):
        self._result = result
        self._error = error
        self._latest = latest
        self.buffer_size = buffer_size
        self.unsubscribed = False
        self.wait_calls: list[tuple[int, int]] = []

    def latest(self) -> tuple[Decimal, int] | None:
        return self._latest

    async def wait_for_price_near(
        self, target_ms: int, grace_seconds: int, early_exit_epsilon_ms: int | None = None
    ):
        self.wait_calls.append((target_ms, grace_seconds))
        if self._error is not None:
            raise self._error
        return self._result

    async def unsubscribe(self) -> None:
        self.unsubscribed = True


class _FakeHub:
    def __init__(self, feed: _FakeFeed):
        self.feed = feed
        self.subscribed_with: list[object] = []

    async def subscribe(self, config):
        self.subscribed_with.append(config)
        return self.feed


@async_test
async def test_get_anchor_price_returns_hub_result_without_falling_back(monkeypatch):
    target_ms = 1000 * 1000
    feed = _FakeFeed(
        result=_capture(Decimal("100.5"), target_ms + 12, target_ms, source="hub_live")
    )
    hub = _FakeHub(feed)
    service = PriceService(hub)

    def _fallback_should_not_be_called(*args, **kwargs):
        raise AssertionError("fallback must not be called when the hub succeeds")

    monkeypatch.setattr(
        price_service_module, "get_price_to_beat_from_rtds", _fallback_should_not_be_called
    )

    result = await service.get_anchor_price(_FakeConfig(), target_start_ts=1000, grace_seconds=3)

    assert result == (Decimal("100.5"), target_ms + 12)
    assert feed.wait_calls == [(1000 * 1000, 3)]
    assert feed.unsubscribed is True


@async_test
async def test_get_anchor_price_falls_back_when_hub_raises(monkeypatch):
    feed = _FakeFeed(error=AnchorUnavailableError("no tick observed"))
    hub = _FakeHub(feed)
    service = PriceService(hub)

    fallback_calls = []

    async def _fake_fallback(config, listener_config, target_start_ts, grace_seconds):
        fallback_calls.append((target_start_ts, grace_seconds))
        return (Decimal("99.9"), target_start_ts * 1000 + 789)

    monkeypatch.setattr(price_service_module, "get_price_to_beat_from_rtds", _fake_fallback)

    result = await service.get_anchor_price(_FakeConfig(), target_start_ts=2000, grace_seconds=3)

    assert result == (Decimal("99.9"), 2_000_789)
    assert fallback_calls == [(2000, 3)]
    assert feed.unsubscribed is True


@async_test
async def test_get_anchor_price_unsubscribes_even_if_fallback_also_raises(monkeypatch):
    feed = _FakeFeed(error=AnchorUnavailableError("no tick observed"))
    hub = _FakeHub(feed)
    service = PriceService(hub)

    async def _fake_fallback(*args, **kwargs):
        raise RuntimeError("fallback also failed")

    monkeypatch.setattr(price_service_module, "get_price_to_beat_from_rtds", _fake_fallback)

    with pytest.raises(RuntimeError, match="fallback also failed"):
        await service.get_anchor_price(_FakeConfig(), target_start_ts=3000)

    assert feed.unsubscribed is True


@async_test
async def test_fallback_logs_how_far_the_captured_tick_landed_from_target(monkeypatch, caplog):
    """The fallback is a fresh, one-shot connection rather than the hub's
    already-warm one -- more exposed to landing on a tick that isn't
    actually at target_start_ts. Every fallback use must log that offset,
    not just that the fallback ran at all."""
    feed = _FakeFeed(error=AnchorUnavailableError("no tick observed"))
    hub = _FakeHub(feed)
    service = PriceService(hub)

    async def _fake_fallback(config, listener_config, target_start_ts, grace_seconds):
        return (Decimal("99.9"), target_start_ts * 1000 + 750)  # 750ms late

    monkeypatch.setattr(price_service_module, "get_price_to_beat_from_rtds", _fake_fallback)

    with caplog.at_level("WARNING", logger="market.price_service"):
        await service.get_anchor_price(_FakeConfig(), target_start_ts=2000, grace_seconds=3)

    offset_messages = [r.message for r in caplog.records if "landed" in r.message]
    assert len(offset_messages) == 1
    assert "750ms after" in offset_messages[0]
    assert "target_ms=2000000" in offset_messages[0]
    assert "actual_ms=2000750" in offset_messages[0]


@async_test
async def test_fallback_offset_logs_before_when_tick_is_early(monkeypatch, caplog):
    feed = _FakeFeed(error=AnchorUnavailableError("no tick observed"))
    hub = _FakeHub(feed)
    service = PriceService(hub)

    async def _fake_fallback(config, listener_config, target_start_ts, grace_seconds):
        return (Decimal("99.9"), target_start_ts * 1000 - 400)  # 400ms early

    monkeypatch.setattr(price_service_module, "get_price_to_beat_from_rtds", _fake_fallback)

    with caplog.at_level("WARNING", logger="market.price_service"):
        await service.get_anchor_price(_FakeConfig(), target_start_ts=2000, grace_seconds=3)

    offset_messages = [r.message for r in caplog.records if "landed" in r.message]
    assert len(offset_messages) == 1
    assert "400ms before" in offset_messages[0]


@async_test
async def test_fallback_offset_within_limit_is_accepted(monkeypatch):
    feed = _FakeFeed(error=AnchorUnavailableError("no tick observed"))
    hub = _FakeHub(feed)
    service = PriceService(hub)

    async def _fake_fallback(config, listener_config, target_start_ts, grace_seconds):
        return (Decimal("99.9"), target_start_ts * 1000 + 750)

    monkeypatch.setattr(price_service_module, "get_price_to_beat_from_rtds", _fake_fallback)

    result = await service.get_anchor_price(
        _FakeConfig(), target_start_ts=2000, grace_seconds=3, max_anchor_distance_ms=3000
    )

    assert result == (Decimal("99.9"), 2_000_750)


@async_test
async def test_hub_tick_farther_than_max_distance_is_rejected_as_unsafe():
    """A tick exists and was returned by the hub, but it landed farther
    than max_anchor_distance_ms from the boundary -- must be rejected
    outright, not silently trusted as this window's anchor."""
    target_ms = 2000 * 1000
    feed = _FakeFeed(
        result=_capture(Decimal("50"), target_ms + 5000, target_ms, source="hub_live")
    )
    hub = _FakeHub(feed)
    service = PriceService(hub)

    with pytest.raises(UnsafeAnchorError):
        await service.get_anchor_price(
            _FakeConfig(), target_start_ts=2000, grace_seconds=3, max_anchor_distance_ms=3000
        )

    assert feed.unsubscribed is True


@async_test
async def test_fallback_tick_farther_than_max_distance_is_rejected_as_unsafe(monkeypatch):
    feed = _FakeFeed(error=AnchorUnavailableError("no tick observed"))
    hub = _FakeHub(feed)
    service = PriceService(hub)

    async def _fake_fallback(config, listener_config, target_start_ts, grace_seconds):
        return (Decimal("99.9"), target_start_ts * 1000 + 5000)  # way too far

    monkeypatch.setattr(price_service_module, "get_price_to_beat_from_rtds", _fake_fallback)

    with pytest.raises(UnsafeAnchorError):
        await service.get_anchor_price(
            _FakeConfig(), target_start_ts=2000, grace_seconds=3, max_anchor_distance_ms=3000
        )

    assert feed.unsubscribed is True


@async_test
async def test_anchor_request_and_result_are_logged(caplog):
    target_ms = 4000 * 1000
    feed = _FakeFeed(
        result=_capture(
            Decimal("42"), target_ms + 15, target_ms,
            source="hub_buffer", ticks_seen_during_wait=2, buffer_size_at_start=3,
        ),
        latest=(Decimal("41"), target_ms - 50),
        buffer_size=3,
    )
    hub = _FakeHub(feed)
    service = PriceService(hub)

    with caplog.at_level("INFO", logger="market.price_service"):
        await service.get_anchor_price(_FakeConfig(), target_start_ts=4000, grace_seconds=3)

    messages = [r.message for r in caplog.records]
    request_lines = [m for m in messages if m.startswith("anchor_request")]
    result_lines = [m for m in messages if m.startswith("anchor_result")]

    assert len(request_lines) == 1
    assert "market_key=btc-5m" in request_lines[0]
    assert "rtds_symbol=btcusd" in request_lines[0]
    assert "buffer_size=3" in request_lines[0]

    assert len(result_lines) == 1
    assert "source=hub_buffer" in result_lines[0]
    assert "offset_ms=15" in result_lines[0]
    assert "ticks_seen_during_wait=2" in result_lines[0]


@async_test
async def test_anchor_failed_is_logged_with_reason(monkeypatch, caplog):
    feed = _FakeFeed(
        error=AnchorUnavailableError("no tick observed"),
        latest=(Decimal("41"), 3_999_500),
        buffer_size=0,
    )
    hub = _FakeHub(feed)
    service = PriceService(hub)

    async def _fake_fallback(*args, **kwargs):
        raise RuntimeError("fallback also failed")

    monkeypatch.setattr(price_service_module, "get_price_to_beat_from_rtds", _fake_fallback)

    with caplog.at_level("WARNING", logger="market.price_service"):
        with pytest.raises(RuntimeError, match="fallback also failed"):
            await service.get_anchor_price(_FakeConfig(), target_start_ts=4000)

    failed_lines = [
        r.message for r in caplog.records if r.message.startswith("anchor_failed")
    ]
    assert len(failed_lines) == 1
    assert "reason=RuntimeError: fallback also failed" in failed_lines[0]
    assert "buffer_size=0" in failed_lines[0]


@async_test
async def test_subscribe_current_price_is_a_thin_passthrough_to_the_hub():
    feed = _FakeFeed()
    hub = _FakeHub(feed)
    service = PriceService(hub)
    config = _FakeConfig()

    result = await service.subscribe_current_price(config)

    assert result is feed
    assert hub.subscribed_with == [config]
