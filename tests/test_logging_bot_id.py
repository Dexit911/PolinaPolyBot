"""bot/logging_setup.py: per-bot identity on log records via CURRENT_BOT_ID.

Doesn't use pytest-asyncio (not installed) -- async bodies run through a
local asyncio.run wrapper, same pattern as tests/test_outcome_backfill.py.

Tests attach their own capture handlers instead of calling
configure_logging() where possible -- configure_logging mutates global
logger state (root handlers, level) that would leak into other tests, so
the one test that exercises it removes everything it added in finally.
"""

from __future__ import annotations

import asyncio
import functools
import logging

from bot.logging_setup import (
    CURRENT_BOT_ID,
    TRADE_LOGGER_NAME,
    _BotIdFilter,
    configure_logging,
    log_trade_event,
)


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []
        self.addFilter(_BotIdFilter())

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _capture_trade_records() -> _CaptureHandler:
    """Attach a capture handler to the fixed 'trade' parent logger --
    per-bot child loggers propagate to it, which is exactly the mechanism
    the real handlers rely on.
    """
    parent = logging.getLogger(TRADE_LOGGER_NAME)
    parent.setLevel(logging.INFO)
    parent.propagate = False
    handler = _CaptureHandler()
    parent.addHandler(handler)
    return handler


def _remove(handler: logging.Handler) -> None:
    logging.getLogger(TRADE_LOGGER_NAME).removeHandler(handler)


def test_bot_id_defaults_to_dash_outside_any_bot_task():
    handler = _capture_trade_records()
    try:
        log_trade_event("startup line", event="test_event")
        (record,) = handler.records
        assert record.bot_id == "-"
        assert record.name == TRADE_LOGGER_NAME
        assert record.event == "test_event"
    finally:
        _remove(handler)


@async_test
async def test_two_tasks_carry_their_own_bot_ids():
    handler = _capture_trade_records()

    async def bot(bot_id: str) -> None:
        CURRENT_BOT_ID.set(bot_id)
        log_trade_event(f"hello from {bot_id}", event="test_event")
        # Yield so the two tasks interleave rather than running back-to-back.
        await asyncio.sleep(0)
        log_trade_event(f"again from {bot_id}", event="test_event")

    try:
        # create_task copies the context, so each task's set() is task-local.
        await asyncio.gather(
            asyncio.create_task(bot("btc-5m")), asyncio.create_task(bot("eth-15m"))
        )
        by_message = {r.getMessage(): r for r in handler.records}
        assert by_message["hello from btc-5m"].bot_id == "btc-5m"
        assert by_message["again from btc-5m"].bot_id == "btc-5m"
        assert by_message["hello from eth-15m"].bot_id == "eth-15m"
        assert by_message["again from eth-15m"].bot_id == "eth-15m"
        # Emitted on per-bot child loggers, reachable by name.
        assert by_message["hello from btc-5m"].name == f"{TRADE_LOGGER_NAME}.btc-5m"
    finally:
        _remove(handler)


@async_test
async def test_bot_id_survives_create_task_and_to_thread():
    """The supervisor sets CURRENT_BOT_ID once per bot task; the bot's own
    background prep tasks (create_task) and threaded executor calls
    (to_thread) must inherit it -- that inheritance is what makes the
    contextvar design work without parameter threading.
    """
    handler = _capture_trade_records()

    async def child_task() -> None:
        log_trade_event("from child task", event="test_event")

    def threaded_call() -> None:
        log_trade_event("from thread", event="test_event")

    async def bot() -> None:
        CURRENT_BOT_ID.set("sol-5m")
        await asyncio.create_task(child_task())
        await asyncio.to_thread(threaded_call)

    try:
        await asyncio.create_task(bot())
        assert [r.bot_id for r in handler.records] == ["sol-5m", "sol-5m"]
    finally:
        _remove(handler)


def test_configure_logging_formats_bot_id_tag(tmp_path):
    root = logging.getLogger()
    trade = logging.getLogger(TRADE_LOGGER_NAME)
    diagnostics = logging.getLogger("diagnostics")
    outcomes = logging.getLogger("outcomes")
    before = {
        logger: list(logger.handlers) for logger in (root, trade, diagnostics, outcomes)
    }

    token = CURRENT_BOT_ID.set("xrp-15m")
    try:
        configure_logging(tmp_path)
        log_trade_event("tagged line", event="test_event")
        for logger, previous in before.items():
            for handler in list(logger.handlers):
                if handler not in previous:
                    handler.close()
                    logger.removeHandler(handler)
        content = (tmp_path / "trades.log").read_text(encoding="utf-8")
        assert "[xrp-15m]" in content
        assert "tagged line" in content
        assert f"{TRADE_LOGGER_NAME}.xrp-15m" in content
    finally:
        CURRENT_BOT_ID.reset(token)
