"""Retry resolution for sessions the bot already recorded but couldn't
confirm a real outcome for yet -- Gamma hadn't settled the market at the
moment bot/settlement.py checked (see trading/outcome_resolution.py for
why there's no guessing fallback instead).

Called once per bot/runner.py iteration, so a temporary Gamma lag becomes a
short delay before that session's real outcome lands in trading/trade_
history.py's ledger, correctly, in place -- never a wrong guess and never
a permanently-pending row in the Stats tab.

The persisted ledger isn't the only thing waiting on a late resolution,
though: the running strategy's own on_session_resolved() hook (e.g. a
martingale sizer's bookkeeping about its own bet) needs the same answer,
and so does the shared trading/funds::PortfolioBank -- this is one of
the two places (the other is bot/settlement.py's own immediate-resolution
path) where a trade's realized P&L becomes official and gets recorded
into it. trading/funds::LiveLossGuard is the same idea again: a real-
money loss that was still pending at settle_session() time must still
count toward it once Gamma actually confirms it here, or a slow Gamma
settlement would let real-money losses through uncounted indefinitely.
strategy/market_key/banks/live_loss_guards are all optional so a caller
that doesn't have a live bot context yet can still fix up the ledger
alone; pass all of them, as bot/runner.py does, to keep the strategy's
own state and every wallet's own bank/live-loss streak all caught up
too. banks/live_loss_guards are keyed by profile_id (see trading/
profiles.py) -- each pending record already carries its own profile_id
(see trading/trade_history.py::SessionRecord), so a resolved record only
ever credits the one wallet it actually belongs to.

With multiple bots sharing one ledger (see trading/instances.py), a
pending record only gets retried by the bot it actually belongs to:
record.bot_id == bot_id when the record carries one, or -- for a legacy
record written before bot identity existed (bot_id is None) -- the same
slug-template match this file always used, via configs/market_config.py::
MarketConfig.start_ts_for_slug. bot_id is optional for the same reason
strategy/market_key are: a caller with no live bot context can still fix
up the ledger alone.

Unrelated to trading/outcome_catalog/: that package is fed independently
-- a one-time Gamma backfill at startup plus this same process's own
ongoing anchor-price captures (see bot/session/prepare.py::
initialize_market_state) -- never touched here.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from bot.logging_setup import log_trade_event
from configs.market_config import get_market_config
from strategies.base import BaseStrategy
from strategies.types import Outcome
from trading.funds import LiveLossGuard, PortfolioBank
from trading.outcome_resolution import resolve_session_outcome
from trading.trade_history import (
    DEFAULT_TRADE_HISTORY_PATH,
    SessionRecord,
    TradeHistory,
    compute_pnl_usd,
    pending_records,
    update_resolved_outcome,
)

# Which still-pending records we've already logged "still awaiting Gamma
# confirmation" for -- retry_pending_resolutions() runs once per bot/
# loop.py iteration (i.e. once per session-start attempt), so without this
# the same line would repeat every iteration until Gamma finally settles
# it, instead of once. Keyed by record_id (falling back to market_slug
# for a legacy record with none, see SessionRecord's docstring) -- module-
# level and process-lifetime, since a record only ever needs logging once
# and naturally drops out of pending_records() for good once resolved.
_already_logged_pending: set[str] = set()


def _pending_log_key(record: SessionRecord) -> str:
    return record.record_id or record.market_slug


def _belongs_to_this_bot(
    record: SessionRecord, *, bot_id: str | None, market_key: str | None
) -> bool:
    if record.bot_id is not None:
        return record.bot_id == bot_id
    # Legacy record (written before bot identity existed) -- the only way
    # left to tell whether it's this bot's is the slug/market template.
    if market_key is None:
        return False
    return get_market_config(market_key).start_ts_for_slug(record.market_slug) is not None


async def retry_pending_resolutions(
    trade_history: TradeHistory,
    *,
    bot_id: str | None = None,
    strategy: BaseStrategy | None = None,
    market_key: str | None = None,
    banks: Mapping[str, PortfolioBank] | None = None,
    live_loss_guards: Mapping[str, LiveLossGuard] | None = None,
    path: Path = DEFAULT_TRADE_HISTORY_PATH,
) -> None:
    """Re-check Gamma for every still-pending session belonging to this
    bot; fix up any that have since resolved. No network calls at all if
    nothing of this bot's is pending.

    path is forwarded to update_resolved_outcome() -- same "override the
    shared default" shape trading/trade_history.py's own TradeHistory.add()
    already has, so a caller working with an in-memory-only TradeHistory
    (e.g. a test) never silently rewrites the real ledger file.

    A signal that fanned out to N wallets (see bot/session/
    execute_signal.py) can leave N pending records sharing one
    market_slug -- resolved_by_slug caches this call's own Gamma lookups
    so N wallet-records cost one Gamma request, not N, while each record
    still gets its own update_resolved_outcome()/bank/live_loss_guard
    handling below.
    """
    resolved_by_slug: dict[str, Outcome | None] = {}

    for record in pending_records(trade_history):
        if not _belongs_to_this_bot(record, bot_id=bot_id, market_key=market_key):
            continue

        market_slug = record.market_slug
        if market_slug not in resolved_by_slug:
            resolved_by_slug[market_slug] = await resolve_session_outcome(market_slug=market_slug)
        resolved = resolved_by_slug[market_slug]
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
            #
            # Logged once per record (see _already_logged_pending above),
            # not every loop iteration -- otherwise this repeats once per
            # session-start attempt until Gamma finally settles it.
            log_key = _pending_log_key(record)
            if log_key not in _already_logged_pending:
                log_trade_event(
                    f"Stats ledger: {market_slug} still awaiting Gamma confirmation "
                    "(not the outcome catalog, which already resolved this via RTDS)",
                    event="pending_still_unresolved",
                    market_slug=market_slug,
                )
                _already_logged_pending.add(log_key)
            continue

        _already_logged_pending.discard(_pending_log_key(record))
        update_resolved_outcome(trade_history, record, resolved, path=path)
        log_trade_event(
            f"Stats ledger: {market_slug} confirmed {resolved.value.upper()} by Gamma",
            event="pending_resolved",
            market_slug=market_slug,
            resolved_outcome=resolved.value,
        )

        if strategy is None or not record.traded:
            continue

        won = None if record.outcome_held is None else resolved == record.outcome_held
        profit_usd = None
        if won is not None and record.entry_price is not None and record.amount_usd is not None:
            profit_usd = compute_pnl_usd(
                entry_price=record.entry_price, amount_usd=record.amount_usd, won=won
            )
        bank = banks.get(record.profile_id) if banks and record.profile_id else None
        if bank is not None and profit_usd is not None:
            bank.record_realized_pnl(profit_usd)
        live_loss_guard = (
            live_loss_guards.get(record.profile_id)
            if live_loss_guards and record.profile_id
            else None
        )
        if live_loss_guard is not None:
            live_loss_guard.record_session(market_slug, won=won)
        note = strategy.on_session_resolved(
            traded=True,
            won=won,
            amount_usd=record.amount_usd,
            profit_usd=profit_usd,
            outcome=record.outcome_held,
        )
        if note is not None:
            log_trade_event(note, event="strategy_state", reason=note)
