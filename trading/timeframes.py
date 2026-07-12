"""Market timeframe shapes and offset parsing."""

from dataclasses import dataclass


def parse_offset(value: str) -> int:
    """Parse an MM:SS market-window offset into seconds."""
    minutes_text, seconds_text = value.split(":")
    return int(minutes_text) * 60 + int(seconds_text)


@dataclass(frozen=True, slots=True)
class ActiveWindow:
    start: str
    end: str

    @property
    def start_seconds(self) -> int:
        return parse_offset(self.start)

    @property
    def end_seconds(self) -> int:
        return parse_offset(self.end)


@dataclass(frozen=True, slots=True)
class TimeframeConfig:
    key: str
    window_seconds: int
    active_windows: tuple[ActiveWindow, ...]
    prepare_seconds_before_start: int = 10
    allow_join_active_session: bool = True
