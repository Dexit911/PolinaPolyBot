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
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from bot.diagnostics import record_post_entry_tick
from bot.heartbeat import (
    HeartbeatStatus,
    run_heartbeat_once,
    strategy_live_feeds,
    strategy_peer_market_keys,
)
from bot.logging_setup import log_trade_event
from bot.session.execute_signal import execute_trade_signal
from bot.session.formatting import format_heartbeat_result
from bot.session.resting_orders import (
    cleanup_unfilled_orders,
    gather_open_handles,
    handle_resting_order_events,
)
from configs.market_config import get_market_config
from configs.schedule_config import DEFAULT_SCHEDULE_CONFIG
from configs.timeframe_config import get_timeframe_config
from configs.trading_config import DEFAULT_TRADING_SETTINGS
from market.api import et_iso_from_seconds
from market.listeners import ListenerConfig, start_market_listeners
from market.live_feeds import LiveFeed
from market.state import LiveMarketState
from strategies.base import BaseStrategy
from trading.outcome_catalog import OutcomeCatalog
from trading.outcome_catalog.ui_snapshot import (
    DEFAULT_OUTCOME_SNAPSHOT_PATH,
    save_outcome_catalog_snapshot,
)
from trading.orders.bracket import BracketManager
from trading.orders.tracker import RestingOrderTracker
from trading.profiles import ProfileRuntime
from trading.schedule import ScheduleConfig
from trading.session_rules import check_session_rules
from trading.session_state import SessionState
from trading.settings import TradingSettings
from trading.trade_history import TradeHistory

if TYPE_CHECKING:
    from market.market_book_hub import MarketBookHub
    from market.price_service import PriceService


async def run_market_session(
    *,
    market_key: str,
    strategy: BaseStrategy,
    evaluate_every_seconds: float,
    listener_config: ListenerConfig,
    price_service: "PriceService",
    market_book_hub: "MarketBookHub | None" = None,
    live_state: LiveMarketState,
    outcome_catalog: OutcomeCatalog,
    profile_runtimes: Mapping[str, ProfileRuntime],
    bot_id: str,
    trade_history: TradeHistory,
    strategy_key: str | None = None,
    trading_settings: TradingSettings | None = None,
    schedule: ScheduleConfig | None = None,
    snapshot_path: Path | None = None,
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

    trade_history/strategy_key are needed here (not just by bot/
    settlement.py::settle_session, called after this returns) because a
    resting-order bracket fill (trading/orders/bracket.py) has to be
    settled the moment it's discovered, mid-session -- see settle_
    bracket_fill() and bot/session/resting_orders.py.

    Returns the session's final SessionState so the caller can see what (if
    anything) got traded -- e.g. bot/settlement.py uses session_state.
    any_entry to resolve win/loss for the risk circuit breaker (trading/
    risk_rules.py), and iterates session_state.entries for each wallet's
    own fill.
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

    # 3. Start background listeners for the live feeds this strategy needs.
    listeners = start_market_listeners(
        live_state,
        config,
        required_feeds,
        price_service,
        listener_config,
        market_book_hub=market_book_hub,
        peer_market_keys=strategy_peer_market_keys(strategy),
    )

    # Resting (GTC) order lifecycle -- see trading/orders/ and bot/
    # session/resting_orders.py. A no-op every tick for any strategy that
    # never places a GTC order (gather_open_handles() returns empty, so
    # tracker.poll() is never even called).
    resting_order_tracker = RestingOrderTracker()
    bracket_manager = BracketManager()

    try:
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

            # Poll any resting orders every tick, regardless of whether
            # session_check below allows a *new* signal this tick -- a
            # trade already fired this session (blocking further
            # evaluation) is exactly the case where a resting entry or
            # bracket leg is most likely to be sitting open right now.
            open_handles = gather_open_handles(session_state)
            if open_handles:
                fill_events = await resting_order_tracker.poll(
                    handles=open_handles,
                    executors={pid: rt.executor for pid, rt in profile_runtimes.items()},
                )
                if fill_events:
                    await handle_resting_order_events(
                        events=fill_events,
                        session_state=session_state,
                        profile_runtimes=profile_runtimes,
                        strategy=strategy,
                        bracket_manager=bracket_manager,
                        trade_history=trade_history,
                        bot_id=bot_id,
                        strategy_key=strategy_key,
                        market_key=market_key,
                        now_ms=int(time.time() * 1000),
                    )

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
                session_state=session_state,
                live_state=live_state,
                profile_runtimes=profile_runtimes,
                bot_id=bot_id,
                strategy=strategy,
            )

            await asyncio.sleep(evaluate_every_seconds)

        # Window ended -- cancel whatever's still resting rather than let
        # it ride into the next session. See cleanup_unfilled_orders()'s
        # own docstring for what happens to an entry that filled but
        # whose bracket never did (falls back to hold-to-resolution, not
        # a forced flatten).
        await cleanup_unfilled_orders(
            session_state=session_state,
            profile_runtimes=profile_runtimes,
            strategy=strategy,
            bracket_manager=bracket_manager,
        )
    finally:
        await listeners.stop()
        await resting_order_tracker.close()

    return session_state