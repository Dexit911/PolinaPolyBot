"""Tests for trading/outcome_catalog/backfill.py.

No network, no real waiting -- resolve_session_outcome and asyncio.sleep
are both replaced with fast, synthetic stand-ins via monkeypatch.

Doesn't use pytest-asyncio (not installed, and not worth adding for this
few async tests) -- each async test body runs through the small
async_test() wrapper below instead, which just drives it with
asyncio.run(). That's the only thing async about these tests; nothing
here waits on a real clock or a real network call.
"""

import asyncio
from functools import wraps

import pytest

from configs.market_config import MarketConfig
from strategies.types import Outcome
from trading.outcome_catalog import OutcomeCatalog
from trading.outcome_catalog import backfill as backfill_module
from trading.outcome_catalog.backfill import _resolve_with_retry, backfill_outcome_catalog


def async_test(func):
    """Run an async test body synchronously -- see module docstring."""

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


@async_test
async def test_resolve_with_retry_returns_immediately_when_already_resolved(monkeypatch):
    calls = []

    async def fake_resolve(*, market_slug):
        calls.append(market_slug)
        return Outcome.UP

    monkeypatch.setattr(backfill_module, "resolve_session_outcome", fake_resolve)

    result = await _resolve_with_retry("some-slug", retry_poll_seconds=0)

    assert result == Outcome.UP
    assert calls == ["some-slug"]


@async_test
async def test_resolve_with_retry_keeps_trying_until_gamma_settles(monkeypatch):
    """Real behavior this session deliberately built (and confirmed live
    against Gamma taking several minutes on a fresh window): never give
    up, just keep polling until a real answer comes back.
    """
    responses = iter([None, None, Outcome.DOWN])

    async def fake_resolve(*, market_slug):
        return next(responses)

    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    monkeypatch.setattr(backfill_module, "resolve_session_outcome", fake_resolve)
    monkeypatch.setattr(backfill_module.asyncio, "sleep", fake_sleep)

    result = await _resolve_with_retry("some-slug", retry_poll_seconds=5.0)

    assert result == Outcome.DOWN
    # Slept once between each of the two None attempts and the next try,
    # never after the final, successful one.
    assert sleep_calls == [5.0, 5.0]


@async_test
async def test_backfill_seeds_every_window_with_a_real_outcome(monkeypatch):
    config = make_config()
    catalog = OutcomeCatalog(market_key=config.key, window_seconds=config.window_seconds)

    async def fake_resolve(*, market_slug):
        start_ts = config.start_ts_for_slug(market_slug)
        assert start_ts is not None
        return Outcome.UP if (start_ts // config.window_seconds) % 2 == 0 else Outcome.DOWN

    monkeypatch.setattr(backfill_module, "resolve_session_outcome", fake_resolve)

    before_start_ts = 3000
    entries = await backfill_outcome_catalog(
        catalog, config, before_start_ts=before_start_ts, count=3
    )

    expected_starts = [
        before_start_ts - 3 * config.window_seconds,
        before_start_ts - 2 * config.window_seconds,
        before_start_ts - config.window_seconds,
    ]
    assert [start_ts for start_ts, _ in entries] == expected_starts
    assert catalog.outcomes == [outcome for _, outcome in entries]
    assert catalog.recent(3, most_recent_start_ts=expected_starts[-1]) == tuple(
        outcome for _, outcome in entries
    )


@async_test
async def test_backfill_raises_if_catalog_already_has_history(monkeypatch):
    """seed_gamma_backfill()'s own guard should surface here too -- this
    is the one-time startup path, calling it twice on a catalog that's
    already resolved something is a real bug, not something to swallow.
    """
    config = make_config()
    catalog = OutcomeCatalog(market_key=config.key, window_seconds=config.window_seconds)
    catalog.seed_gamma_backfill([(100, Outcome.UP)])

    async def fake_resolve(*, market_slug):
        return Outcome.DOWN

    monkeypatch.setattr(backfill_module, "resolve_session_outcome", fake_resolve)

    with pytest.raises(RuntimeError):
        await backfill_outcome_catalog(catalog, config, before_start_ts=1000, count=1)
