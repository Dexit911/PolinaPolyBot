"""Tests for trading/pending_resolution.py's per-bot filtering.

Same async_test-over-asyncio.run pattern as tests/test_outcome_backfill.py
-- no network, resolve_session_outcome/get_market_config are monkeypatched.
"""

from __future__ import annotations

import asyncio
from functools import wraps

from configs.market_config import MarketConfig
from strategies.types import Outcome
from trading import pending_resolution as pending_resolution_module
from trading.pending_resolution import retry_pending_resolutions
from trading.trade_history import SessionRecord, TradeHistory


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


def _pending_record(*, market_slug, bot_id=None, record_id=None) -> SessionRecord:
    return SessionRecord(
        market_slug=market_slug,
        resolved_at_ms=1,
        traded=False,
        bot_id=bot_id,
        record_id=record_id,
    )


@async_test
async def test_only_records_belonging_to_this_bot_are_retried(monkeypatch, tmp_path):
    own = _pending_record(market_slug="btc-updown-5m-100", bot_id="btc-5m-bot", record_id="r1")
    other = _pending_record(market_slug="eth-updown-5m-100", bot_id="eth-5m-bot", record_id="r2")
    history = TradeHistory(records=[own, other])

    resolved_slugs = []

    async def fake_resolve(*, market_slug):
        resolved_slugs.append(market_slug)
        return Outcome.UP

    monkeypatch.setattr(pending_resolution_module, "resolve_session_outcome", fake_resolve)

    # path=tmp_path -- update_resolved_outcome() must never touch the real
    # logs/trade_history.jsonl when the caller (like this test) is working
    # with an in-memory-only TradeHistory.
    await retry_pending_resolutions(
        history, bot_id="btc-5m-bot", path=tmp_path / "trade_history.jsonl"
    )

    assert resolved_slugs == ["btc-updown-5m-100"]
    resolved = next(r for r in history.records if r.record_id == "r1")
    still_pending = next(r for r in history.records if r.record_id == "r2")
    assert resolved.resolved_outcome == Outcome.UP
    assert still_pending.resolved_outcome is None


@async_test
async def test_legacy_record_without_bot_id_matched_by_market_key_template(monkeypatch, tmp_path):
    legacy = _pending_record(market_slug="btc-updown-5m-100", bot_id=None, record_id=None)
    unrelated_market = _pending_record(
        market_slug="eth-updown-5m-100", bot_id=None, record_id=None
    )
    history = TradeHistory(records=[legacy, unrelated_market])

    resolved_slugs = []

    async def fake_resolve(*, market_slug):
        resolved_slugs.append(market_slug)
        return Outcome.DOWN

    monkeypatch.setattr(pending_resolution_module, "resolve_session_outcome", fake_resolve)
    monkeypatch.setattr(pending_resolution_module, "get_market_config", lambda key: make_config())

    await retry_pending_resolutions(
        history, bot_id="btc-5m-bot", market_key="btc-5m", path=tmp_path / "trade_history.jsonl"
    )

    # Only the slug matching btc-5m's own template gets retried -- the
    # eth-templated legacy record doesn't match and is left alone.
    assert resolved_slugs == ["btc-updown-5m-100"]


@async_test
async def test_no_market_key_and_no_bot_id_retries_nothing(monkeypatch):
    legacy = _pending_record(market_slug="btc-updown-5m-100", bot_id=None, record_id=None)
    history = TradeHistory(records=[legacy])

    calls = []

    async def fake_resolve(*, market_slug):
        calls.append(market_slug)
        return Outcome.UP

    monkeypatch.setattr(pending_resolution_module, "resolve_session_outcome", fake_resolve)

    await retry_pending_resolutions(history)

    assert calls == []
