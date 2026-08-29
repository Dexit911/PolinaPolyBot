"""After a market session ends: resolve its outcome and update every
downstream that depends on it.

Split out of bot/loop.py -- settle_session() is the one entry point
bot/runner.py calls once run_market_session() returns, so the always-on
loop itself doesn't have to know how a resolved outcome turns into a risk-
state update, each wallet's own bank credit, a ledger row per wallet, and
a strategy notification.
"""

import time
import uuid
from collections.abc import Mapping
from decimal import Decimal

from bot.logging_setup import log_trade_event
from strategies.base import BaseStrategy
from strategies.types import Outcome
from trading.outcome_resolution import resolve_session_outcome
from trading.profiles import ProfileRuntime
from trading.risk_rules import update_risk_state_after_session
from trading.risk_state import RiskState
from trading.session_state import EntryContext, SessionState
from trading.trade_history import (
    SessionRecord,
    TradeHistory,
    compute_pnl_usd,
    compute_pnl_usd_from_exit,
)


async def settle_session(
    *,
    session_state: SessionState,
    risk_state: RiskState,
    trade_history: TradeHistory,
    profile_runtimes: Mapping[str, ProfileRuntime],
    strategy: BaseStrategy,
    bot_id: str,
    strategy_key: str | None,
    market_key: str,
) -> None:
    """Resolve the session that just ended and fan the result out to this
    bot's risk state, each wallet that filled's own bank/live_loss_guard,
    the persisted ledger (one row per wallet that filled), and the
    strategy's own cross-session hook.

    session_state.market_slug is used for resolution rather than threading
    live_state through too -- run_market_session() already builds
    session_state from live_state.market_slug, so they're always the same
    value.
    """
    resolved_outcome = await resolve_session_outcome(
        market_slug=session_state.market_slug,
    )

    update_risk_state_after_session(
        risk_state=risk_state,
        session_state=session_state,
        resolved_outcome=resolved_outcome,
    )

    # resolved_outcome is one shared value for the whole session -- either
    # every wallet's fill is still pending or none of them are, never a
    # mix. won is therefore the same for every entry too (they all share
    # the same held outcome, see EntryContext's own docstring); only
    # profit_usd/amount_usd need summing across wallets.
    total_amount_usd = Decimal("0")
    total_profit_usd: Decimal | None = None if resolved_outcome is None else Decimal("0")
    any_won: bool | None = None

    for profile_id, entry in session_state.entries.items():
        if profile_id in session_state.closed_early:
            # Already settled by settle_bracket_fill() below -- crediting
            # it again here from resolved_outcome would double-count a
            # position that already closed via its own resting sell.
            continue
        won, profit_usd = _resolve_wallet_result(entry, resolved_outcome)
        total_amount_usd += entry.amount_usd
        any_won = won
        if profit_usd is not None:
            profile_runtimes[profile_id].bank.record_realized_pnl(profit_usd)
            assert total_profit_usd is not None
            total_profit_usd += profit_usd

        # Process-wide per wallet, not this bot's own risk_state -- see
        # trading/funds::LiveLossGuard. A no-op when that wallet's
        # switch_to_paper_after_losses is off or it isn't running live to
        # begin with. market_slug is this guard's session_id -- see its
        # own docstring for why (unique per window per bot, and what
        # keeps this Gamma-confirmed call from double-counting a loss
        # bot/runner.py's RTDS-derived record_fast_loss() already
        # claimed).
        profile_runtimes[profile_id].live_loss_guard.record_session(
            session_state.market_slug, won=won
        )

        _record_wallet_history(
            trade_history=trade_history,
            session_state=session_state,
            profile_id=profile_id,
            entry=entry,
            resolved_outcome=resolved_outcome,
            won=won,
            profit_usd=profit_usd,
            bot_id=bot_id,
            strategy_key=strategy_key,
            market_key=market_key,
        )

    if not session_state.entries:
        _record_untraded_history(
            trade_history=trade_history,
            session_state=session_state,
            resolved_outcome=resolved_outcome,
            bot_id=bot_id,
            strategy_key=strategy_key,
            market_key=market_key,
        )

    any_entry = session_state.any_entry
    note = strategy.on_session_resolved(
        traded=any_entry is not None,
        won=any_won,
        amount_usd=total_amount_usd if any_entry is not None else None,
        profit_usd=total_profit_usd if any_entry is not None else None,
        outcome=any_entry.outcome if any_entry is not None else None,
    )
    if note is not None:
        log_trade_event(note, event="strategy_state", reason=note)


async def settle_bracket_fill(
    *,
    session_state: SessionState,
    profile_id: str,
    entry: EntryContext,
    exit_price: Decimal,
    close_reason: str,
    trade_history: TradeHistory,
    profile_runtimes: Mapping[str, ProfileRuntime],
    bot_id: str | None,
    strategy_key: str | None,
    market_key: str,
) -> None:
    """One wallet's position closed early -- a take-profit or stop-loss
    resting sell filled (trading/orders/bracket.py) -- instead of holding
    to market resolution. The other way a session's entry can close,
    parallel to settle_session() above but discovered and settled per
    wallet, per leg, as soon as bot/session/run.py's resting-order tracker
    reports the fill, rather than once for the whole session.

    Marks profile_id in session_state.closed_early so settle_session()
    (called once, later, when the whole session ends) skips this wallet
    instead of crediting it a second time from resolved_outcome.

    Does not touch trading/risk_rules.py's per-bot consecutive-loss
    breaker (that's still driven by settle_session()'s resolved_outcome
    comparison) or BaseStrategy.on_session_resolved() -- a bracket-closed
    entry is deliberately left out of settle_session()'s own aggregates
    now that this function has already settled it. Reconciling what an
    early exit should mean for those two strategy-level hooks is left to
    whichever strategy actually uses brackets (e.g. the "Nastradamus"
    follow-up), since that's a strategy-semantics decision, not something
    this generic infra should decide unasked.
    """
    profit_usd = compute_pnl_usd_from_exit(
        entry_price=entry.entry_price, exit_price=exit_price, amount_usd=entry.amount_usd
    )
    won = exit_price > entry.entry_price

    profile_runtimes[profile_id].bank.record_realized_pnl(profit_usd)
    profile_runtimes[profile_id].live_loss_guard.record_session(
        session_state.market_slug, won=won
    )
    session_state.mark_closed_early(profile_id)

    trade_history.add(
        SessionRecord(
            market_slug=session_state.market_slug,
            resolved_at_ms=time.time_ns() // 1_000_000,
            traded=True,
            outcome_held=entry.outcome,
            resolved_outcome=None,
            won=won,
            entry_price=entry.entry_price,
            amount_usd=entry.amount_usd,
            pnl_usd=profit_usd,
            bot_id=bot_id,
            strategy_key=strategy_key,
            market_key=market_key,
            record_id=uuid.uuid4().hex,
            profile_id=profile_id,
            entered_at_ms=entry.entered_at_ms,
            exit_price=exit_price,
            close_reason=close_reason,
        )
    )

    log_trade_event(
        f"Bracket fill settled for wallet {profile_id}: {close_reason} at "
        f"{exit_price}, pnl_usd={profit_usd}",
        event="bracket_settled",
        profile_id=profile_id,
        close_reason=close_reason,
        exit_price=str(exit_price),
        pnl_usd=str(profit_usd),
    )


def _resolve_wallet_result(
    entry: EntryContext, resolved_outcome: Outcome | None
) -> tuple[bool | None, Decimal | None]:
    """Won/profit for one wallet's fill, if the outcome is known yet --
    computed once and shared by _record_wallet_history() and the
    per-wallet bank/live_loss_guard credit above, rather than each
    recomputing it.
    """
    if resolved_outcome is None:
        return None, None

    won = resolved_outcome == entry.outcome
    profit_usd = compute_pnl_usd(entry_price=entry.entry_price, amount_usd=entry.amount_usd, won=won)
    return won, profit_usd


def _record_wallet_history(
    *,
    trade_history: TradeHistory,
    session_state: SessionState,
    profile_id: str,
    entry: EntryContext,
    resolved_outcome: Outcome | None,
    won: bool | None,
    profit_usd: Decimal | None,
    bot_id: str | None,
    strategy_key: str | None,
    market_key: str,
) -> None:
    """Append one SessionRecord for one wallet's fill this session --
    every record gets a fresh record_id (see trading/trade_history.py's
    SessionRecord docstring for why update_resolved_outcome() matches on
    this rather than market_slug once bot identity exists) so N wallets
    filling the same signal never collide, and trading/pending_
    resolution.py can retry each one independently.
    """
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
            record_id=uuid.uuid4().hex,
            profile_id=profile_id,
            entered_at_ms=entry.entered_at_ms,
        )
    )


def _record_untraded_history(
    *,
    trade_history: TradeHistory,
    session_state: SessionState,
    resolved_outcome: Outcome | None,
    bot_id: str | None,
    strategy_key: str | None,
    market_key: str,
) -> None:
    """One record for a session where no wallet filled -- every session,
    traded or not, so the Stats tab can show "how many sessions ran" as
    well as "how many actually traded."
    """
    trade_history.add(
        SessionRecord(
            market_slug=session_state.market_slug,
            resolved_at_ms=time.time_ns() // 1_000_000,
            traded=False,
            resolved_outcome=resolved_outcome,
            bot_id=bot_id,
            strategy_key=strategy_key,
            market_key=market_key,
            record_id=uuid.uuid4().hex,
        )
    )
