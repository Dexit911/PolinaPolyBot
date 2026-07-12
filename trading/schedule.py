"""Recurring no-trade schedule ("blackout windows").

Same idea as trading/timeframes.py's ActiveWindow, one level up: instead of
gating where inside a market window trading is allowed, this gates when on
the calendar the bot is allowed to trade at all -- e.g. a weekend blackout
running from Friday evening through Monday morning.

All times here are UTC (matching how the rest of the bot already treats
timestamps -- see market/api.py). A BlackoutWindow with start_day/end_day
set to None recurs every day at that time of day; with both set, it spans
from that time on start_day to that time on end_day, wrapping across the
week boundary if needed (e.g. Friday -> Monday).
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from enum import IntEnum


class Weekday(IntEnum):
    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6


@dataclass(frozen=True, slots=True)
class BlackoutWindow:
    """One recurring no-trade window, in UTC.

    Daily window (recurs every day): leave start_day/end_day as None.
    Only start_time/end_time matter, wrapping past midnight if end_time is
    not after start_time (e.g. 22:00 -> 06:00 covers overnight).

    Weekly window (spans specific weekdays, e.g. Friday evening through
    Monday morning): set both start_day and end_day.
    """

    start_time: time
    end_time: time
    start_day: Weekday | None = None
    end_day: Weekday | None = None
    label: str = ""

    def __post_init__(self) -> None:
        if (self.start_day is None) != (self.end_day is None):
            raise ValueError(
                "start_day and end_day must both be set (weekly window) "
                "or both left as None (daily window)"
            )
        if self.start_time == self.end_time:
            raise ValueError("start_time and end_time must differ")


@dataclass(frozen=True, slots=True)
class ScheduleConfig:
    """A named set of blackout windows, with a single on/off switch.

    Set enabled=False to turn the entire schedule rule off without
    touching trading/session_rules.py or removing the window definitions.
    """

    enabled: bool
    blackout_windows: tuple[BlackoutWindow, ...] = ()


_MINUTES_PER_DAY = 24 * 60
_MINUTES_PER_WEEK = 7 * _MINUTES_PER_DAY


def _minutes_of_day(value: time) -> int:
    return value.hour * 60 + value.minute


def _in_wrapping_range(value: int, start: int, end: int) -> bool:
    if start < end:
        return start <= value < end
    # The range wraps past the end of the day/week (e.g. Friday -> Monday).
    return value >= start or value < end


@dataclass(frozen=True, slots=True)
class _WindowMinutes:
    """A window's start/end expressed as minutes into its recurrence period,
    alongside now_ts's own position in that same period -- the shared basis
    both is_within_blackout and blackout_ends_at need."""

    now: datetime
    now_minutes: int
    start_minutes: int
    end_minutes: int
    period_minutes: int


def _resolve(now_ts: int, window: BlackoutWindow) -> _WindowMinutes:
    now = datetime.fromtimestamp(now_ts, tz=timezone.utc)

    if window.start_day is None:
        return _WindowMinutes(
            now=now,
            now_minutes=_minutes_of_day(now.time()),
            start_minutes=_minutes_of_day(window.start_time),
            end_minutes=_minutes_of_day(window.end_time),
            period_minutes=_MINUTES_PER_DAY,
        )

    return _WindowMinutes(
        now=now,
        now_minutes=now.weekday() * _MINUTES_PER_DAY + _minutes_of_day(now.time()),
        start_minutes=int(window.start_day) * _MINUTES_PER_DAY + _minutes_of_day(window.start_time),
        end_minutes=int(window.end_day) * _MINUTES_PER_DAY + _minutes_of_day(window.end_time),
        period_minutes=_MINUTES_PER_WEEK,
    )


def is_within_blackout(now_ts: int, window: BlackoutWindow) -> bool:
    """Return whether now_ts (Unix seconds) falls inside one blackout window."""
    resolved = _resolve(now_ts, window)
    return _in_wrapping_range(resolved.now_minutes, resolved.start_minutes, resolved.end_minutes)


def blackout_ends_at(now_ts: int, window: BlackoutWindow) -> int:
    """Return the Unix timestamp (seconds) this window next reaches end_time.

    Meant to be called once is_within_blackout(now_ts, window) is True, to
    report when trading reopens -- but works from any now_ts, since it's
    just "the next time end_time occurs after now".
    """
    resolved = _resolve(now_ts, window)
    delta_minutes = resolved.end_minutes - resolved.now_minutes
    if delta_minutes <= 0:
        delta_minutes += resolved.period_minutes

    now_floored = resolved.now.replace(second=0, microsecond=0)
    return int((now_floored + timedelta(minutes=delta_minutes)).timestamp())


def active_blackout(now_ts: int, config: ScheduleConfig) -> BlackoutWindow | None:
    """Return the first blackout window covering now_ts, or None if trading is allowed.

    Always returns None when config.enabled is False.
    """
    if not config.enabled:
        return None

    for window in config.blackout_windows:
        if is_within_blackout(now_ts, window):
            return window

    return None