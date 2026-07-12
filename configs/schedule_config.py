"""Configured no-trade schedule.

Same idea as configs/timeframe_config.py: one place to edit when the bot
is allowed to trade. To turn the whole rule off, set
DEFAULT_SCHEDULE_CONFIG.enabled = False -- no need to touch
trading/session_rules.py or delete the window definitions below.

All times are UTC (see trading/schedule.py for why).
"""

from datetime import time

from trading.schedule import BlackoutWindow, ScheduleConfig, Weekday

DEFAULT_SCHEDULE_CONFIG = ScheduleConfig(
    enabled=False,
    blackout_windows=(
        # No trading from Friday 21:00 UTC through Monday 06:00 UTC.
        BlackoutWindow(
            label="weekend",
            start_day=Weekday.FRIDAY,
            start_time=time(21, 0),
            end_day=Weekday.MONDAY,
            end_time=time(6, 0),
        ),
        # Example of a daily (every-day) blackout -- leave start_day/end_day
        # unset and it recurs every day at that time:
        # BlackoutWindow(
        #     label="daily-maintenance",
        #     start_time=time(3, 0),
        #     end_time=time(3, 30),
        # ),
    ),
)