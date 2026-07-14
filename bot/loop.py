
"""Always-on bot loop.

The loop only decides when to start another market session. It does not evaluate
the strategy itself and does not know how orders work.
"""

import asyncio
import contextlib
import logging
import time
import uuid
from decimal import Decimal
from pathlib import Path

from bot.heartbeat import strategy_live_feeds, strategy_requires_boundary_prep
from bot.logging_setup import log_trade_event
from bot.session import initialize_market_state, run_market_session
from configs.market_config import get_market_config
from configs.timeframe_config import get_timeframe_config
from market.listeners import ListenerConfig
from market.live_feeds import LiveFeed
from market.state import LiveMarketState
from strategies.base import BaseStrategy
from strategies.types import Outcome
from trading.execution import TradeExecutor
from trading.funds import BalanceService, PortfolioBank, TradingSlotArbiter
from trading.outcome_catalog import (
    OutcomeCatalog,
    backfill_outcome_catalog,
    retry_catalog_gaps,
)
from trading.outcome_catalog.ui_snapshot import (
    DEFAULT_OUTCOME_SNAPSHOT_PATH,
    save_outcome_catalog_snapshot,
)
from trading.outcome_resolution import resolve_session_outcome
from trading.pending_resolution import retry_pending_resolutions
from trading.risk_rules import check_loss_limit, update_risk_state_after_session
from trading.risk_state import RiskState
from trading.schedule import ScheduleConfig
from trading.session_state import SessionState
from trading.settings import TradingSettings
from trading.trade_history import SessionRecord, TradeHistory, compute_pnl_usd

logger = logging.getLogger(__name__)


async def run_bot_loop(
    *,
    market_key: str,
    strategy: BaseStrategy,
    evaluate_every_seconds: float,
    listener_config: ListenerConfig,
    executor: TradeExecutor,
    trade_history: TradeHistory,
    outcome_catalog: OutcomeCatalog,
    arbiter: TradingSlotArbiter,
    balance_service: BalanceService,
    bank: PortfolioBank,
    bot_id: str,
    retry_seconds: float = 5.0,
    strategy_key: str | None = None,
    max_consecutive_losses: int | None = None,
    trading_settings: TradingSettings | None = None,
    schedule: ScheduleConfig | None = None,
    snapshot_path: Path | None = None,
) -> None:
    """Keep starting market sessions until the process is cancelled.

    For sessions that must wait for a clean boundary instead of joining
    one already in progress -- either because the timeframe itself
    doesn't allow it (TimeframeConfig.allow_join_active_session=False,
    e.g. 5m) or because the active strategy's own required feeds do (see
    strategy_needs_prep below) -- the next window's anchor price can only
    be captured in a short window around its boundary. If preparing for
    it only started once the current session fully tore down, that
    window would usually already be gone -- so preparation for the next
    session starts in the background as soon as the current one starts,
    not after it ends.

    bot_id/strategy_key/trading_settings/schedule/snapshot_path identify
    and configure this bot instance in a multi-bot process (see trading/
    instances.py) -- all default to None/singletons, reproducing today's
    single-bot behavior for main.py's CLI-override path. bot_id also
    becomes part of every SessionRecord this loop appends, so the ledger
    (shared across bots) can tell whose session was whose.

    arbiter/balance_service are shared across every bot in the process
    (see trading/funds.py) -- this loop only ever calls them, it never
    constructs them. max_consecutive_losses is this bot's own circuit-
    breaker limit (RiskState itself stays per-bot, created fresh below);
    the wallet floor/ceiling that used to live in this same check is now
    global, via balance_service.check_global_risk().
    """
    if retry_seconds <= 0:
        raise ValueError("retry_seconds must be greater than 0")

    config = get_market_config(market_key)
    timeframe = get_timeframe_config(config.timeframe_key)
    risk_state = RiskState()

    # Only strategies that declare LiveFeed.MARKET_HISTORY get anything
    # written into outcome_catalog at all -- same declarative mechanism
    # every other data need goes through (see strategies/base.py::
    # BaseStrategy.required_live_feeds). Computed once: it can't change
    # mid-process, since the strategy instance doesn't either.
    wants_history = LiveFeed.MARKET_HISTORY in strategy_live_feeds(strategy)

    # Whether the active strategy needs a real anchor price at a window's
    # own exact start (see market/live_feeds.py::
    # FEEDS_REQUIRING_BOUNDARY_PREP) -- independent of wants_history even
    # though both currently key off MARKET_HISTORY, since a future feed
    # could need one without the other. This is what lets any timeframe
    # (not just 5m) take the RTDS boundary-prep path in bot/session.py::
    # initialize_market_state() when the strategy actually needs it.
    strategy_needs_prep = strategy_requires_boundary_prep(strategy)

    # One-time, startup-only Gamma seed for outcome_catalog (see trading/
    # outcome_backfill.py) -- never repeated, even across the live_state=
    # None retry path below, and independent of whichever timeframe this
    # is: it only needs already-closed Gamma slugs, not a live RTDS chain.
    catalog_backfilled = False

    live_state: LiveMarketState | None = None
    last_risk_block_reason: str | None = None

    while True:
        # Risk circuit breaker: checked once per session-start attempt, not
        # per heartbeat -- see trading/risk_rules.py for why this is a
        # separate, coarser layer from trading/session_rules.py. Two
        # independent checks, in the same order as the single combined
        # function this replaced: the shared wallet's floor/ceiling first
        # (global, via balance_service's cached balance), then this bot's
        # own consecutive-loss streak.
        wallet_check = await balance_service.check_global_risk()
        risk_check = (
            wallet_check
            if not wallet_check.allowed
            else check_loss_limit(risk_state, max_consecutive_losses)
        )
        if not risk_check.allowed:
            if risk_check.reason != last_risk_block_reason:
                log_trade_event(
                    risk_check.reason,
                    event="risk_stopped",
                    reason=risk_check.reason,
                )
                last_risk_block_reason = risk_check.reason
            # Discard any already-prepared state -- by the time the risk
            # rules allow trading again, that window will be long gone.
            live_state = None
            await asyncio.sleep(retry_seconds)
            continue
        last_risk_block_reason = None

        # Fixes up any earlier session that couldn't be confirmed at the
        # time (Gamma hadn't settled it yet) -- see trading/outcome_
        # resolution.py and trading/pending_resolution.py for why this is a
        # retry instead of a guess. No-op, no network calls, if nothing's
        # pending. Purely for the persisted ledger (Stats tab) and the
        # strategy's own on_session_resolved() notification -- unrelated to
        # outcome_catalog, which is fed independently from our own anchor-
        # price captures (see bot/session.py::initialize_market_state).
        await retry_pending_resolutions(
            trade_history,
            bot_id=bot_id,
            strategy=strategy,
            market_key=market_key,
            bank=bank,
        )

        # Patches any catalog entry a missed RTDS anchor capture left as
        # Outcome.NONE (see trading/outcome_catalog/gap_repair.py) -- same
        # "no-op, no network calls, if nothing's pending" shape as the
        # ledger retry just above. Only meaningful once this bot's own
        # catalog actually has entries, i.e. the same wants_history gate
        # backfill_outcome_catalog() uses below.
        if wants_history:
            await retry_catalog_gaps(outcome_catalog, config)

        next_state_task: asyncio.Task[LiveMarketState] | None = None
        try:
            if live_state is None:
                live_state = await initialize_market_state(
                    market_key,
                    listener_config=listener_config,
                    outcome_catalog=outcome_catalog if wants_history else None,
                    require_boundary_prep=strategy_needs_prep,
                    snapshot_path=snapshot_path,
                )

                if wants_history and not catalog_backfilled:
                    backfilled_entries = await backfill_outcome_catalog(
                        outcome_catalog,
                        config,
                        before_start_ts=live_state.market_window_start,
                    )

                    # Deliberately just a console line, not a log_outcome_
                    # event -- capped to the last 10 so it's still useful
                    # to glance at without dumping the whole backfilled
                    # list, and never written to logs/outcomes.log (was
                    # noise nobody wanted to keep, especially with several
                    # bots each doing their own backfill at startup). A
                    # person watching the console (or the UI's merged Run
                    # tab log, which reads this same process's stdout --
                    # see ui/bot_process.py) still sees it live.
                    recent_backfilled = backfilled_entries[-10:]
                    recent_text = (
                        ", ".join(
                            f"{outcome.value.upper()}[gamma]"
                            for _, outcome in recent_backfilled
                        )
                        if recent_backfilled
                        else "(empty)"
                    )
                    print(
                        f"[{bot_id}] History catalog ready (Gamma backfill complete), "
                        f"last {len(recent_backfilled)}: {recent_text}"
                    )

                    if backfilled_entries:
                        # UI-only -- see bot/session.py's own matching
                        # call for why this can't just wait for the next
                        # run_market_session() snapshot write.
                        save_outcome_catalog_snapshot(
                            outcome_catalog.all_with_start_ts(
                                most_recent_start_ts=backfilled_entries[-1][0]
                            ),
                            window_seconds=config.window_seconds,
                            path=snapshot_path or DEFAULT_OUTCOME_SNAPSHOT_PATH,
                        )

                    catalog_backfilled = True

            if not timeframe.allow_join_active_session or strategy_needs_prep:
                next_state_task = asyncio.create_task(
                    initialize_market_state(
                        market_key,
                        target_start_ts=live_state.market_window_end,
                        listener_config=listener_config,
                        outcome_catalog=outcome_catalog if wants_history else None,
                        require_boundary_prep=strategy_needs_prep,
                        snapshot_path=snapshot_path,
                    ),
                    name=f"{market_key} next-window prep",
                )

            session_state = await run_market_session(
                market_key=market_key,
                strategy=strategy,
                evaluate_every_seconds=evaluate_every_seconds,
                listener_config=listener_config,
                executor=executor,
                live_state=live_state,
                outcome_catalog=outcome_catalog,
                arbiter=arbiter,
                balance_service=balance_service,
                bot_id=bot_id,
                trading_settings=trading_settings,
                schedule=schedule,
                snapshot_path=snapshot_path,
            )

            resolved_outcome = await resolve_session_outcome(
                market_slug=live_state.market_slug,
            )

            update_risk_state_after_session(
                risk_state=risk_state,
                session_state=session_state,
                resolved_outcome=resolved_outcome,
            )

            won, profit_usd = _resolve_trade_result(session_state, resolved_outcome)
            if profit_usd is not None:
                bank.record_realized_pnl(profit_usd)

            _record_session_history(
                trade_history=trade_history,
                session_state=session_state,
                resolved_outcome=resolved_outcome,
                won=won,
                profit_usd=profit_usd,
                bot_id=bot_id,
                strategy_key=strategy_key,
                market_key=market_key,
            )

            note = strategy.on_session_resolved(
                traded=session_state.entry is not None,
                won=won,
                amount_usd=(
                    session_state.entry.amount_usd if session_state.entry is not None else None
                ),
                profit_usd=profit_usd,
                outcome=(
                    session_state.entry.outcome if session_state.entry is not None else None
                ),
            )
            if note is not None:
                log_trade_event(note, event="strategy_state", reason=note)

            # Give up the shared trading slot once this bot's own cycle is
            # actually done (see strategies/base.py::BaseStrategy.
            # has_open_trade_cycle) -- a no-op if this bot never held it
            # (a blocked bot's session always ends here too). A strategy
            # still mid-recovery (e.g. CandleStreak doubling) keeps the
            # slot into its next session instead.
            if arbiter.holder_id() == bot_id and not strategy.has_open_trade_cycle:
                await arbiter.release(bot_id)
                log_trade_event("Trading slot released", event="slot_released")

            live_state = await next_state_task if next_state_task is not None else None

        except asyncio.CancelledError:
            await _discard(next_state_task)
            raise
        except Exception:
            # A network/API problem should not kill the whole bot during testing.
            logger.exception("Market session failed; retrying soon")
            await _discard(next_state_task)
            live_state = None
            await asyncio.sleep(retry_seconds)


async def _discard(task: "asyncio.Task[LiveMarketState] | None") -> None:
    """Cancel a background next-window prep task we're no longer going to use."""
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


def _resolve_trade_result(
    session_state: SessionState, resolved_outcome: Outcome | None
) -> tuple[bool | None, Decimal | None]:
    """Won/profit for the trade this session placed, if any -- computed once
    and shared by _record_session_history() and the strategy's
    on_session_resolved() hook below, rather than each recomputing it.
    """
    entry = session_state.entry
    if entry is None or resolved_outcome is None:
        return None, None

    won = resolved_outcome == entry.outcome
    profit_usd = compute_pnl_usd(
        entry_price=entry.entry_price, amount_usd=entry.amount_usd, won=won
    )
    return won, profit_usd


def _record_session_history(
    *,
    trade_history: TradeHistory,
    session_state: SessionState,
    resolved_outcome: Outcome | None,
    won: bool | None,
    profit_usd: Decimal | None,
    bot_id: str | None,
    strategy_key: str | None,
    market_key: str,
) -> None:
    """Append one SessionRecord for the session that just ended -- every
    session, traded or not, so the Stats tab can show "how many sessions
    ran" as well as "how many actually traded."

    Independent of update_risk_state_after_session() above -- neither reads
    the other's state. Both just happen to share the same resolved_outcome,
    from trading/outcome_resolution.py, computed once by the caller.

    Every record gets a fresh record_id -- see trading/trade_history.py's
    SessionRecord docstring for why update_resolved_outcome() matches on
    this rather than market_slug once bot identity exists.
    """
    record_id = uuid.uuid4().hex
    entry = session_state.entry
    if entry is None:
        trade_history.add(
            SessionRecord(
                market_slug=session_state.market_slug,
                resolved_at_ms=time.time_ns() // 1_000_000,
                traded=False,
                resolved_outcome=resolved_outcome,
                bot_id=bot_id,
                strategy_key=strategy_key,
                market_key=market_key,
                record_id=record_id,
            )
        )
        return

    trade_history.add(
        SessionRecord(
            market_slug=session_state.market_slug,
            resolved_at_ms=time.time_ns() // 1_000_000,
            traded=True,
            outcome_held=entry.outcome,
            resolved_outcome=resolved_outcome,
            won=won,
            entry_price=entry.entry_price,
            amount_usd=entry.amount_usd,
            pnl_usd=profit_usd,
            bot_id=bot_id,
            strategy_key=strategy_key,
            market_key=market_key,
            record_id=record_id,
        )
    )
