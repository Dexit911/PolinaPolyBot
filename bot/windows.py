"""Bot market-window timestamp helpers.

All timestamps here are Unix seconds.
This file only does simple time math; it does not fetch market data.
"""


def current_window_start(now_ts: int, window_seconds: int) -> int:
    """Return the start timestamp of the window that contains now_ts."""
    _validate_window_seconds(window_seconds)
    return (int(now_ts) // window_seconds) * window_seconds


def next_window_start(now_ts: int, window_seconds: int) -> int:
    """Return the start timestamp of the next window after the current one."""
    return current_window_start(now_ts, window_seconds) + window_seconds


def prepare_time_for_start(
    start_ts: int,
    prepare_seconds: int = 10,
) -> int:
    """Return when the bot should start preparing for a target window."""
    if prepare_seconds < 0:
        raise ValueError("prepare_seconds must be 0 or greater")

    return int(start_ts) - prepare_seconds


def seconds_until(target_ts: int, now_ts: int) -> int:
    """Return non-negative seconds until target_ts."""
    return max(0, int(target_ts) - int(now_ts))


def is_inside_window(
    now_ts: int,
    start_ts: int,
    window_seconds: int,
) -> bool:
    """Return True when now_ts is inside [start, start + window)."""
    _validate_window_seconds(window_seconds)
    start = int(start_ts)
    return start <= int(now_ts) < start + window_seconds


def _validate_window_seconds(window_seconds: int) -> None:
    if window_seconds <= 0:
        raise ValueError("window_seconds must be greater than 0")
