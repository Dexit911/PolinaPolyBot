"""Bridges the trade log to Telegram.

Attaches to logging.getLogger(bot.logging_setup.TRADE_LOGGER_NAME) -- the
exact extension point that logger tree's own docstring already documents
for a future subscriber, so nothing in bot/market/strategies/trading has to
change to add this: live_trading_disabled is an event trading/execution.py
already emitted before this package existed (see SwitchableExecutor.
trip_to_paper), so listening for it is pure observation, not a hook added
for this feature. Win/loss notifications are handled separately, by
notifications/ledger_watcher.py polling the trade history ledger instead
of a new log event -- see that module's own docstring for why.

Message text is written in Russian directly in the formatter below, rather
than through ui/log_translate.py's regex substitution -- that module
translates already-rendered English log lines (with a timestamp/logger
prefix) coming off the bot subprocess's stdout; this formatter builds its
text from a LogRecord's structured fields from scratch, so there's nothing
to pattern-match against. The one exception is trip_to_paper()'s reason
string itself, which is plain English text generated elsewhere --
_translate_live_loss_reason() below handles the one known shape it takes
and falls back to the raw English if it doesn't match, same "bounded, not
exhaustive" approach ui/log_translate.py documents for itself.
"""

from __future__ import annotations

from collections.abc import Callable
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


def _format_live_trading_disabled(record: logging.LogRecord) -> str:
    bot_id = getattr(record, "bot_id", "-")
    reason = getattr(record, "reason", record.getMessage())
    return f"⚠️ [{bot_id}] Переключено в БУМАЖНЫЙ режим: {_translate_live_loss_reason(reason)}"


_FORMATTERS: dict[str, Callable[[logging.LogRecord], str | None]] = {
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
