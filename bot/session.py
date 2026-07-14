"""Bot session initialization.

Easy idea:
    A bot session is one active Polymarket slug/window.

This file owns one market session:
    - find the current market slug
    - get up/down token IDs
    - get price_to_beat
    - create LiveMarketState
    - start live listeners
    - run heartbeat pulses until the market ends

What it should not do:
    - choose the next market forever
    - place orders
"""

import asyncio
import time
from decimal import Decimal
from pathlib import Path

import aiohttp

from bot.diagnostics import record_post_entry_tick
from bot.heartbeat import (
    HeartbeatResult,
    HeartbeatStatus,
    run_heartbeat_once,
    strategy_live_feeds,
)
from bot.logging_setup import log_outcome_event, log_trade_event
from bot.windows import next_or_current_window_start, prepare_time_for_start, seconds_until
from configs.market_config import DEFAULT_MARKET_KEY, MarketConfig, get_market_config
from configs.schedule_config import DEFAULT_SCHEDULE_CONFIG
from configs.timeframe_config import get_timeframe_config
from configs.trading_config import DEFAULT_TRADING_SETTINGS
from market.api import REQUEST_TIMEOUT, et_iso_from_seconds, to_decimal
from market.gamma import (
    find_current_market,
    get_market_for_start,
    get_outcome_tokens,
)
from market.listeners import ListenerConfig, start_market_listeners
from market.live_feeds import LiveFeed
from market.price_to_beat import get_price_to_beat, get_price_to_beat_from_rtds
from market.state import LiveMarketState, MarketSnapshot
from strategies.base import BaseStrategy
from strategies.types import Outcome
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


async def initialize_market_state(
    market: str | MarketConfig = DEFAULT_MARKET_KEY,
    target_start_ts: int | None = None,
    *,
    listener_config: ListenerConfig | None = None,
    outcome_catalog: OutcomeCatalog | None = None,
    require_boundary_prep: bool = False,
    snapshot_path: Path | None = None,
) -> LiveMarketState:

    """Create the fixed starting state for one market session.

    Two independent reasons can require waiting for the next clean
    boundary and capturing its anchor price live via RTDS, instead of
    just finding whatever market is currently active via REST:

    - TimeframeConfig.allow_join_active_session=False (currently only
      5m) -- the REST price-to-beat endpoint is unreliable right at
      window start for that timeframe specifically, regardless of what
      any strategy needs.
    - require_boundary_prep=True -- the active strategy declared a tool
      that needs a real anchor price at a window's own exact start (see
      market/live_feeds.py::FEEDS_REQUIRING_BOUNDARY_PREP and bot/
      heartbeat.py::strategy_requires_boundary_prep()) -- independent of
      timeframe, decided by bot/loop.py from the strategy's own required
      feeds.

    Either one is enough to take the RTDS path below. target_start_ts
    controls which boundary: pass None to target whatever boundary is
    next relative to now, or pass a known future boundary (e.g. bot/
    loop.py preparing the next session while the current one is still
    running) to prepare for that one specifically -- the wait below simply
    sleeps until it's time, however far off that is.

    outcome_catalog is optional, and only meaningful when the RTDS path
    below actually runs -- pass one (built only when the active strategy
    actually declares it needs history, see bot/loop.py) to also feed
    this window's captured anchor price into it. That single call is the
    entire write path for trading/outcome_catalog.py::OutcomeCatalog: two
    consecutive anchor prices are all it needs to compute the window
    between them's real outcome, with no Gamma call involved at all.
    """
    config = get_market_config(market)
    timeframe = get_timeframe_config(config.timeframe_key)
    connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300)

    price_to_beat: Decimal | None = None

    if not timeframe.allow_join_active_session or require_boundary_prep:
        if target_start_ts is None:
            target_start_ts = next_or_current_window_start(
                int(time.time()), config.window_seconds
            )
        prepare_at = prepare_time_for_start(
            target_start_ts, timeframe.prepare_seconds_before_start
        )
        wait_seconds = seconds_until(prepare_at, int(time.time()))
        log_trade_event(
            f"Waiting for next {config.key} window boundary at "
            f"{target_start_ts}; preparing in {wait_seconds}s",
            event="waiting_for_boundary",
            target_start_ts=target_start_ts,
            wait_seconds=wait_seconds,
        )
        await asyncio.sleep(wait_seconds)

        price_to_beat, anchor_ts = await get_price_to_beat_from_rtds(
            config,
            listener_config or ListenerConfig(),
            target_start_ts,
        )
        log_trade_event(
            f"Anchor price captured: {price_to_beat} at {anchor_ts}",
            event="anchor_captured",
            price=str(price_to_beat),
            timestamp_ms=anchor_ts,
        )

        if outcome_catalog is not None:
            resolved_entries = outcome_catalog.record_anchor_price(
                start_ts=target_start_ts, price=price_to_beat
            )
            for resolved_start_ts, resolved_outcome, resolved_source in resolved_entries:
                log_outcome_event(
                    f"Catalog: outcome computed: {resolved_outcome.value.upper()} for "
                    f"window ending "
                    f"{et_iso_from_seconds(resolved_start_ts + config.window_seconds)}",
                    event="outcome_computed",
                    market_slug=config.slug_for_start(resolved_start_ts),
                    outcome=resolved_outcome.value,
                    window_start_ts=resolved_start_ts,
                    source=resolved_source.value,
                )

            if resolved_entries:
                # UI-only, same reasoning as run_market_session's own
                # snapshot write below -- this can resolve new entries
                # mid-session (the background next-window prep task also
                # calls initialize_market_state()), which would otherwise
                # leave the Run tab's outcome strip refreshing against a
                # snapshot file that's a whole session stale.
                save_outcome_catalog_snapshot(
                    outcome_catalog.all_with_start_ts(
                        most_recent_start_ts=resolved_entries[-1][0]
                    ),
                    window_seconds=config.window_seconds,
                    path=snapshot_path or DEFAULT_OUTCOME_SNAPSHOT_PATH,
                )

    async with aiohttp.ClientSession(
        timeout=REQUEST_TIMEOUT,
        connector=connector,
    ) as session:
        if target_start_ts is None:
            market_data, market_start_ts, _server_time = await find_current_market(
                session,
                config,
            )
        else:
            market_data, market_start_ts, _server_time = await get_market_for_start(
                session,
                config,
                target_start_ts,
            )

        tokens, _gamma_prices = get_outcome_tokens(market_data)

        if price_to_beat is None:
            ptb = await get_price_to_beat(session, market_start_ts, config)
            price_to_beat = to_decimal(ptb["price_to_beat"], "price_to_beat")

    assert price_to_beat is not None

    return LiveMarketState(
        market_slug=str(market_data.get("_resolved_slug") or market_data.get("slug")),
        price_to_beat=price_to_beat,
        market_window_start=market_start_ts,
        market_window_end=market_start_ts + config.window_seconds,
        up_token_id=tokens["up"],
        down_token_id=tokens["down"],
    )

# HELPER FOR PRINTS
def _format_heartbeat_result(result: HeartbeatResult) -> str:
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
def _ask_price_for_outcome(snapshot: MarketSnapshot, outcome: Outcome) -> Decimal | None:
    return snapshot.up_best_ask if outcome == Outcome.UP else snapshot.down_best_ask


async def _execute_trade_signal(
    *,
    result: HeartbeatResult,
    executor: TradeExecutor,
    session_state: SessionState,
    live_state: LiveMarketState,
    arbiter: TradingSlotArbiter,
    balance_service: BalanceService,
    bot_id: str,
    strategy: BaseStrategy,
) -> None:
    if not result.has_trade_signal:
        return

    if result.strategy_result is None or result.strategy_result.order is None:
        return

    order = result.strategy_result.order
    snapshot = result.snapshot
    if snapshot is None:
        return

    entry_ask_price = _ask_price_for_outcome(snapshot, order.outcome)

    # Buy slippage: only blocks the trade if the ask has dropped past the
    # allowance since the strategy decided -- a rise never blocks it, no
    # matter how large. This can't be expressed as the order's own price
    # (that can only ever be a ceiling, never a floor -- see
    # strategies/polina.py::PolinaSettings.buy_slippage), so it's checked
    # here, right before submission, against a freshly read current ask.
    if order.buy_slippage is not None:
        current_ask = (
            live_state.up_best_ask if order.outcome == Outcome.UP else live_state.down_best_ask
        )
        if entry_ask_price is None or current_ask is None:
            log_trade_event(
                "Skipping trade: ask price unavailable for buy-slippage check",
                event="trade_skipped",
                reason="buy_slippage_ask_unavailable",
            )
            return

        if current_ask < entry_ask_price - order.buy_slippage:
            log_trade_event(
                f"Skipping trade: {order.outcome.value.upper()} ask dropped from "
                f"{entry_ask_price} to {current_ask}, past buy_slippage {order.buy_slippage}",
                event="trade_skipped",
                reason="buy_slippage",
                entry_ask_price=str(entry_ask_price),
                current_ask=str(current_ask),
                buy_slippage=str(order.buy_slippage),
            )
            return

    # Same idea, on price_difference instead of the ask price: only blocks
    # if the signal itself moved against this outcome past the allowance.
    # UP entered on a positive difference -- blocks if it fell too far.
    # DOWN entered on a negative difference -- blocks if it rose too far
    # (i.e. moved back toward/through zero). Either side moving further in
    # its own favor never blocks, no matter how large.
    if order.price_difference_slippage is not None:
        if live_state.current_price is None:
            log_trade_event(
                "Skipping trade: current price unavailable for "
                "price-difference slippage check",
                event="trade_skipped",
                reason="price_difference_slippage_price_unavailable",
            )
            return

        entry_difference = snapshot.price_difference
        current_difference = live_state.current_price - live_state.price_to_beat
        allowance = order.price_difference_slippage

        breached = (
            current_difference < entry_difference - allowance
            if order.outcome == Outcome.UP
            else current_difference > entry_difference + allowance
        )
        if breached:
            log_trade_event(
                f"Skipping trade: price difference moved from {entry_difference} to "
                f"{current_difference}, past price_difference_slippage {allowance}",
                event="trade_skipped",
                reason="price_difference_slippage",
                entry_difference=str(entry_difference),
                current_difference=str(current_difference),
                price_difference_slippage=str(allowance),
            )
            return

    # Shared-wallet gate: only the bot holding the trading slot may place
    # an order (see trading/funds.py::TradingSlotArbiter). Denied claims
    # skip this window's trade entirely -- never queued -- so a lower-
    # priority bot's history/catalog still keeps updating normally while
    # blocked.
    claim = await arbiter.try_claim(bot_id)
    if not claim.granted:
        log_trade_event(
            f"Skipping trade: trading slot unavailable ({claim.reason})",
            event="slot_blocked",
            reason=claim.reason,
        )
        return

    if claim.reason == "granted":
        # Only a genuinely new grant, not "already holding" (a mid-cycle
        # strategy re-claiming across sessions) -- see trading/funds.py::
        # TradingSlotArbiter.try_claim(). Lets a UI (ui/log_hub.py) derive
        # "who holds the slot right now" from the log stream alone, since
        # the arbiter itself is in-process and never crosses the bot
        # subprocess boundary (see ui/bot_process.py).
        log_trade_event("Trading slot claimed", event="slot_claimed")

    execution_result = await executor.execute(order)

    if execution_result.success:
        # The cache must reflect spent funds immediately, not wait out the
        # rest of BalanceService's TTL window -- the next risk check (this
        # bot's or another's) could otherwise see a stale, too-high balance.
        await balance_service.force_refresh()
        session_state.record_trade(
            outcome=order.outcome,
            # None for strategies that never requested LiveFeed.CURRENT_
            # PRICE -- see MarketSnapshot.has_price_difference and
            # EntryContext.price_difference.
            price_difference=(
                snapshot.price_difference if snapshot.has_price_difference else None
            ),
            entered_at_ms=snapshot.captured_at_ms,
            entry_price=entry_ask_price,
            amount_usd=order.amount_usd,
        )
    elif not strategy.has_open_trade_cycle:
        # A claim that never resulted in a fill must not lock the roster
        # -- release right away rather than waiting for bot/loop.py's
        # post-resolution check. Skipped when the strategy already
        # considers itself mid-cycle (e.g. CandleStreak sets its pending
        # state as part of deciding to bet, before execution is attempted)
        # -- that case releases the normal way, once the cycle actually
        # closes.
        await arbiter.release(bot_id)
        log_trade_event("Trading slot released", event="slot_released")


async def run_market_session(
    *,
    market_key: str,
    strategy: BaseStrategy,
    evaluate_every_seconds: float,
    listener_config: ListenerConfig,
    executor: TradeExecutor,
    live_state: LiveMarketState,
    outcome_catalog: OutcomeCatalog,
    arbiter: TradingSlotArbiter,
    balance_service: BalanceService,
    bot_id: str,
    trading_settings: TradingSettings | None = None,
    schedule: ScheduleConfig | None = None,
    snapshot_path: Path | None = None,
) -> SessionState:
    """Run one market window, using an already-prepared state, until it ends.

    live_state is prepared by the caller (bot/loop.py) rather than here, so
    that preparing the *next* window's state can start in the background
    while this session is still running, instead of only after it ends
    (see initialize_market_state()). That's exactly why live_state.
    market_history is refreshed here, right before anything reads it,
    instead of once back in initialize_market_state(): the previous
    window's anchor-price capture (which is what actually resolves *its*
    outcome in outcome_catalog -- see initialize_market_state()) happens
    right when the current session starts preparing, so this is the
    freshest point market_history can be read from.

    trading_settings/schedule/snapshot_path default to None, which
    reproduces today's single-bot behavior (the DEFAULT_* singletons and
    the shared snapshot file) -- a multi-bot caller (bot/loop.py, from its
    own BotInstance) passes its own per-bot values instead.

    Returns the session's final SessionState so the caller can see what (if
    anything) got traded -- e.g. bot/loop.py uses session_state.entry to
    resolve win/loss for the risk circuit breaker (trading/risk_rules.py).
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
        listener_config,
    )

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
                        _format_heartbeat_result(heartbeat_result),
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

            await _execute_trade_signal(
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
