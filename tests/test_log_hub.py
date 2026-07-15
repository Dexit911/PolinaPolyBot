"""Tests for ui/log_hub.py's derived trading-slot state.

LogHub can only ever infer "who holds the slot" / "who's waiting" from
already-formatted stdout text (see its module docstring) -- these tests
feed realistic pre-formatted lines straight into a real BotProcess's
output_queue, the same shape bot/logging_setup.py's formatter actually
produces, rather than mocking LogHub's internals.
"""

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


def test_no_lines_yet_reports_no_holder_and_no_waiters():
    hub, _proc = make_hub()
    assert hub.slot_status() == (None, ())


def test_claim_sets_the_holder():
    hub, proc = make_hub()
    feed(hub, proc, _line("btc-5m", "Trading slot claimed"))
    assert hub.slot_status() == ("btc-5m", ())


def test_blocked_bots_show_up_as_waiters():
    hub, proc = make_hub()
    feed(
        hub,
        proc,
        _line("btc-5m", "Trading slot claimed"),
        _line("eth-5m", "Skipping trade: trading slot unavailable (slot_held_by:btc-5m)"),
        _line("hype-5m", "Skipping trade: trading slot unavailable (slot_held_by:btc-5m)"),
    )
    assert hub.slot_status() == ("btc-5m", ("eth-5m", "hype-5m"))


def test_release_by_the_holder_clears_holder_and_waiters():
    hub, proc = make_hub()
    feed(
        hub,
        proc,
        _line("btc-5m", "Trading slot claimed"),
        _line("eth-5m", "Skipping trade: trading slot unavailable (slot_held_by:btc-5m)"),
        _line("btc-5m", "Trading slot released"),
    )
    assert hub.slot_status() == (None, ())


def test_release_by_a_non_holder_is_ignored():
    """Defense in depth: bot/runner.py/session/execute_signal.py only ever
    log a release after arbiter.release() succeeds for the current holder,
    but the UI
    parses text -- a stray/duplicate line from anyone else must not wipe
    out a real holder.
    """
    hub, proc = make_hub()
    feed(
        hub,
        proc,
        _line("btc-5m", "Trading slot claimed"),
        _line("eth-5m", "Trading slot released"),
    )
    assert hub.slot_status() == ("btc-5m", ())


def test_new_claim_resets_stale_waiters_from_the_previous_holder():
    hub, proc = make_hub()
    feed(
        hub,
        proc,
        _line("btc-5m", "Trading slot claimed"),
        _line("eth-5m", "Skipping trade: trading slot unavailable (slot_held_by:btc-5m)"),
        _line("btc-5m", "Trading slot released"),
        _line("eth-5m", "Trading slot claimed"),
    )
    assert hub.slot_status() == ("eth-5m", ())


def test_reset_clears_slot_state_along_with_history():
    hub, proc = make_hub()
    feed(hub, proc, _line("btc-5m", "Trading slot claimed"))
    assert hub.slot_status() == ("btc-5m", ())

    hub.reset()

    assert hub.slot_status() == (None, ())
    assert hub.history() == []


def test_slot_status_ignores_untagged_and_unrelated_lines():
    hub, proc = make_hub()
    feed(
        hub,
        proc,
        "2026-07-14 02:15:08,294 INFO     [-] root: process started",
        _line("btc-5m", "Started market session btc-updown-5m-100 (100 -> 400) timeframe=5m"),
    )
    assert hub.slot_status() == (None, ())
