"""Rules that decide whether a session may run heartbeat right now."""

import time
from dataclasses import dataclass
from datetime import datetime, timezone

from market.state import LiveMarketState
from trading.schedule import ScheduleConfig, check_schedule
from trading.session_state import SessionState
from trading.timeframes import TimeframeConfig


@dataclass(frozen=True, slots=True)
class SessionRuleResult:
    allowed: bool
    reason: str


def is_inside_active_window(
    *,
    elapsed_seconds: int,
    timeframe: TimeframeConfig,
) -> bool:
    return any(
        window.start_seconds <= elapsed_seconds < window.end_seconds
        for window in timeframe.active_windows
    )


def check_session_rules(

    *,
    live_state: LiveMarketState,
    timeframe: TimeframeConfig,
    schedule: ScheduleConfig,
    session_state: SessionState,
    max_trades_per_session: int,
    now_ts: int | None = None,
) -> SessionRuleResult:
    """Return whether the session may run a heartbeat now."""
    now_ts = int(time.time()) if now_ts is None else now_ts

    if max_trades_per_session <= 0:
        return SessionRuleResult(
            allowed=False,
            reason="Max trades per session must be greater than 0",
        )

    if live_state.is_finished(now_ts):
        return SessionRuleResult(
            allowed=False,
            reason="Market session is finished",
        )

    if session_state.trade_count >= max_trades_per_session:
        return SessionRuleResult(
            allowed=False,
            reason="Max trades per session reached",
        )

    block = check_schedule(now_ts, schedule)
    if block is not None:
        label = f" ({block.label})" if block.label else ""
        if block.resumes_at is None:
            resumes_text = "no trading windows are currently configured"
        else:
            resumes_at = datetime.fromtimestamp(
                block.resumes_at, tz=timezone.utc
            ).strftime("%Y-%m-%d %H:%M UTC")
            resumes_text = f"resumes {resumes_at}"
        return SessionRuleResult(
            allowed=False,
            reason=f"Waiting for trading schedule{label} to allow trading again; {resumes_text}",
        )

    elapsed_seconds = now_ts - live_state.market_window_start

    if not is_inside_active_window(
        elapsed_seconds=elapsed_seconds,
        timeframe=timeframe,
    ):
        return SessionRuleResult(
            allowed=False,
            reason="Outside active timeframe window",
        )

    return SessionRuleResult(
        allowed=True,
        reason="Session rules allow heartbeat",
    )
