"""Tests for notifications/ -- config loading, event->message formatting,
and the background-thread notifier's queue/shutdown behavior. No real
network calls: TelegramNotifier._send is monkeypatched, matching this
suite's "no network" rule (see tests/test_settlement.py).
"""

from __future__ import annotations

import logging
import time

from bot.logging_setup import _BotIdFilter
from notifications.config import TelegramSettings, load_telegram_settings
from notifications.handler import TelegramLogHandler
from notifications.telegram_notifier import TelegramNotifier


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


# ---- handler.py --------------------------------------------------------


def test_session_resolved_paper_trade_notifies_with_paper_tag():
    """Paper trades notify too (useful for testing the Telegram wiring
    without going live) -- is_live only changes the mode tag, not whether
    a message is sent at all.
    """
    notifier = _FakeNotifier()
    handler = TelegramLogHandler(notifier)
    record = _make_record(
        event="trade_resolved",
        is_live=False,
        won=True,
        market_slug="btc-updown-5m-123",
    )
    handler.emit(record)
    (message,) = notifier.sent
    assert "БУМАГА" in message
    assert "ВЫИГРЫШ" in message


def test_session_resolved_live_trade_does_not_carry_paper_tag():
    notifier = _FakeNotifier()
    handler = TelegramLogHandler(notifier)
    record = _make_record(
        event="trade_resolved", is_live=True, won=True, market_slug="btc-updown-5m-123"
    )
    handler.emit(record)
    (message,) = notifier.sent
    assert "БУМАГА" not in message


def test_session_resolved_win_formats_message():
    notifier = _FakeNotifier()
    handler = TelegramLogHandler(notifier)
    record = _make_record(
        event="trade_resolved",
        is_live=True,
        won=True,
        market_slug="btc-updown-5m-123",
        outcome_held="up",
        resolved_outcome="up",
        profit_usd="6.13",
    )
    handler.emit(record)
    (message,) = notifier.sent
    assert "ВЫИГРЫШ" in message
    assert "btc-updown-5m-123" in message
    assert "+6.13" in message


def test_session_resolved_loss_formats_message():
    notifier = _FakeNotifier()
    handler = TelegramLogHandler(notifier)
    record = _make_record(
        event="trade_resolved",
        is_live=True,
        won=False,
        market_slug="btc-updown-5m-123",
        outcome_held="up",
        resolved_outcome="down",
        profit_usd="-10",
    )
    handler.emit(record)
    (message,) = notifier.sent
    assert "ПРОИГРЫШ" in message
    assert "-10" in message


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
