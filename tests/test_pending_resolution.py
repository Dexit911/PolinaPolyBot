"""Tests for trading/pending_resolution.py's per-bot filtering.

Same async_test-over-asyncio.run pattern as tests/test_outcome_backfill.py
-- no network, resolve_session_outcome/get_market_config are monkeypatched.
"""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from functools import wraps

from bot.logging_setup import TRADE_LOGGER_NAME
from configs.market_config import MarketConfig
from strategies.types import Outcome
from trading import pending_resolution as pending_resolution_module
from trading.execution import PaperExecutor, SwitchableExecutor
from trading.funds import LiveLossGuard
from trading.pending_resolution import retry_pending_resolutions
from trading.trade_history import SessionRecord, TradeHistory


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _capture_trade_records() -> _CaptureHandler:
    parent = logging.getLogger(TRADE_LOGGER_NAME)
    parent.setLevel(logging.INFO)
    parent.propagate = False
    handler = _CaptureHandler()
    parent.addHandler(handler)
    return handler


def _remove(handler: logging.Handler) -> None:
    logging.getLogger(TRADE_LOGGER_NAME).removeHandler(handler)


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


def _traded_pending_record(*, market_slug, outcome_held, bot_id=None, record_id=None) -> SessionRecord:
    return SessionRecord(
        market_slug=market_slug,
        resolved_at_ms=1,
        traded=True,
        outcome_held=outcome_held,
        entry_price=Decimal("0.5"),
        amount_usd=Decimal("5"),
        bot_id=bot_id,
        record_id=record_id,
    )


class _StubStrategy:
    def on_session_resolved(self, **kwargs):
        return None


class _StubLiveExecutor:
    async def execute(self, order):  # pragma: no cover - unused here
        raise NotImplementedError

    async def get_balance_usd(self):  # pragma: no cover - unused here
        return None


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


# ---------------------------------------------------------- live_loss_guard


@async_test
async def test_late_confirmed_loss_still_trips_live_loss_guard(monkeypatch, tmp_path):
    """The whole point of wiring live_loss_guard in here: a real-money
    loss that Gamma hadn't confirmed yet at settle_session() time must
    still count once this retry confirms it, not be silently dropped.
    """
    record = _traded_pending_record(
        market_slug="btc-updown-5m-100", outcome_held=Outcome.UP, bot_id="btc-5m-bot", record_id="r1"
    )
    history = TradeHistory(records=[record])

    async def fake_resolve(*, market_slug):
        return Outcome.DOWN  # held UP, resolved DOWN -- a loss

    monkeypatch.setattr(pending_resolution_module, "resolve_session_outcome", fake_resolve)

    executor = SwitchableExecutor(_StubLiveExecutor(), PaperExecutor())
    guard = LiveLossGuard(executor=executor, limit=1)

    await retry_pending_resolutions(
        history,
        bot_id="btc-5m-bot",
        strategy=_StubStrategy(),
        live_loss_guard=guard,
        path=tmp_path / "trade_history.jsonl",
    )

    assert not executor.is_live


@async_test
async def test_late_confirmed_win_does_not_trip_live_loss_guard(monkeypatch, tmp_path):
    record = _traded_pending_record(
        market_slug="btc-updown-5m-100", outcome_held=Outcome.UP, bot_id="btc-5m-bot", record_id="r1"
    )
    history = TradeHistory(records=[record])

    async def fake_resolve(*, market_slug):
        return Outcome.UP  # held UP, resolved UP -- a win

    monkeypatch.setattr(pending_resolution_module, "resolve_session_outcome", fake_resolve)

    executor = SwitchableExecutor(_StubLiveExecutor(), PaperExecutor())
    guard = LiveLossGuard(executor=executor, limit=1)

    await retry_pending_resolutions(
        history,
        bot_id="btc-5m-bot",
        strategy=_StubStrategy(),
        live_loss_guard=guard,
        path=tmp_path / "trade_history.jsonl",
    )

    assert executor.is_live


@async_test
async def test_omitting_live_loss_guard_does_not_raise(monkeypatch, tmp_path):
    record = _traded_pending_record(
        market_slug="btc-updown-5m-100", outcome_held=Outcome.UP, bot_id="btc-5m-bot", record_id="r1"
    )
    history = TradeHistory(records=[record])

    async def fake_resolve(*, market_slug):
        return Outcome.DOWN

    monkeypatch.setattr(pending_resolution_module, "resolve_session_outcome", fake_resolve)

    await retry_pending_resolutions(
        history,
        bot_id="btc-5m-bot",
        strategy=_StubStrategy(),
        path=tmp_path / "trade_history.jsonl",
    )


# ------------------------------------------------------------ session_resolved


@async_test
async def test_late_confirmed_loss_emits_session_resolved_with_is_live_tag(monkeypatch, tmp_path):
    record = _traded_pending_record(
        market_slug="btc-updown-5m-100", outcome_held=Outcome.UP, bot_id="btc-5m-bot", record_id="r1"
    )
    history = TradeHistory(records=[record])

    async def fake_resolve(*, market_slug):
        return Outcome.DOWN  # held UP, resolved DOWN -- a loss

    monkeypatch.setattr(pending_resolution_module, "resolve_session_outcome", fake_resolve)

    handler = _capture_trade_records()
    try:
        await retry_pending_resolutions(
            history,
            bot_id="btc-5m-bot",
            strategy=_StubStrategy(),
            path=tmp_path / "trade_history.jsonl",
            is_live=True,
        )
        (resolved,) = [r for r in handler.records if r.event == "trade_resolved"]
        assert resolved.is_live is True
        assert resolved.won is False
        assert resolved.outcome_held == "up"
        assert resolved.resolved_outcome == "down"
        assert resolved.profit_usd == "-5"
    finally:
        _remove(handler)


@async_test
async def test_pending_resolution_defaults_is_live_to_false(monkeypatch, tmp_path):
    record = _traded_pending_record(
        market_slug="btc-updown-5m-100", outcome_held=Outcome.UP, bot_id="btc-5m-bot", record_id="r1"
    )
    history = TradeHistory(records=[record])

    async def fake_resolve(*, market_slug):
        return Outcome.UP  # win

    monkeypatch.setattr(pending_resolution_module, "resolve_session_outcome", fake_resolve)

    handler = _capture_trade_records()
    try:
        await retry_pending_resolutions(
            history,
            bot_id="btc-5m-bot",
            strategy=_StubStrategy(),
            path=tmp_path / "trade_history.jsonl",
        )
        (resolved,) = [r for r in handler.records if r.event == "trade_resolved"]
        assert resolved.is_live is False
        assert resolved.won is True
    finally:
        _remove(handler)


@async_test
async def test_untraded_pending_record_emits_no_session_resolved_event(monkeypatch, tmp_path):
    record = _pending_record(market_slug="btc-updown-5m-100", bot_id="btc-5m-bot", record_id="r1")
    history = TradeHistory(records=[record])

    async def fake_resolve(*, market_slug):
        return Outcome.UP

    monkeypatch.setattr(pending_resolution_module, "resolve_session_outcome", fake_resolve)

    handler = _capture_trade_records()
    try:
        await retry_pending_resolutions(
            history,
            bot_id="btc-5m-bot",
            strategy=_StubStrategy(),
            path=tmp_path / "trade_history.jsonl",
            is_live=True,
        )
        assert [r for r in handler.records if r.event == "trade_resolved"] == []
    finally:
        _remove(handler)
