"""Notifies Telegram about newly-resolved trades by polling the trade
history ledger -- a pure external reader, not a hook added inside bot/
settlement.py or trading/pending_resolution.py.

Both of those already write every resolved session's result to trade_
history.jsonl (see trading/trade_history.py), unchanged, for the Stats tab
to read. This module polls that same file a second, independent way --
exactly the same pattern the Tk UI already uses, running in its own
process and never importing bot/trading orchestration code directly (see
CLAUDE.md's "GUI never touches bot internals"). Reusing that same
established boundary here means notifications/ never has to hook into, or
even import, bot/settlement.py or trading/pending_resolution.py at all.

Live vs paper is inferred from that record's own wallet's executor is_live
state (duck-typed, e.g. trading.execution.SwitchableExecutor, looked up by
SessionRecord.profile_id) at the moment a resolved trade is noticed,
rather than a field on the ledger record -- SessionRecord doesn't carry
one, and adding it would mean touching bot/settlement.py, exactly what
this module exists to avoid. A record with no profile_id (a legacy row
from before per-wallet execution existed) is reported as paper -- there's
no wallet left to ask.

The traded window's start/end time (e.g. "17:00-17:05") is derived from
configs/market_config.py::MarketConfig.start_ts_for_slug() -- reversing
the start_ts already embedded in every market_slug (see that method's own
docstring). configs/ is pure static data, not orchestration state, and is
already imported freely by trading/bot/ui code alike, so reading it here
doesn't reach into bot/trading internals any more than importing
strategies.types.Outcome (used elsewhere in this codebase's own type
hints) would.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from configs.market_config import get_market_config
from notifications.telegram_notifier import TelegramNotifier
from trading.trade_history import DEFAULT_TRADE_HISTORY_PATH, SessionRecord, load_trade_history

logger = logging.getLogger(__name__)

_DEFAULT_POLL_SECONDS = 5.0


def _record_key(record: SessionRecord) -> str:
    # record_id is always set for a record written by this codebase (see
    # SessionRecord's own docstring) -- the slug+timestamp fallback only
    # matters for a legacy ledger row from before record_id existed.
    return record.record_id or f"{record.market_slug}:{record.resolved_at_ms}"


def _resolved_trades(records: list[SessionRecord]) -> list[SessionRecord]:
    return [r for r in records if r.traded and r.won is not None]


def _window_span(record: SessionRecord) -> str | None:
    """"17:00-17:05" for the window this session traded, or None if it
    can't be derived (unknown/legacy market_key, or a slug that doesn't
    match that market's template). Never raises -- an unrecognized market
    just means no time span in the message, not a crashed notifier.
    """
    if record.market_key is None:
        return None
    try:
        config = get_market_config(record.market_key)
    except ValueError:
        return None

    start_ts = config.start_ts_for_slug(record.market_slug)
    if start_ts is None:
        return None
    end_ts = start_ts + config.window_seconds

    fmt = "%H:%M"
    return f"{datetime.fromtimestamp(start_ts):{fmt}}-{datetime.fromtimestamp(end_ts):{fmt}}"


def _format_resolved_trade(record: SessionRecord, *, is_live: bool) -> str:
    mode_tag = "💰" if is_live else "📝 БУМАГА"
    won_tag = "✅ ВЫИГРЫШ" if record.won else "❌ ПРОИГРЫШ"
    # market_key (e.g. "eth-5m") reads far cleaner in a chat than the
    # Gamma slug (e.g. "eth-updown-5m-1738593900") -- fall back to the
    # slug only for a record with no market_key at all. bot_id is dropped
    # from the message entirely -- with one bot per market, it's always
    # the same string as the market label, so showing both is just noise.
    label = record.market_key or record.market_slug

    lines = [f"{mode_tag} {won_tag} {label}"]
    window_span = _window_span(record)
    if window_span is not None:
        lines.append(window_span)
    if record.outcome_held is not None and record.resolved_outcome is not None:
        lines.append(
            f"Ставка {record.outcome_held.value.upper()} - "
            f"Результат {record.resolved_outcome.value.upper()}"
        )
    if record.pnl_usd is not None:
        # Rounded to cents for display -- compute_pnl_usd's raw Decimal
        # division can carry far more precision than is useful in a chat.
        profit = record.pnl_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        lines.append(f"\nИтог: {'+' if profit >= 0 else ''}{profit}USD")
    return "\n".join(lines)


async def watch_trade_history(
    notifier: TelegramNotifier,
    executors: Mapping[str, object],
    *,
    path: Path = DEFAULT_TRADE_HISTORY_PATH,
    poll_seconds: float = _DEFAULT_POLL_SECONDS,
) -> None:
    """Poll `path` forever, notifying once for each newly-resolved traded
    session. Runs as a background asyncio task (see main.py); cancel that
    task to stop.

    The ledger already on disk when this starts seeds `seen` without
    notifying -- only sessions that resolve *after* this starts should
    produce a message, not the bot's entire history on every process
    restart. executors (profile_id -> executor) are duck-typed (see module
    docstring) so this never needs to import a concrete executor type.
    """
    seen = {_record_key(r) for r in _resolved_trades(load_trade_history(path).records)}

    while True:
        await asyncio.sleep(poll_seconds)
        # A single bad record (or a transient read/format failure) must
        # never kill this loop for the rest of the process's life -- with
        # no handling at all, an unhandled exception here silently ends
        # the whole background task, and only a full process restart (a
        # fresh task) would ever notify again. Caught broadly and logged
        # to the regular debug logger (not the trade log, so a formatting
        # bug here can't feed back into what this module itself reads).
        try:
            resolved = _resolved_trades(load_trade_history(path).records)
        except Exception:
            logger.exception("Ledger watcher: failed to read trade history; retrying next poll")
            continue

        for record in resolved:
            key = _record_key(record)
            if key in seen:
                continue
            seen.add(key)
            try:
                executor = executors.get(record.profile_id) if record.profile_id else None
                is_live = bool(getattr(executor, "is_live", False))
                notifier.notify(_format_resolved_trade(record, is_live=is_live))
            except Exception:
                logger.exception("Ledger watcher: failed to notify about a resolved trade")
