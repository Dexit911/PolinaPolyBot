"""Tests for trading/outcome_catalog/gap_repair.py.

Same async_test-over-asyncio.run pattern as tests/test_pending_resolution.py
-- no network, resolve_session_outcome is monkeypatched.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from functools import wraps

from configs.market_config import MarketConfig
from strategies.types import Outcome
from trading.outcome_catalog import OutcomeCatalog, OutcomeSource
from trading.outcome_catalog import gap_repair as gap_repair_module
from trading.outcome_catalog.gap_repair import retry_catalog_gaps

WINDOW_SECONDS = 300


def async_test(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        asyncio.run(func(*args, **kwargs))

    return wrapper


def make_config(**overrides) -> MarketConfig:
    defaults = dict(
        key="btc-5m",
        symbol="BTC",
        rtds_symbol="btc/usd",
        timeframe_key="5m",
        slug_template="btc-updown-5m-{start_ts}",
        price_variant="five",
    )
    defaults.update(overrides)
    return MarketConfig(**defaults)


def make_catalog_with_two_gaps() -> OutcomeCatalog:
    """A single missed-boundary incident always leaves at least two
    Outcome.NONE entries (the pending anchor's own now-unknown end price,
    plus every window actually skipped) -- see OutcomeCatalog.
    record_anchor_price()'s own gap-filling and tests/test_outcome_
    catalog.py::test_gap_fills_none_for_every_skipped_window.
    """
    catalog = OutcomeCatalog(market_key="btc-5m", window_seconds=WINDOW_SECONDS)
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))  # 1000 -> UP
    # 1900 arrives instead of 1600 -- 1300 (unknown end price) and 1600
    # (fully skipped) both become gaps.
    catalog.record_anchor_price(start_ts=1900, price=Decimal("110"))
    return catalog


@async_test
async def test_no_gaps_makes_no_network_calls(monkeypatch):
    catalog = OutcomeCatalog(market_key="btc-5m", window_seconds=WINDOW_SECONDS)
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))  # no gap

    calls = []

    async def fake_resolve(*, market_slug):
        calls.append(market_slug)
        return Outcome.UP

    monkeypatch.setattr(gap_repair_module, "resolve_session_outcome", fake_resolve)

    await retry_catalog_gaps(catalog, make_config())

    assert calls == []


@async_test
async def test_resolved_gaps_get_repaired_and_tagged_gamma(monkeypatch):
    catalog = make_catalog_with_two_gaps()
    assert catalog.pending_gap_start_ts_values() == (1300, 1600)

    resolved_slugs = []

    async def fake_resolve(*, market_slug):
        resolved_slugs.append(market_slug)
        return Outcome.DOWN

    monkeypatch.setattr(gap_repair_module, "resolve_session_outcome", fake_resolve)

    await retry_catalog_gaps(catalog, make_config())

    assert resolved_slugs == ["btc-updown-5m-1300", "btc-updown-5m-1600"]
    assert catalog.pending_gap_start_ts_values() == ()
    # most_recent_start_ts=1600, not 1900: 1900 is still the *pending*
    # anchor (nothing resolves it yet), same as every other record_
    # anchor_price() call -- see catalog.py's _last_resolved_start_ts.
    assert catalog.all_with_start_ts(most_recent_start_ts=1600) == (
        (1000, Outcome.UP, OutcomeSource.RTDS),
        (1300, Outcome.DOWN, OutcomeSource.GAMMA),
        (1600, Outcome.DOWN, OutcomeSource.GAMMA),
    )


@async_test
async def test_only_the_settled_gap_is_repaired_the_other_stays_pending(monkeypatch):
    catalog = make_catalog_with_two_gaps()

    async def fake_resolve(*, market_slug):
        # Gamma has settled the older window (1300) but not the newer one.
        return Outcome.UP if market_slug.endswith("-1300") else None

    monkeypatch.setattr(gap_repair_module, "resolve_session_outcome", fake_resolve)

    await retry_catalog_gaps(catalog, make_config())

    assert catalog.pending_gap_start_ts_values() == (1600,)


@async_test
async def test_repeat_calls_only_log_still_waiting_once_per_gap(monkeypatch):
    catalog = make_catalog_with_two_gaps()
    gap_repair_module._already_logged_waiting.clear()

    async def fake_resolve(*, market_slug):
        return None

    monkeypatch.setattr(gap_repair_module, "resolve_session_outcome", fake_resolve)

    logged_events = []
    monkeypatch.setattr(
        gap_repair_module,
        "log_outcome_event",
        lambda message, *, event, **fields: logged_events.append(event),
    )

    await retry_catalog_gaps(catalog, make_config())
    await retry_catalog_gaps(catalog, make_config())

    assert logged_events == ["gap_still_unresolved", "gap_still_unresolved"]
