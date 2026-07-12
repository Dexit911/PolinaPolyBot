"""Retry resolution for sessions the bot already recorded but couldn't
confirm a real outcome for yet -- Gamma hadn't settled the market at the
moment bot/loop.py checked (see trading/outcome_resolution.py for why
there's no guessing fallback instead).

Called once per bot/loop.py iteration, so a temporary Gamma lag becomes a
short delay before that session's real outcome lands in trading/trade_
history.py's ledger, correctly, in place -- never a wrong guess and never
a permanently-pending row in the Stats tab.

The persisted ledger isn't the only thing waiting on a late resolution,
though: the running strategy's own on_session_resolved() hook (e.g. a
martingale sizer's bookkeeping about its own bet) needs the same answer.
strategy/market_key are optional so a caller that doesn't have a live
strategy running yet can still fix up the ledger alone; pass both, as
bot/loop.py does, to keep the strategy's own state caught up too.
market_key is matched against each pending slug via configs/market_
config.py::MarketConfig.start_ts_for_slug -- there's no separate market
tag stored on SessionRecord, the slug's own template is enough to tell
which market (if any) it belongs to.

Unrelated to trading/outcome_catalog/: that package is fed independently
-- a one-time Gamma backfill at startup plus this same process's own
ongoing anchor-price captures (see bot/session.py::initialize_market_state)
-- never touched here.
"""

from __future__ import annotations

from bot.logging_setup import log_trade_event
from configs.market_config import get_market_config
from strategies.base import BaseStrategy
from trading.outcome_resolution import resolve_session_outcome
from trading.trade_history import (
    SessionRecord,
    TradeHistory,
    compute_pnl_usd,
    pending_market_slugs,
    update_resolved_outcome,
)


async def retry_pending_resolutions(
    trade_history: TradeHistory,
    *,
    strategy: BaseStrategy | None = None,
    market_key: str | None = None,
) -> None:
    """Re-check Gamma for every still-pending session; fix up any that
    have since resolved. No network calls at all if nothing is pending.
    """
    for market_slug in pending_market_slugs(trade_history):
        record = _find_record(trade_history, market_slug)
        if record is None:
            continue

        resolved = await resolve_session_outcome(market_slug=market_slug)
        if resolved is None:
            # Wording is deliberate: this is the stats ledger/real-money
            # confirmation path (trading/trade_history.py, the Stats
            # tab), not trading/outcome_catalog/ -- that resolves
            # instantly via its own RTDS pairing and never waits on
            # Gamma at all (see its own "Outcome computed" log lines in
            # logs/outcomes.log). Easy to conflate the two when reading
            # logs/trades.log, since both mention "resolved" -- spelling
            # out "stats ledger" here is cheaper than re-explaining the
            # distinction every time it comes up.
            log_trade_event(
                f"Stats ledger: {market_slug} still awaiting Gamma confirmation "
                "(not the outcome catalog, which already resolved this via RTDS)",
                event="pending_still_unresolved",
                market_slug=market_slug,
            )
            continue

        update_resolved_outcome(trade_history, market_slug, resolved)
        log_trade_event(
            f"Stats ledger: {market_slug} confirmed {resolved.value.upper()} by Gamma",
            event="pending_resolved",
            market_slug=market_slug,
            resolved_outcome=resolved.value,
        )

        # The strategy notification only makes sense for whichever
        # market/strategy this process is actually running right now.
        # start_ts_for_slug returning None means market_slug doesn't match
        # market_key's own template at all -- a pending record left over
        # from a different market config -- fixed up in the ledger above
        # and nothing more.
        if market_key is None or strategy is None or not record.traded:
            continue
        if get_market_config(market_key).start_ts_for_slug(market_slug) is None:
            continue

        won = None if record.outcome_held is None else resolved == record.outcome_held
        profit_usd = None
        if won is not None and record.entry_price is not None and record.amount_usd is not None:
            profit_usd = compute_pnl_usd(
                entry_price=record.entry_price, amount_usd=record.amount_usd, won=won
            )
        note = strategy.on_session_resolved(
            traded=True,
            won=won,
            amount_usd=record.amount_usd,
            profit_usd=profit_usd,
            outcome=record.outcome_held,
        )
        if note is not None:
            log_trade_event(note, event="strategy_state", reason=note)


def _find_record(trade_history: TradeHistory, market_slug: str) -> SessionRecord | None:
    return next((r for r in trade_history.records if r.market_slug == market_slug), None)
