"""Run one active market window until it ends.

Easy idea:
    A bot session is one active Polymarket slug/window.

This file owns one market session:
    - start live listeners
    - run heartbeat pulses until the market ends
    - hand any trade signal to bot/session/execute_signal.py

What it should not do:
    - choose the next market forever (see bot/runner.py)
    - decide how a resolved outcome updates risk/history/bank (see
      bot/settlement.py)
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import TYPE_CHECKING

from bot.diagnostics import record_post_entry_tick
from bot.heartbeat import HeartbeatStatus, run_heartbeat_once, strategy_live_feeds
from logging_setup import log_trade_event
from bot.session.execute_signal import execute_trade_signal
from bot.session.formatting import format_heartbeat_result
from configs.market_config import get_market_config
from configs.schedule_config import DEFAULT_SCHEDULE_CONFIG
from configs.timeframe_config import get_timeframe_config
from configs.trading_config import DEFAULT_TRADING_SETTINGS
from market.api import et_iso_from_seconds
from market.listeners import ListenerConfig, RunningListeners, start_market_listeners
from market.live_feeds import LiveFeed
from market.state import LiveMarketState
from strategies.base import BaseStrategy
from trading.execution import TradeExecutor
from trading.funds import BalanceService, TradingSlotArbiter
from trading.outcome_catalog import OutcomeCatalog
from trading.outcome_catalog.ui_snapshot import (
    DEFAULT_OUTCOME_SNAPSHOT_PATH,
    save_outcome_catalog_snapshot,
)
from trading.schedule import ScheduleConfig
from trading.session_rules import check_session_rules
from trading.session_state import SessionState
from trading.settings import TradingSettings

if TYPE_CHECKING:
    from market.price_service import PriceService


async def run_market_session(
    *,
    market_key: str,
    strategy: BaseStrategy,
    evaluate_every_seconds: float,
    listener_config: ListenerConfig,
    price_service: "PriceService",
    executor: TradeExecutor,
    live_state: LiveMarketState,
    outcome_catalog: OutcomeCatalog,
    arbiter: TradingSlotArbiter,
    balance_service: BalanceService,
    bot_id: str,
    trading_settings: TradingSettings | None = None,
    schedule: ScheduleConfig | None = None,
    snapshot_path: Path | None = None,
    listeners: RunningListeners | None = None,
) -> SessionState:
    """Run one market window, using an already-prepared state, until it ends.

    live_state is prepared by the caller (bot/runner.py) rather than here,
    so that preparing the *next* window's state can start in the
    background while this session is still running, instead of only after
    it ends (see bot/session/prepare.py::initialize_market_state()).
    That's exactly why live_state.market_history is refreshed here, right
    before anything reads it, instead of once back in
    initialize_market_state(): the previous window's anchor-price capture
    (which is what actually resolves *its* outcome in outcome_catalog --
    see initialize_market_state()) happens right when the current session
    starts preparing, so this is the freshest point market_history can be
    read from.

    trading_settings/schedule/snapshot_path default to None, which
    reproduces today's single-bot behavior (the DEFAULT_* singletons and
    the shared snapshot file) -- a multi-bot caller (bot/runner.py, from
    its own BotInstance) passes its own per-bot values instead.

    listeners lets the caller pass in a RunningListeners already started
    against this exact live_state -- bot/runner.py starts one as soon as
    the background next-window prep task resolves live_state's tokens,
    instead of waiting for this function to be called for it, so the
    order-book poller is already warm (up_best_ask/down_best_ask already
    populated) by the time the heartbeat loop below starts reading them.
    None (the default) preserves today's behavior of starting fresh here.

    Returns the session's final SessionState so the caller can see what (if
    anything) got traded -- e.g. bot/settlement.py uses session_state.entry
    to resolve win/loss for the risk circuit breaker (trading/risk_rules.py).
    """
    if evaluate_every_seconds <= 0:
        raise ValueError("evaluate_every_seconds must be greater than 0")

    # 1. Resolve static config for this market.
    config = get_market_config(market_key)
    timeframe = get_timeframe_config(config.timeframe_key)
    required_feeds = strategy_live_feeds(strategy)
    trading_settings = trading_settings or DEFAULT_TRADING_SETTINGS
    schedule = schedule or DEFAULT_SCHEDULE_CONFIG
    snapshot_path = snapshot_path or DEFAULT_OUTCOME_SNAPSHOT_PATH

    # Start background listeners for the live feeds this strategy needs --
    # unless the caller already started them early against this same
    # live_state (see the listeners param above). Done before any of the
    # code below that could raise, and wrapped in the try/finally right
    # after, so listeners already running by the time this function was
    # called can never leak regardless of where this function exits.
    if listeners is None:
        listeners = start_market_listeners(
            live_state,
            config,
            required_feeds,
            price_service,
            listener_config,
        )

    try:
        # The window immediately before this new session -- the most recent
        # one that could possibly have been recorded by now.
        most_recent_start_ts = live_state.market_window_start - config.window_seconds
        history_entries = outcome_catalog.recent_with_start_ts(
            strategy.required_history_depth, most_recent_start_ts=most_recent_start_ts
        )
        live_state.update_market_history(tuple(outcome for _, outcome in history_entries))

        # Only for strategies that actually declared they want this -- printing
        # a catalog snapshot for one that never reads market_history at all
        # (e.g. Polina) would just be noise about a list nobody's using.
        if LiveFeed.MARKET_HISTORY in required_feeds:
            catalog_entries = outcome_catalog.all_with_start_ts(
                most_recent_start_ts=most_recent_start_ts
            )
            # Console-only (print, not log_outcome_event) and capped to the
            # last 10 -- a person watching wants a glance at the history the
            # catalog is currently holding, not the whole list dumped into
            # logs/outcomes.log every session, for every bot.
            recent_entries = catalog_entries[-10:]
            catalog_text = (
                ", ".join(
                    f"{outcome.value.upper()}[{source.value}]: "
                    f"{et_iso_from_seconds(start_ts + config.window_seconds)}"
                    for start_ts, outcome, source in recent_entries
                )
                if recent_entries
                else "(empty)"
            )
            print(
                f"[{bot_id}] Catalog going into {live_state.market_slug}, "
                f"last {len(recent_entries)}: {catalog_text}"
            )

            # UI-only -- see trading/outcome_catalog/ui_snapshot.py for why
            # this needs its own file rather than the Run tab parsing console
            # output; unrelated to the print above, keeps the full list for
            # the Run tab's outcome strip regardless of the console's cap.
            save_outcome_catalog_snapshot(
                catalog_entries, window_seconds=config.window_seconds, path=snapshot_path
            )

        session_state = SessionState(market_slug=live_state.market_slug)

        log_trade_event(
            "Started market session "
            f"{live_state.market_slug} "
            f"({live_state.market_window_start} -> {live_state.market_window_end}) "
            f"timeframe={timeframe.key}",
            event="session_start",
            market_slug=live_state.market_slug,
            window_start=live_state.market_window_start,
            window_end=live_state.market_window_end,
            timeframe=timeframe.key,
        )

        missing_data_reported = False
        last_session_block_reason: str | None = None
        # (status, reason) of the last heartbeat actually logged -- a
        # strategy that only acts once per session (e.g. CandleStreak,
        # which reads market_history once at session start) otherwise
        # logs the exact same "nothing to do" line every evaluate_every_
        # seconds for the rest of the window. Same dedup idiom already
        # used for session_blocked/waiting_for_data above: skip logging
        # when nothing has actually changed since the last line.
        last_heartbeat_log_key: tuple[str, str] | None = None

        # 4. Run heartbeat pulses until the market ends.
        while True:
            now_ts = int(time.time())
            if live_state.is_finished(now_ts):
                break

            # Session rules are the hard gate before heartbeat.
            # If this is blocked, the strategy is not evaluated.
            session_check = check_session_rules(
                live_state=live_state,
                timeframe=timeframe,
                schedule=schedule,
                session_state=session_state,
                max_trades_per_session=trading_settings.max_trades_per_session,
                now_ts=now_ts,
            )

            if not session_check.allowed:
                if session_check.reason != last_session_block_reason:
                    log_trade_event(
                        session_check.reason,
                        event="session_blocked",
                        reason=session_check.reason,
                    )
                    last_session_block_reason = session_check.reason
                missing_data_reported = False

                # Diagnostics only: a trade already fired this session, so
                # the strategy won't be evaluated again -- just keep
                # watching how price_difference moves until the window
                # ends. Does not affect what session_rules allows.
                record_post_entry_tick(
                    live_state=live_state,
                    strategy=strategy,
                    session_state=session_state,
                )

                await asyncio.sleep(evaluate_every_seconds)
                continue

            last_session_block_reason = None

            # ==================================================
            heartbeat_result = await run_heartbeat_once(
                live_state=live_state,
                strategy=strategy,
            )

            if heartbeat_result.status == HeartbeatStatus.WAITING_FOR_DATA:
                if not missing_data_reported:
                    log_trade_event(
                        heartbeat_result.reason,
                        event="waiting_for_data",
                        reason=heartbeat_result.reason,
                    )
                    missing_data_reported = True
            else:
                missing_data_reported = False
                heartbeat_log_key = (heartbeat_result.status.value, heartbeat_result.reason)
                if heartbeat_log_key != last_heartbeat_log_key:
                    snapshot = heartbeat_result.snapshot
                    has_price_difference = snapshot is not None and snapshot.has_price_difference
                    log_trade_event(
                        format_heartbeat_result(heartbeat_result),
                        event="heartbeat",
                        status=heartbeat_result.status.value,
                        reason=heartbeat_result.reason,
                        price_difference=(
                            str(snapshot.price_difference) if has_price_difference else None
                        ),
                        price_to_beat=str(snapshot.price_to_beat) if snapshot else None,
                        trade_count=session_state.trade_count,
                    )
                    last_heartbeat_log_key = heartbeat_log_key

            await execute_trade_signal(
                result=heartbeat_result,
                executor=executor,
                session_state=session_state,
                live_state=live_state,
                arbiter=arbiter,
                balance_service=balance_service,
                bot_id=bot_id,
                strategy=strategy,
            )

            await asyncio.sleep(evaluate_every_seconds)
    finally:
        await listeners.stop()

    return session_state