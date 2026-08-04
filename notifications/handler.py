"""Bridges the trade log to Telegram.

Attaches to logging.getLogger(bot.logging_setup.TRADE_LOGGER_NAME) -- the
exact extension point that logger tree's own docstring already documents
for a future subscriber, so nothing in bot/market/strategies/trading has to
change to add this. Each notified event has one formatter in _FORMATTERS;
adding another notification later is a one-line addition to that dict, not
a new special case scattered through orchestration code.

Messages are written in Russian directly in the formatters below, rather
than through ui/log_translate.py's regex substitution -- that module
translates already-rendered English log lines (with a timestamp/logger
prefix) coming off the bot subprocess's stdout; these formatters build
their text from a LogRecord's structured fields from scratch, so there's
nothing to pattern-match against. Dynamic values (bot id, market slug,
UP/DOWN) are left untranslated, same convention ui/log_translate.py uses.
The one exception is trip_to_paper()'s reason string (trading/funds/
live_loss_guard.py), which is plain English text generated elsewhere --
_translate_live_loss_reason() below handles the one known shape it takes
and falls back to the raw English if it doesn't match, same "bounded, not
exhaustive" approach ui/log_translate.py documents for itself.

Only two events are wired up today:
    trade_resolved          -- a trade's win/loss became known (see bot/
                               settlement.py and trading/pending_
                               resolution.py, the two places a session's
                               outcome is actually resolved -- deliberately
                               a different event name than trading/
                               risk_rules.py's own pre-existing
                               "session_resolved", which is an unrelated
                               risk-state event with different fields).
                               Fires for both live and paper trades --
                               is_live only picks the message's mode tag
                               (💰 real money vs 📝 paper), so testing
                               notifications in paper mode looks like the
                               real thing instead of firing nothing.
    live_trading_disabled  -- trading/funds::LiveLossGuard tripped the
                               shared executor from live to paper (see
                               trading/execution.py::SwitchableExecutor.
                               trip_to_paper) -- a one-way switch for the
                               rest of the run, so this is worth a message
                               every time it fires.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
import logging
import re

from bot.logging_setup import _BotIdFilter
from notifications.telegram_notifier import TelegramNotifier

# Matches trading/funds/live_loss_guard.py::LiveLossGuard.record_session's
# one reason string verbatim -- see that file for the f-string this mirrors.
_LIVE_LOSS_REASON_RE = re.compile(
    r"^(?P<n>\d+) consecutive real-money losses reached the limit (?P<limit>\d+)$"
)


def _translate_live_loss_reason(reason: str) -> str:
    match = _LIVE_LOSS_REASON_RE.match(reason)
    if match is None:
        return reason
    return (
        f"{match['n']} проигрышей подряд на реальные деньги достигли "
        f"предела {match['limit']}"
    )


def _format_trade_resolved(record: logging.LogRecord) -> str | None:
    won = getattr(record, "won", None)
    if won is None:
        return None

    is_live = getattr(record, "is_live", False)
    bot_id = getattr(record, "bot_id", "-")
    market_slug = getattr(record, "market_slug", "?")
    outcome_held = getattr(record, "outcome_held", None)
    resolved_outcome = getattr(record, "resolved_outcome", None)
    profit_usd = getattr(record, "profit_usd", None)

    mode_tag = "💰" if is_live else "📝 БУМАГА"
    lines = [f"{mode_tag} {'✅ ВЫИГРЫШ' if won else '❌ ПРОИГРЫШ'} [{bot_id}] {market_slug}"]
    if outcome_held is not None and resolved_outcome is not None:
        lines.append(f"Ставка {outcome_held.upper()}, результат {resolved_outcome.upper()}")
    if profit_usd is not None:
        profit = Decimal(profit_usd)
        lines.append(f"Итог: {'+' if profit >= 0 else ''}{profit} USD")
    return "\n".join(lines)


def _format_live_trading_disabled(record: logging.LogRecord) -> str:
    bot_id = getattr(record, "bot_id", "-")
    reason = getattr(record, "reason", record.getMessage())
    return f"⚠️ [{bot_id}] Переключено в БУМАЖНЫЙ режим: {_translate_live_loss_reason(reason)}"


_FORMATTERS: dict[str, Callable[[logging.LogRecord], str | None]] = {
    "trade_resolved": _format_trade_resolved,
    "live_trading_disabled": _format_live_trading_disabled,
}


class TelegramLogHandler(logging.Handler):
    def __init__(self, notifier: TelegramNotifier) -> None:
        super().__init__(level=logging.INFO)
        self._notifier = notifier
        # Self-sufficient regardless of handler registration order -- reads
        # CURRENT_BOT_ID directly rather than relying on an earlier handler
        # (e.g. configure_logging()'s file/console handlers) having already
        # stamped record.bot_id on this shared LogRecord first.
        self.addFilter(_BotIdFilter())

    def emit(self, record: logging.LogRecord) -> None:
        formatter = _FORMATTERS.get(getattr(record, "event", None))
        if formatter is None:
            return
        text = formatter(record)
        if text is not None:
            self._notifier.notify(text)