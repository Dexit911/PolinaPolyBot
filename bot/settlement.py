"""After a market session ends: resolve its outcome and update every
downstream that depends on it.

Split out of bot/loop.py -- settle_session() is the one entry point
bot/runner.py calls once run_market_session() returns, so the always-on
loop itself doesn't have to know how a resolved outcome turns into a risk-
state update, a bank credit, a ledger row, and a strategy notification.
"""

import time
import uuid
from decimal import Decimal

from bot.logging_setup import log_trade_event
from strategies.base import BaseStrategy
from strategies.types import Outcome
from trading.funds import LiveLossGuard, PortfolioBank
from trading.outcome_resolution import resolve_session_outcome
from trading.risk_rules import update_risk_state_after_session
from trading.risk_state import RiskState
from trading.session_state import SessionState
from trading.trade_history import SessionRecord, TradeHistory, compute_pnl_usd


async def settle_session(
    *,
    session_state: SessionState,
    risk_state: RiskState,
    trade_history: TradeHistory,
    bank: PortfolioBank,
    strategy: BaseStrategy,
    bot_id: str,
    strategy_key: str | None,
    market_key: str,
    live_loss_guard: LiveLossGuard | None = None,
) -> None:
    """Resolve the session that just ended and fan the result out to this
    bot's risk state, the shared bank, the persisted ledger, and the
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

    won, profit_usd = _resolve_trade_result(session_state, resolved_outcome)
    if profit_usd is not None:
        bank.record_realized_pnl(profit_usd)

    # Process-wide, not this bot's own risk_state -- see trading/funds::
    # LiveLossGuard. A no-op when the setting is off or the process isn't
    # running live to begin with. market_slug is this guard's session_id
    # -- see its own docstring for why (unique per window per bot, and
    # what keeps this Gamma-confirmed call from double-counting a loss
    # bot/runner.py's RTDS-derived record_fast_loss() already claimed).
    if live_loss_guard is not None:
        live_loss_guard.record_session(session_state.market_slug, won=won)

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


def _resolve_trade_result(
    session_state: SessionState, resolved_outcome: Outcome | None
) -> tuple[bool | None, Decimal | None]:
    """Won/profit for the trade this session placed, if any -- computed once
    and shared by _record_session_history() and the strategy's
    on_session_resolved() hook above, rather than each recomputing it.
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
            entered_at_ms=entry.entered_at_ms,
        )
    )