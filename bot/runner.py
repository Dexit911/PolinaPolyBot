
"""Always-on bot loop.

The loop only decides when to start another market session. It does not evaluate
the strategy itself and does not know how orders work.
"""

import asyncio
import contextlib
import logging
from collections.abc import Mapping
from pathlib import Path

from bot.heartbeat import strategy_live_feeds, strategy_requires_boundary_prep
from bot.logging_setup import log_trade_event
from bot.session import initialize_market_state, run_market_session
from bot.settlement import settle_session
from configs.market_config import get_market_config
from configs.timeframe_config import get_timeframe_config
from market.listeners import ListenerConfig
from market.live_feeds import LiveFeed
from market.market_book_hub import MarketBookHub
from market.price_service import PriceService
from market.state import LiveMarketState
from strategies.base import BaseStrategy
from strategies.types import Outcome
from trading.outcome_catalog import (
    OutcomeCatalog,
    backfill_outcome_catalog,
    retry_catalog_gaps,
)
from trading.outcome_catalog.ui_snapshot import (
    DEFAULT_OUTCOME_SNAPSHOT_PATH,
    save_outcome_catalog_snapshot,
)
from trading.pending_resolution import retry_pending_resolutions
from trading.profiles import ProfileRuntime
from trading.risk_rules import check_loss_limit
from trading.risk_state import RiskState
from trading.schedule import ScheduleConfig
from trading.settings import TradingSettings
from trading.trade_history import TradeHistory

logger = logging.getLogger(__name__)


def _fast_loss_detected(
    *,
    outcome_catalog: OutcomeCatalog,
    just_ended_start_ts: int,
    entry_outcome: Outcome,
) -> bool:
    """Whether trading/outcome_catalog/'s RTDS-derived resolution for the
    window that just ended already shows a loss for entry_outcome (what
    this session actually bet) -- see trading/funds::LiveLossGuard.
    record_fast_loss()'s own docstring for why this is safe to act on
    immediately instead of waiting for Gamma.

    outcome_catalog.recent()'s own staleness check (only returns anything
    if just_ended_start_ts really is the most recently RTDS-resolved
    window) means this naturally returns False -- not a wrong answer --
    whenever the catalog hasn't caught up yet (e.g. a missed anchor
    capture, or this strategy never requested LiveFeed.MARKET_HISTORY at
    all, so the catalog was never fed to begin with): the normal Gamma
    path is always the fallback, this is purely an early add-on.
    """
    fast_outcomes = outcome_catalog.recent(1, most_recent_start_ts=just_ended_start_ts)
    if not fast_outcomes:
        return False
    fast_outcome = fast_outcomes[0]
    return fast_outcome != Outcome.NONE and fast_outcome != entry_outcome


async def run_bot_loop(
    *,
    market_key: str,
    strategy: BaseStrategy,
    evaluate_every_seconds: float,
    listener_config: ListenerConfig,
    price_service: PriceService,
    market_book_hub: MarketBookHub | None = None,
    trade_history: TradeHistory,
    outcome_catalog: OutcomeCatalog,
    profile_runtimes: Mapping[str, ProfileRuntime],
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
    becomes part of every SessionRecord this loop appends (via bot/
    settlement.py), so the ledger (shared across bots) can tell whose
    session was whose.

    profile_runtimes/price_service are shared across every bot in the
    process (see trading/profiles.py and market/price_service.py) -- this
    loop only ever calls them, it never constructs them. Every enabled
    wallet in profile_runtimes applies to this bot; there is no
    per-session gate on any single wallet's balance here (unlike before
    multi-wallet support) -- each wallet's own floor/ceiling is checked
    per-trade, inside bot/session/execute_signal.py's fan-out, since
    there's no longer one wallet a whole session could be gated on.
    price_service is just threaded straight through to
    initialize_market_state()/run_market_session() -- this loop doesn't
    call it directly. max_consecutive_losses is this bot's own circuit-
    breaker limit (RiskState itself stays per-bot, created fresh below) --
    unrelated to any wallet's own floor/ceiling.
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
    # (not just 5m) take the RTDS boundary-prep path in bot/session/
    # prepare.py::initialize_market_state() when the strategy actually
    # needs it.
    strategy_needs_prep = strategy_requires_boundary_prep(strategy)

    # One-time, startup-only Gamma seed for outcome_catalog (see trading/
    # outcome_backfill.py) -- never repeated, even across the live_state=
    # None retry path below, and independent of whichever timeframe this
    # is: it only needs already-closed Gamma slugs, not a live RTDS chain.
    catalog_backfilled = False
    backfill_task: asyncio.Task[None] | None = None

    async def _run_history_backfill(before_start_ts: int) -> None:
        """Seed outcome_catalog from Gamma in the background instead of
        blocking the session about to run on it. Safe because
        market_history is re-read from the catalog fresh at the top of
        every run_market_session (bot/session/run.py) -- a session that
        starts before this finishes just sees an empty/partial history
        (same as CandleStreak reporting "no streak detected"), and every
        session after this completes sees the full one. Without this, a
        cold start (or restart) blocks the *first* session's listeners
        from starting at all until every Gamma call below returns, which
        can eat minutes of a 5m window doing nothing.
        """
        nonlocal catalog_backfilled
        try:
            backfilled_entries = await backfill_outcome_catalog(
                outcome_catalog, config, before_start_ts=before_start_ts
            )
        except Exception:
            # Let the next window's session-start attempt retry the whole
            # backfill, same as today's behavior when the blocking call
            # raised before reaching catalog_backfilled = True.
            catalog_backfilled = False
            logger.exception("History backfill failed; will retry next session")
            return

        recent_backfilled = backfilled_entries[-10:]
        recent_text = (
            ", ".join(
                f"{outcome.value.upper()}[gamma]" for _, outcome in recent_backfilled
            )
            if recent_backfilled
            else "(empty)"
        )
        print(
            f"[{bot_id}] History catalog ready (Gamma backfill complete), "
            f"last {len(recent_backfilled)}: {recent_text}"
        )

        if backfilled_entries:
            save_outcome_catalog_snapshot(
                outcome_catalog.all_with_start_ts(
                    most_recent_start_ts=backfilled_entries[-1][0]
                ),
                window_seconds=config.window_seconds,
                path=snapshot_path or DEFAULT_OUTCOME_SNAPSHOT_PATH,
            )

    live_state: LiveMarketState | None = None
    last_risk_block_reason: str | None = None

    while True:
        # Risk circuit breaker: checked once per session-start attempt, not
        # per heartbeat -- see trading/risk_rules.py for why this is a
        # separate, coarser layer from trading/session_rules.py. Only this
        # bot's own consecutive-loss streak gates starting a session at
        # all -- there's no longer a single wallet's floor/ceiling to gate
        # a whole session on (see module docstring); each wallet's own
        # floor/ceiling is checked per-trade instead, inside bot/session/
        # execute_signal.py's fan-out.
        risk_check = check_loss_limit(risk_state, max_consecutive_losses)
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
        # pending. Updates the persisted ledger (Stats tab), the strategy's
        # own on_session_resolved() notification, and each resolved
        # record's own wallet's bank/live_loss_guard (a real-money loss
        # that was still pending at settle_session() time must still count
        # once Gamma confirms it here) -- unrelated to outcome_catalog,
        # which is fed independently from our own anchor-price captures
        # (see bot/session/prepare.py::initialize_market_state).
        await retry_pending_resolutions(
            trade_history,
            bot_id=bot_id,
            strategy=strategy,
            market_key=market_key,
            banks={pid: rt.bank for pid, rt in profile_runtimes.items()},
            live_loss_guards={pid: rt.live_loss_guard for pid, rt in profile_runtimes.items()},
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
                    price_service=price_service,
                    outcome_catalog=outcome_catalog if wants_history else None,
                    require_boundary_prep=strategy_needs_prep,
                    snapshot_path=snapshot_path,
                )

                if wants_history and not catalog_backfilled:
                    # Set eagerly (not after the task finishes) so the next
                    # loop iteration doesn't fire a second backfill while
                    # this one's still running -- _run_history_backfill
                    # resets it back to False itself if the call fails.
                    catalog_backfilled = True
                    backfill_task = asyncio.create_task(
                        _run_history_backfill(live_state.market_window_start),
                        name=f"{market_key} history backfill",
                    )

            if not timeframe.allow_join_active_session or strategy_needs_prep:
                next_state_task = asyncio.create_task(
                    initialize_market_state(
                        market_key,
                        target_start_ts=live_state.market_window_end,
                        price_service=price_service,
                        outcome_catalog=outcome_catalog if wants_history else None,
                        require_boundary_prep=strategy_needs_prep,
                        snapshot_path=snapshot_path,
                    ),
                    name=f"{market_key} next-window prep",
                )

            # Captured before live_state is reassigned below (to the next
            # window's state) -- this is the just-started session's own
            # window start_ts, needed after next_state_task is awaited to
            # check whether the catalog resolved *this* window's outcome
            # via RTDS in the meantime (see _fast_loss_detected() above).
            just_ended_start_ts = live_state.market_window_start

            session_state = await run_market_session(
                market_key=market_key,
                strategy=strategy,
                evaluate_every_seconds=evaluate_every_seconds,
                listener_config=listener_config,
                price_service=price_service,
                market_book_hub=market_book_hub,
                live_state=live_state,
                outcome_catalog=outcome_catalog,
                profile_runtimes=profile_runtimes,
                bot_id=bot_id,
                trade_history=trade_history,
                strategy_key=strategy_key,
                trading_settings=trading_settings,
                schedule=schedule,
                snapshot_path=snapshot_path,
            )

            await settle_session(
                session_state=session_state,
                risk_state=risk_state,
                trade_history=trade_history,
                profile_runtimes=profile_runtimes,
                strategy=strategy,
                bot_id=bot_id,
                strategy_key=strategy_key,
                market_key=market_key,
            )

            live_state = await next_state_task if next_state_task is not None else None

            # Best-effort early loss signal via RTDS -- only meaningful
            # once next_state_task (if any) has actually run, since that's
            # what captures the next window's anchor price and lets the
            # catalog resolve *this* window's outcome (see trading/
            # outcome_catalog/catalog.py::record_anchor_price). A no-op
            # whenever there's nothing to check: no wallet traded this
            # session, or the catalog hasn't resolved it (yet, or ever,
            # e.g. this strategy never requested history at all). Applies
            # equally to every wallet that filled -- the same losing
            # outcome hits all of them, so each wallet's own guard is fed
            # independently (a wallet with the feature off is a no-op on
            # its own guard, see LiveLossGuard._active()).
            if (
                next_state_task is not None
                and session_state.any_entry is not None
                and _fast_loss_detected(
                    outcome_catalog=outcome_catalog,
                    just_ended_start_ts=just_ended_start_ts,
                    entry_outcome=session_state.any_entry.outcome,
                )
            ):
                for profile_id in session_state.entries:
                    profile_runtimes[profile_id].live_loss_guard.record_fast_loss(
                        session_state.market_slug
                    )

        except asyncio.CancelledError:
            await _discard(next_state_task)
            await _discard(backfill_task)
            raise
        except Exception:
            # A network/API problem should not kill the whole bot during testing.
            logger.exception("Market session failed; retrying soon")
            await _discard(next_state_task)
            live_state = None
            await asyncio.sleep(retry_seconds)


async def _discard(task: "asyncio.Task | None") -> None:
    """Cancel a background task (next-window prep or history backfill) we're no longer going to use."""
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task