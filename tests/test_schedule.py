"""Tests for trading/schedule.py: blacklist/whitelist trading schedules.

now_ts is always a Unix timestamp built from an explicit UTC datetime so
each test is independent of the machine's local clock/timezone.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

import pytest

from trading.schedule import (
    ScheduleBlock,
    ScheduleConfig,
    ScheduleMode,
    TimeWindow,
    Weekday,
    check_schedule,
    is_within_window,
    window_ends_at,
    window_opens_at,
)

_BASE_MONDAY = datetime(2024, 1, 1, tzinfo=timezone.utc)  # 2024-01-01 was a Monday


def _ts(*, weekday: Weekday, hour: int, minute: int = 0) -> int:
    """Build a Unix timestamp for a specific UTC weekday/time in a fixed,
    known week -- avoids depending on "today"."""
    dt = _BASE_MONDAY + timedelta(days=int(weekday), hours=hour, minutes=minute)
    return int(dt.timestamp())


_DAILY = TimeWindow(label="daily", start_time=time(22, 0), end_time=time(6, 0))
_WEEKEND = TimeWindow(
    label="weekend",
    start_day=Weekday.FRIDAY,
    start_time=time(21, 0),
    end_day=Weekday.MONDAY,
    end_time=time(6, 0),
)
_TRADING_HOURS = TimeWindow(label="trading-hours", start_time=time(9, 0), end_time=time(17, 0))


def test_is_within_window_daily_wraps_past_midnight():
    assert is_within_window(_ts(weekday=Weekday.TUESDAY, hour=23), _DAILY) is True
    assert is_within_window(_ts(weekday=Weekday.TUESDAY, hour=2), _DAILY) is True
    assert is_within_window(_ts(weekday=Weekday.TUESDAY, hour=12), _DAILY) is False


def test_is_within_window_weekly_wraps_across_week_boundary():
    assert is_within_window(_ts(weekday=Weekday.FRIDAY, hour=22), _WEEKEND) is True
    assert is_within_window(_ts(weekday=Weekday.SUNDAY, hour=12), _WEEKEND) is True
    assert is_within_window(_ts(weekday=Weekday.MONDAY, hour=3), _WEEKEND) is True
    assert is_within_window(_ts(weekday=Weekday.MONDAY, hour=12), _WEEKEND) is False
    assert is_within_window(_ts(weekday=Weekday.WEDNESDAY, hour=12), _WEEKEND) is False


def test_window_ends_at_reports_next_end_time():
    now = _ts(weekday=Weekday.TUESDAY, hour=23)
    ends = datetime.fromtimestamp(window_ends_at(now, _DAILY), tz=timezone.utc)
    assert (ends.weekday(), ends.hour, ends.minute) == (Weekday.WEDNESDAY, 6, 0)


def test_window_opens_at_reports_next_start_time():
    now = _ts(weekday=Weekday.TUESDAY, hour=20)
    opens = datetime.fromtimestamp(window_opens_at(now, _TRADING_HOURS), tz=timezone.utc)
    # Already past today's 09:00-17:00 window -- next occurrence is tomorrow.
    assert (opens.weekday(), opens.hour, opens.minute) == (Weekday.WEDNESDAY, 9, 0)


def test_check_schedule_returns_none_when_disabled():
    config = ScheduleConfig(enabled=False, mode=ScheduleMode.BLACKLIST, windows=(_DAILY,))
    now = _ts(weekday=Weekday.TUESDAY, hour=23)
    assert check_schedule(now, config) is None


class TestBlacklistMode:
    def test_blocks_inside_a_window(self):
        config = ScheduleConfig(enabled=True, mode=ScheduleMode.BLACKLIST, windows=(_DAILY,))
        now = _ts(weekday=Weekday.TUESDAY, hour=23)
        block = check_schedule(now, config)
        assert isinstance(block, ScheduleBlock)
        assert block.label == "daily"
        assert block.resumes_at == window_ends_at(now, _DAILY)

    def test_allows_outside_every_window(self):
        config = ScheduleConfig(enabled=True, mode=ScheduleMode.BLACKLIST, windows=(_DAILY,))
        now = _ts(weekday=Weekday.TUESDAY, hour=12)
        assert check_schedule(now, config) is None

    def test_empty_windows_never_blocks(self):
        config = ScheduleConfig(enabled=True, mode=ScheduleMode.BLACKLIST, windows=())
        now = _ts(weekday=Weekday.TUESDAY, hour=12)
        assert check_schedule(now, config) is None


class TestWhitelistMode:
    def test_allows_inside_a_window(self):
        config = ScheduleConfig(enabled=True, mode=ScheduleMode.WHITELIST, windows=(_TRADING_HOURS,))
        now = _ts(weekday=Weekday.TUESDAY, hour=12)
        assert check_schedule(now, config) is None

    def test_blocks_outside_every_window(self):
        config = ScheduleConfig(enabled=True, mode=ScheduleMode.WHITELIST, windows=(_TRADING_HOURS,))
        now = _ts(weekday=Weekday.TUESDAY, hour=20)
        block = check_schedule(now, config)
        assert isinstance(block, ScheduleBlock)
        assert block.label == ""
        assert block.resumes_at == window_opens_at(now, _TRADING_HOURS)

    def test_resumes_at_is_the_soonest_of_several_windows(self):
        # At 02:00, both windows are still ahead today -- "morning" (opens
        # 06:00) is sooner than "evening" (opens 20:00).
        earlier = TimeWindow(label="morning", start_time=time(6, 0), end_time=time(8, 0))
        later = TimeWindow(label="evening", start_time=time(20, 0), end_time=time(22, 0))
        config = ScheduleConfig(enabled=True, mode=ScheduleMode.WHITELIST, windows=(later, earlier))
        now = _ts(weekday=Weekday.TUESDAY, hour=2)

        block = check_schedule(now, config)
        assert block.resumes_at == window_opens_at(now, earlier)
        assert block.resumes_at < window_opens_at(now, later)

    def test_empty_windows_blocks_permanently_with_no_resume_time(self):
        config = ScheduleConfig(enabled=True, mode=ScheduleMode.WHITELIST, windows=())
        now = _ts(weekday=Weekday.TUESDAY, hour=12)

        block = check_schedule(now, config)
        assert isinstance(block, ScheduleBlock)
        assert block.resumes_at is None


def test_time_window_rejects_mismatched_start_end_day():
    with pytest.raises(ValueError, match="start_day and end_day"):
        TimeWindow(start_time=time(0, 0), end_time=time(1, 0), start_day=Weekday.FRIDAY, end_day=None)


def test_time_window_rejects_equal_start_and_end_time():
    with pytest.raises(ValueError, match="must differ"):
        TimeWindow(start_time=time(9, 0), end_time=time(9, 0))
