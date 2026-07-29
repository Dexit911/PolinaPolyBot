"""Recurring trading schedule, either a blacklist or a whitelist.

Same idea as trading/timeframes.py's ActiveWindow, one level up: instead of
gating where inside a market window trading is allowed, this gates when on
the calendar the bot is allowed to trade at all -- e.g. a weekend blackout
running from Friday evening through Monday morning, or (in whitelist mode)
a fixed set of hours that are the *only* time trading is allowed.

TimeWindow is deliberately mode-agnostic -- it's just "a recurring span of
time", in UTC (matching how the rest of the bot already treats timestamps
-- see market/api.py). A TimeWindow with start_day/end_day set to None
recurs every day at that time of day; with both set, it spans from that
time on start_day to that time on end_day, wrapping across the week
boundary if needed (e.g. Friday -> Monday). What a window *means* --
blocking trading vs. being the only time it's allowed -- is entirely
ScheduleConfig.mode's call.
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from enum import IntEnum, StrEnum


class Weekday(IntEnum):
    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6


class ScheduleMode(StrEnum):
    # windows list times trading is blocked; trading is allowed everywhere
    # else. An empty windows list never blocks anything.
    BLACKLIST = "blacklist"
    # windows list the only times trading is allowed; trading is blocked
    # everywhere else. An empty windows list blocks trading permanently.
    WHITELIST = "whitelist"


@dataclass(frozen=True, slots=True)
class TimeWindow:
    """One recurring window, in UTC.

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
    """A named set of recurring windows, with a single on/off switch and a
    mode that decides how `windows` is interpreted.

    Set enabled=False to turn the entire schedule rule off without
    touching trading/session_rules.py or removing the window definitions.
    """

    enabled: bool
    mode: ScheduleMode = ScheduleMode.BLACKLIST
    windows: tuple[TimeWindow, ...] = ()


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
    every function below needs."""

    now: datetime
    now_minutes: int
    start_minutes: int
    end_minutes: int
    period_minutes: int


def _resolve(now_ts: int, window: TimeWindow) -> _WindowMinutes:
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


def is_within_window(now_ts: int, window: TimeWindow) -> bool:
    """Return whether now_ts (Unix seconds) falls inside one window."""
    resolved = _resolve(now_ts, window)
    return _in_wrapping_range(resolved.now_minutes, resolved.start_minutes, resolved.end_minutes)


def _next_occurrence(resolved: _WindowMinutes, target_minutes: int) -> int:
    delta_minutes = target_minutes - resolved.now_minutes
    if delta_minutes <= 0:
        delta_minutes += resolved.period_minutes

    now_floored = resolved.now.replace(second=0, microsecond=0)
    return int((now_floored + timedelta(minutes=delta_minutes)).timestamp())


def window_ends_at(now_ts: int, window: TimeWindow) -> int:
    """Return the Unix timestamp (seconds) this window next reaches end_time.

    Meant to be called once is_within_window(now_ts, window) is True, to
    report when a blacklist window's block lifts -- but works from any
    now_ts, since it's just "the next time end_time occurs after now".
    """
    resolved = _resolve(now_ts, window)
    return _next_occurrence(resolved, resolved.end_minutes)


def window_opens_at(now_ts: int, window: TimeWindow) -> int:
    """Return the Unix timestamp (seconds) this window next reaches start_time.

    The whitelist-mode counterpart to window_ends_at -- "the next time
    start_time occurs after now", used to report when a whitelist window
    next opens trading back up.
    """
    resolved = _resolve(now_ts, window)
    return _next_occurrence(resolved, resolved.start_minutes)


@dataclass(frozen=True, slots=True)
class ScheduleBlock:
    """Why check_schedule() says trading is blocked right now.

    resumes_at is None only for an empty WHITELIST -- with no windows to
    ever open trading back up, there's no next-resume time to report.
    """

    label: str
    resumes_at: int | None


def check_schedule(now_ts: int, config: ScheduleConfig) -> ScheduleBlock | None:
    """Return why trading is blocked right now, or None if it's allowed.

    Always returns None when config.enabled is False. Otherwise, meaning
    depends on config.mode:
      BLACKLIST -- blocked while now_ts falls inside any configured
        window; resumes_at is that window's own end.
      WHITELIST -- blocked *unless* now_ts falls inside one of the
        configured windows; resumes_at is the soonest of every window's
        next start.
    """
    if not config.enabled:
        return None

    matching = next((window for window in config.windows if is_within_window(now_ts, window)), None)

    if config.mode is ScheduleMode.BLACKLIST:
        if matching is None:
            return None
        return ScheduleBlock(label=matching.label, resumes_at=window_ends_at(now_ts, matching))

    # WHITELIST: allowed only inside a configured window.
    if matching is not None:
        return None
    if not config.windows:
        return ScheduleBlock(label="", resumes_at=None)
    resumes_at = min(window_opens_at(now_ts, window) for window in config.windows)
    return ScheduleBlock(label="", resumes_at=resumes_at)
