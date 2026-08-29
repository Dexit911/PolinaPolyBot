"""Tests for trading/orders/tracker.py -- the purely mechanical piece that
polls every open resting order once per tick and reports fill/cancel
events. No network: market.clob.get_order_book is monkeypatched.
"""

from __future__ import annotations

import asyncio
import functools
from decimal import Decimal

from strategies.types import Outcome, OrderSide
from trading.orders import tracker as tracker_module
from trading.orders.tracker import RestingOrderTracker
from trading.orders.types import BestPrices, OrderPurpose, OrderStatus, RestingOrderHandle


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


def _handle(*, profile_id="main", token_id="tok-1", purpose=OrderPurpose.ENTRY) -> RestingOrderHandle:
    return RestingOrderHandle(
        order_id=f"{profile_id}-order",
        profile_id=profile_id,
        token_id=token_id,
        outcome=Outcome.UP,
        side=OrderSide.BUY,
        limit_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
        purpose=purpose,
    )


class _FakeExecutor:
    """Scripted poll_resting_order() responses, keyed by order_id --
    records (handle, market_price) pairs so tests can assert what the
    tracker actually passed through.
    """

    def __init__(self, status_by_order_id: dict[str, OrderStatus]):
        self._status_by_order_id = status_by_order_id
        self.calls: list[tuple[RestingOrderHandle, BestPrices | None]] = []

    async def poll_resting_order(self, handle, *, market_price=None):
        self.calls.append((handle, market_price))
        return self._status_by_order_id[handle.order_id]


def _fake_get_order_book(book_by_token: dict[str, dict], call_log: list[str]):
    async def _get_order_book(session, token_id):
        call_log.append(token_id)
        return book_by_token[token_id]

    return _get_order_book


@async_test
async def test_poll_returns_empty_for_no_handles():
    tracker = RestingOrderTracker()
    events = await tracker.poll(handles=[], executors={})
    assert events == []
    await tracker.close()


@async_test
async def test_poll_dedups_book_fetch_per_token(monkeypatch):
    call_log: list[str] = []
    monkeypatch.setattr(
        tracker_module,
        "get_order_book",
        _fake_get_order_book(
            {"tok-1": {"bids": [{"price": "0.4"}], "asks": [{"price": "0.6"}]}}, call_log
        ),
    )

    handle_a = _handle(profile_id="alice", token_id="tok-1")
    handle_b = _handle(profile_id="bob", token_id="tok-1")
    executor = _FakeExecutor({handle_a.order_id: OrderStatus.OPEN, handle_b.order_id: OrderStatus.OPEN})

    tracker = RestingOrderTracker()
    await tracker.poll(
        handles=[handle_a, handle_b], executors={"alice": executor, "bob": executor}
    )

    # One fetch for the shared token, even though two handles reference it.
    assert call_log == ["tok-1"]
    await tracker.close()


@async_test
async def test_poll_passes_best_prices_from_book_to_executor(monkeypatch):
    call_log: list[str] = []
    monkeypatch.setattr(
        tracker_module,
        "get_order_book",
        _fake_get_order_book(
            {"tok-1": {"bids": [{"price": "0.4"}, {"price": "0.3"}], "asks": [{"price": "0.6"}]}},
            call_log,
        ),
    )
    handle = _handle()
    executor = _FakeExecutor({handle.order_id: OrderStatus.OPEN})

    tracker = RestingOrderTracker()
    await tracker.poll(handles=[handle], executors={"main": executor})

    (_seen_handle, market_price) = executor.calls[0]
    assert market_price == BestPrices(best_bid=Decimal("0.4"), best_ask=Decimal("0.6"))
    await tracker.close()


@async_test
async def test_poll_reports_only_non_open_events(monkeypatch):
    call_log: list[str] = []
    monkeypatch.setattr(
        tracker_module,
        "get_order_book",
        _fake_get_order_book({"tok-1": {"bids": [], "asks": []}}, call_log),
    )
    open_handle = _handle(profile_id="alice")
    filled_handle = _handle(profile_id="bob")
    executor_open = _FakeExecutor({open_handle.order_id: OrderStatus.OPEN})
    executor_filled = _FakeExecutor({filled_handle.order_id: OrderStatus.FILLED})

    tracker = RestingOrderTracker()
    events = await tracker.poll(
        handles=[open_handle, filled_handle],
        executors={"alice": executor_open, "bob": executor_filled},
    )

    assert len(events) == 1
    assert events[0].handle == filled_handle
    assert events[0].status == OrderStatus.FILLED
    await tracker.close()


@async_test
async def test_poll_skips_handle_with_no_matching_executor(monkeypatch):
    call_log: list[str] = []
    monkeypatch.setattr(
        tracker_module,
        "get_order_book",
        _fake_get_order_book({"tok-1": {"bids": [], "asks": []}}, call_log),
    )
    handle = _handle(profile_id="ghost")

    tracker = RestingOrderTracker()
    events = await tracker.poll(handles=[handle], executors={})

    assert events == []
    await tracker.close()


@async_test
async def test_poll_treats_book_fetch_failure_as_no_price(monkeypatch):
    async def _raising_get_order_book(session, token_id):
        raise RuntimeError("boom")

    monkeypatch.setattr(tracker_module, "get_order_book", _raising_get_order_book)
    handle = _handle()
    executor = _FakeExecutor({handle.order_id: OrderStatus.OPEN})

    tracker = RestingOrderTracker()
    events = await tracker.poll(handles=[handle], executors={"main": executor})

    assert events == []
    (_seen_handle, market_price) = executor.calls[0]
    assert market_price == BestPrices(best_bid=None, best_ask=None)
    await tracker.close()
