"""Tests for ui/log_hub.py's log draining/history."""

from __future__ import annotations

from ui.bot_process import BotProcess
from ui.log_hub import LogHub, extract_bot_id


def _line(bot_id: str, message: str, *, logger: str = "trade") -> str:
    return f"2026-07-14 02:15:08,294 INFO     [{bot_id}] {logger}.{bot_id}: {message}"


def make_hub() -> tuple[LogHub, BotProcess]:
    bot_process = BotProcess()
    return LogHub(bot_process), bot_process


def feed(hub: LogHub, bot_process: BotProcess, *lines: str) -> None:
    for line in lines:
        bot_process.output_queue.put(line)
    hub.poll()


def test_extract_bot_id_ignores_untagged_lines():
    assert extract_bot_id(_line("btc-5m", "hello")) == "btc-5m"
    assert extract_bot_id("2026-07-14 02:15:08,294 INFO     [-] root: hello") is None
    assert extract_bot_id("    Traceback (most recent call last):") is None


def test_poll_appends_drained_lines_to_history():
    hub, proc = make_hub()
    feed(hub, proc, _line("btc-5m", "hello"), _line("eth-5m", "world"))
    assert hub.history() == [_line("btc-5m", "hello"), _line("eth-5m", "world")]


def test_subscribers_receive_each_poll_batch():
    hub, proc = make_hub()
    received: list[list[str]] = []
    hub.subscribe(received.append)

    feed(hub, proc, _line("btc-5m", "hello"))
    assert received == [[_line("btc-5m", "hello")]]

    hub.unsubscribe(received.append)
    feed(hub, proc, _line("btc-5m", "again"))
    assert received == [[_line("btc-5m", "hello")]]


def test_reset_clears_history():
    hub, proc = make_hub()
    feed(hub, proc, _line("btc-5m", "hello"))
    assert hub.history() != []

    hub.reset()

    assert hub.history() == []
