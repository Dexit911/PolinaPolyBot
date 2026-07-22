"""Small text helpers for heartbeat log lines, used by bot/session/run.py."""

from bot.heartbeat import HeartbeatResult


def format_heartbeat_result(result: HeartbeatResult) -> str:
    # No manual timestamp here -- log_trade_event() logs through the
    # standard `logging` module, whose formatter (bot/logging_setup.py)
    # already prepends %(asctime)s to every line; embedding a second one
    # here just printed the time twice on every heartbeat.
    message = f"{result.status.value}: {result.reason}"

    if result.snapshot is None or not result.snapshot.has_price_difference:
        return message

    # price_to_beat is fixed for the whole session (already visible in the
    # session_start log line) -- repeating it on every single heartbeat
    # was just noise, unlike price_difference which actually changes.
    return f"{message} Current price difference: ${result.snapshot.price_difference}"