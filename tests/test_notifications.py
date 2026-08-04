"""Tests for notifications/ -- config loading, the live_trading_disabled
log-subscriber, the trade-history ledger watcher, and the background-
thread notifier's queue/shutdown behavior. No real network calls:
TelegramNotifier._send is monkeypatched, matching this suite's "no
network" rule (see tests/test_settlement.py).
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from notifications.config import TelegramSettings, load_telegram_settings
from notifications.handler import TelegramLogHandler
from notifications.ledger_watcher import (
    _format_resolved_trade,
    _record_key,
    _resolved_trades,
    _window_span,
    watch_trade_history,
)
from notifications.telegram_notifier import TelegramNotifier
from strategies.types import Outcome
from trading.trade_history import SessionRecord, append_session_record


def _make_record(*, event: str, bot_id: str = "btc-5m", **fields) -> logging.LogRecord:
    record = logging.LogRecord(
        name="trade.btc-5m",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="test message",
        args=None,
        exc_info=None,
    )
    record.event = event
    record.bot_id = bot_id
    for key, value in fields.items():
        setattr(record, key, value)
    return record


class _FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def notify(self, text: str) -> None:
        self.sent.append(text)


class _FakeExecutor:
    def __init__(self, is_live: bool) -> None:
        self.is_live = is_live


def _resolved(
    *,
    won: bool,
    market_slug: str = "eth-updown-5m-1738593900",
    market_key: str | None = "eth-5m",
    bot_id: str = "eth-5m",
    record_id: str | None = "r1",
    pnl_usd: str | None = "6.129032258064516129032258065",
    resolved_at_ms: int = 1,
) -> SessionRecord:
    return SessionRecord(
        market_slug=market_slug,
        resolved_at_ms=resolved_at_ms,
        traded=True,
        outcome_held=Outcome.UP,
        resolved_outcome=Outcome.UP if won else Outcome.DOWN,
        won=won,
        entry_price=Decimal("0.5"),
        amount_usd=Decimal("10"),
        pnl_usd=None if pnl_usd is None else Decimal(pnl_usd),
        bot_id=bot_id,
        market_key=market_key,
        record_id=record_id,
    )


# ---- config.py -------------------------------------------------------


def test_load_telegram_settings_missing_env_returns_none(tmp_path):
    assert load_telegram_settings(tmp_path / "does-not-exist.env") is None


def test_load_telegram_settings_incomplete_env_returns_none(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    env_path = tmp_path / ".env"
    env_path.write_text("TELEGRAM_BOT_TOKEN=abc123\n", encoding="utf-8")
    assert load_telegram_settings(env_path) is None


def test_load_telegram_settings_reads_both_values(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    env_path = tmp_path / ".env"
    env_path.write_text(
        "TELEGRAM_BOT_TOKEN=abc123\nTELEGRAM_CHAT_ID=999\n", encoding="utf-8"
    )
    settings = load_telegram_settings(env_path)
    assert settings == TelegramSettings(bot_token="abc123", chat_id="999")


# ---- handler.py (live_trading_disabled only -- win/loss is ledger_watcher's job)


def test_live_trading_disabled_always_notifies():
    notifier = _FakeNotifier()
    handler = TelegramLogHandler(notifier)
    record = _make_record(
        event="live_trading_disabled",
        reason="3 consecutive real-money losses reached the limit 3",
    )
    handler.emit(record)
    (message,) = notifier.sent
    assert "БУМАЖНЫЙ режим" in message
    assert "3 проигрышей подряд на реальные деньги" in message


def test_live_trading_disabled_falls_back_to_raw_reason_on_unknown_shape():
    """_translate_live_loss_reason only knows LiveLossGuard's one wording --
    anything else must pass through untouched rather than being mangled.
    """
    notifier = _FakeNotifier()
    handler = TelegramLogHandler(notifier)
    record = _make_record(event="live_trading_disabled", reason="some other reason")
    handler.emit(record)
    (message,) = notifier.sent
    assert "some other reason" in message


def test_unrelated_event_is_ignored():
    notifier = _FakeNotifier()
    handler = TelegramLogHandler(notifier)
    record = _make_record(event="slot_claimed")
    handler.emit(record)
    assert notifier.sent == []


def test_handler_stamps_bot_id_without_relying_on_other_handlers():
    """The handler must work even as the *only* handler on the logger --
    it shouldn't depend on configure_logging()'s own handlers having
    already run their _BotIdFilter on this record first.
    """
    notifier = _FakeNotifier()
    handler = TelegramLogHandler(notifier)
    record = logging.LogRecord(
        name="trade.eth-15m",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="x",
        args=None,
        exc_info=None,
    )
    record.event = "live_trading_disabled"
    record.reason = "test"
    assert not hasattr(record, "bot_id")
    # handle(), not emit() directly -- filters (including _BotIdFilter) run
    # in Handler.handle(), which is what the logging framework actually
    # calls; calling emit() directly (as the other tests in this file do,
    # deliberately, to skip filtering) would never exercise them.
    handler.handle(record)
    assert record.bot_id == "-"


# ---- ledger_watcher.py --------------------------------------------------


def test_resolved_trades_filters_untraded_and_unresolved():
    untraded = SessionRecord(market_slug="s", resolved_at_ms=1, traded=False)
    unresolved = SessionRecord(market_slug="s", resolved_at_ms=1, traded=True, won=None)
    resolved = _resolved(won=True)
    assert _resolved_trades([untraded, unresolved, resolved]) == [resolved]


def test_record_key_prefers_record_id():
    record = _resolved(won=True, record_id="abc")
    assert _record_key(record) == "abc"


def test_record_key_falls_back_to_slug_and_timestamp_without_record_id():
    record = _resolved(won=True, record_id=None, market_slug="eth-updown-5m-1", resolved_at_ms=42)
    assert _record_key(record) == "eth-updown-5m-1:42"


def test_format_resolved_trade_win_uses_market_key_and_rounds_profit():
    text = _format_resolved_trade(_resolved(won=True), is_live=True)
    assert "ВЫИГРЫШ" in text
    assert "eth-5m" in text
    assert "eth-updown-5m-1738593900" not in text
    assert "+6.13" in text
    assert "💰" in text
    assert "БУМАГА" not in text


def test_format_resolved_trade_loss_falls_back_to_slug_without_market_key():
    text = _format_resolved_trade(
        _resolved(won=False, market_key=None, pnl_usd="-10"), is_live=False
    )
    assert "ПРОИГРЫШ" in text
    assert "eth-updown-5m-1738593900" in text
    assert "-10" in text


def test_format_resolved_trade_exact_shape():
    # market_key="btc-5m" deliberately doesn't match the default eth-
    # templated market_slug, so _window_span() can't derive a span and
    # the label stays plain -- see test_format_resolved_trade_includes_
    # window_span below for the matching-slug case.
    text = _format_resolved_trade(
        _resolved(won=True, market_key="btc-5m", pnl_usd="2.25"), is_live=False
    )
    assert text == (
        "📝 БУМАГА ✅ ВЫИГРЫШ btc-5m\n"
        "Ставка UP - Результат UP\n"
        "\n"
        "Итог: +2.25USD"
    )
    assert "БУМАГА" in text


def test_window_span_derives_start_and_end_from_slug():
    record = _resolved(won=True)  # default slug/market_key: eth-5m, matching
    start_ts = 1738593900
    end_ts = start_ts + 300  # 5m window
    expected = f"{datetime.fromtimestamp(start_ts):%H:%M}-{datetime.fromtimestamp(end_ts):%H:%M}"
    assert _window_span(record) == expected


def test_window_span_none_without_market_key():
    assert _window_span(_resolved(won=True, market_key=None)) is None


def test_window_span_none_when_market_key_does_not_match_slug():
    # market_key valid, but its slug template ("btc-updown-5m-...") doesn't
    # match this record's eth-templated slug.
    assert _window_span(_resolved(won=True, market_key="btc-5m")) is None


def test_format_resolved_trade_includes_window_span_on_its_own_line():
    text = _format_resolved_trade(_resolved(won=True), is_live=True)
    span = _window_span(_resolved(won=True))
    assert span is not None
    lines = text.splitlines()
    assert lines[0] == "💰 ✅ ВЫИГРЫШ eth-5m"
    assert lines[1] == span


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


async def _watch_briefly(notifier, executor, path, *, poll_seconds=0.02, run_seconds=0.06):
    task = asyncio.create_task(
        watch_trade_history(notifier, executor, path=path, poll_seconds=poll_seconds)
    )
    await asyncio.sleep(run_seconds)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


@async_test
async def test_watch_trade_history_ignores_pre_existing_records(tmp_path: Path):
    """Only sessions that resolve *after* the watcher starts should
    notify -- otherwise every process restart would re-announce the bot's
    entire trade history.
    """
    path = tmp_path / "trade_history.jsonl"
    append_session_record(_resolved(won=True, record_id="old"), path=path)

    notifier = _FakeNotifier()
    await _watch_briefly(notifier, _FakeExecutor(is_live=True), path)

    assert notifier.sent == []


@async_test
async def test_watch_trade_history_notifies_newly_resolved_records(tmp_path: Path):
    path = tmp_path / "trade_history.jsonl"
    notifier = _FakeNotifier()

    task = asyncio.create_task(
        watch_trade_history(notifier, _FakeExecutor(is_live=True), path=path, poll_seconds=0.02)
    )
    await asyncio.sleep(0.03)
    append_session_record(_resolved(won=False, record_id="new", pnl_usd="-10"), path=path)
    await asyncio.sleep(0.06)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert len(notifier.sent) == 1
    assert "ПРОИГРЫШ" in notifier.sent[0]


@async_test
async def test_watch_trade_history_reflects_executor_is_live_at_notify_time(tmp_path: Path):
    """is_live is read from the executor at the moment a resolved trade is
    noticed, not cached from when the watcher started -- a paper-mode
    executor here means every new record gets the paper tag.
    """
    path = tmp_path / "trade_history.jsonl"
    notifier = _FakeNotifier()

    task = asyncio.create_task(
        watch_trade_history(notifier, _FakeExecutor(is_live=False), path=path, poll_seconds=0.02)
    )
    await asyncio.sleep(0.03)
    append_session_record(_resolved(won=True, record_id="r1"), path=path)
    await asyncio.sleep(0.06)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert len(notifier.sent) == 1
    assert "БУМАГА" in notifier.sent[0]


@async_test
async def test_watch_trade_history_survives_a_bad_record(tmp_path: Path, monkeypatch):
    """A single record that fails to format must not kill the background
    task for the rest of the process's life -- otherwise only a full
    restart (a fresh task) would ever notify again, which is exactly the
    symptom this test guards against.
    """
    import notifications.ledger_watcher as ledger_watcher_module

    real_format = ledger_watcher_module._format_resolved_trade

    def _flaky_format(record, *, is_live):
        if record.record_id == "bad":
            raise ValueError("boom")
        return real_format(record, is_live=is_live)

    monkeypatch.setattr(ledger_watcher_module, "_format_resolved_trade", _flaky_format)

    path = tmp_path / "trade_history.jsonl"
    notifier = _FakeNotifier()

    task = asyncio.create_task(
        watch_trade_history(notifier, _FakeExecutor(is_live=True), path=path, poll_seconds=0.02)
    )
    await asyncio.sleep(0.03)
    # Both appended in the same poll cycle -- "bad" raising must not stop
    # "good" (found right after it in the same iteration) from notifying.
    append_session_record(_resolved(won=True, record_id="bad"), path=path)
    append_session_record(_resolved(won=False, record_id="good", pnl_usd="-10"), path=path)
    await asyncio.sleep(0.06)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert len(notifier.sent) == 1
    assert "ПРОИГРЫШ" in notifier.sent[0]


# ---- telegram_notifier.py ----------------------------------------------


def test_notifier_delivers_queued_messages_in_order(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(TelegramNotifier, "_send", lambda self, text: sent.append(text))

    notifier = TelegramNotifier(TelegramSettings(bot_token="t", chat_id="1"))
    notifier.start()
    try:
        notifier.notify("first")
        notifier.notify("second")
    finally:
        notifier.stop()

    assert sent == ["first", "second"]


def test_notifier_drops_messages_past_queue_capacity(monkeypatch):
    """notify() must never block the caller -- a full queue drops instead."""
    started = time.monotonic()
    monkeypatch.setattr(TelegramNotifier, "_send", lambda self, text: time.sleep(0.05))

    notifier = TelegramNotifier(TelegramSettings(bot_token="t", chat_id="1"), queue_maxsize=1)
    notifier.start()
    try:
        for _ in range(20):
            notifier.notify("msg")
    finally:
        notifier.stop()

    assert time.monotonic() - started < 2.0


def test_notifier_stop_without_start_is_a_noop():
    notifier = TelegramNotifier(TelegramSettings(bot_token="t", chat_id="1"))
    notifier.stop()
