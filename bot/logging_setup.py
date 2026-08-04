"""Logging setup: a curated trade log plus a verbose developer log.

Two independent logger trees:
    - Developer log (the root logger, used via logging.getLogger(__name__)
      in each module): connection/reconnect/retry detail. Goes to
      logs/debug.log (everything, DEBUG+) and the console (WARNING+ only).
    - Trade log (parent name TRADE_LOGGER_NAME, "trade"; every record is
      actually emitted on a per-bot child logger, "trade.<bot_id>" -- see
      "Bot identity" below): the curated events a person watching the bot
      trade actually cares about -- session start, heartbeat status, anchor
      prices, trade execution. Goes to logs/trades.log and the console,
      both at INFO+. Does not propagate to the root logger, so nothing
      is double-printed.

Bot identity:
    Multiple bot instances run as separate asyncio tasks in one process
    (see bot/supervisor.py), all logging through the same free functions
    below. Which bot a record belongs to is carried by CURRENT_BOT_ID, a
    ContextVar the supervisor sets once per bot task -- asyncio copies the
    context into create_task() and asyncio.to_thread(), so everything a
    bot task does (including its background next-window prep task and any
    threaded executor call) inherits the right id with no parameter
    threading. This is deliberately a logging-only channel: bot identity
    in *data* (ledger records, file paths) always flows by explicit
    parameter.

    Every handler carries a filter that stamps record.bot_id from the
    ContextVar ("-" when unset, e.g. process-level startup lines), and the
    shared format prints it as a [bot_id] tag -- one merged chronological
    stream per file, filterable per bot by tag (the Tk UI does exactly
    that with the subprocess's stdout). log_*_event() also emits on the
    per-bot child logger ("trade.<bot_id>"), so a future UI handler can
    subscribe to one bot's records directly by logger name.

GUI readiness:
    A future UI (e.g. a Tkinter settings/status screen) can subscribe to
    the trade log without any change to bot/market/trading/strategies code:
    attach a logging.Handler to logging.getLogger(TRADE_LOGGER_NAME) from
    wherever the UI boots itself (child records propagate to the parent's
    handlers). Every trade-log call goes through log_trade_event() below,
    which attaches structured fields via `extra` so a handler can read
    record.event/record.<field> (and record.bot_id) directly instead of
    parsing the formatted message. Current event schema:

        session_start       -- market_slug, window_start, window_end, timeframe
        waiting_for_boundary -- target_start_ts, wait_seconds
        anchor_captured      -- price, timestamp_ms
        waiting_for_data     -- reason
        session_blocked      -- reason
        heartbeat            -- status, reason, price_difference, price_to_beat, trade_count
        trade_execution      -- success, reason, limit_price, time_in_force
        pending_still_unresolved -- market_slug (see trading/pending_resolution.py)
        pending_resolved     -- market_slug, resolved_outcome (see trading/
                                 pending_resolution.py)
        strategy_state       -- reason (a strategy's own on_session_resolved()
                                 note about its cross-session state, if any)
        trade_resolved        -- is_live, won, market_slug, outcome_held,
                                 resolved_outcome, profit_usd -- a traded
                                 session's win/loss became known, either
                                 immediately (bot/settlement.py) or later via
                                 a Gamma retry (trading/pending_resolution.py).
                                 Distinct from trading/risk_rules.py's own
                                 "session_resolved" (a different event, for
                                 the per-bot consecutive-loss streak).
                                 notifications/handler.py is this event's
                                 only current subscriber -- fires for both
                                 live and paper trades, is_live only picks
                                 which mode tag the Telegram message gets
                                 (see that module's own docstring).
        slot_claimed          -- (see trading/funds::TradingSlotArbiter) --
                                 this bot just won the shared trading slot;
                                 only logged for a genuinely new grant, not a
                                 mid-cycle strategy re-confirming a slot it
                                 already holds
        slot_blocked           -- reason (a lower-priority or simultaneous
                                 claim was denied -- reason is either
                                 "slot_held_by:<holder>" or a same-window
                                 arbitration loss)
        slot_released           -- reason (optional; set for the supervisor's
                                 crash-cleanup release, e.g. "bot_fatal") --
                                 this bot gave up the slot, normally or after
                                 a fatal crash
        ui/log_hub.py derives "who holds the slot right now" and "who's
        recently been blocked" purely from these three events in the log
        stream (see its own docstring) -- the arbiter itself never crosses
        the bot subprocess boundary (see ui/bot_process.py).

Third logger tree, diagnostics (parent name DIAGNOSTICS_LOGGER_NAME,
"diagnostics"):
    observational data only, never read by trading logic. Goes to
    logs/diagnostics.log (file only -- no console handler, since it ticks
    every heartbeat and would drown out the trade log). Currently used by
    bot/diagnostics.py to record how price_difference moves after a trade
    has already fired, so a later stop-loss design can be checked against
    real data instead of guesswork. Event schema:

        post_entry_tick -- market_slug, outcome, entry_price_difference,
                            current_price_difference, up_best_ask,
                            down_best_ask, elapsed_ms

Fourth logger tree, outcomes (parent name OUTCOME_LOGGER_NAME,
"outcomes"):
    everything about trading/outcome_catalog/catalog.py's self-computed history,
    kept separate from the trade log so watching what the catalog itself
    is doing doesn't mean filtering it out of ordinary session/heartbeat
    noise. Goes to logs/outcomes.log and the console, both at INFO+.
    Event schema:

        outcome_computed -- market_slug, outcome, window_start_ts, source
                             ("rtds" or "gamma") -- one window's real
                             outcome, either the moment two consecutive
                             anchor prices determine it (source=rtds,
                             see trading/outcome_catalog/catalog.py::
                             record_anchor_price) or during the one-time
                             startup Gamma backfill (source=gamma, see
                             trading/outcome_catalog/backfill.py)
        backfill_waiting -- market_slug, attempt -- the startup Gamma
                             backfill retrying a slug Gamma hasn't settled
                             yet (see trading/outcome_catalog/backfill.py) -- never
                             gives up, so this is what a slow settlement
                             looks like instead of a silent hang
        catalog_backfilled -- market_key, count -- logged once, when the
                             startup Gamma backfill itself finishes (see
                             bot/runner.py) -- the backfill's own equivalent
                             of catalog_snapshot below, not a duplicate of
                             it
        catalog_snapshot -- market_slug, count -- the full list the
                             catalog is handing a session at its start
                             (see bot/session/run.py::run_market_session)
"""

import logging
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Which bot instance the current asyncio task belongs to. Set exactly once
# per bot task by bot/supervisor.py; never mutated anywhere else. None
# outside any bot task (process startup, the supervisor itself) -- rendered
# as "-" in the log format.
CURRENT_BOT_ID: ContextVar[str | None] = ContextVar("current_bot_id", default=None)

# Fixed parent logger names -- immutable constants now: the per-strategy
# renaming that used to happen here couldn't tell N in-process bots apart
# anyway (two bots on the same strategy would collide, two strategies
# would fight over one process-wide name). Per-bot identity lives in
# CURRENT_BOT_ID instead, and records are emitted on "<parent>.<bot_id>"
# child loggers, which propagate to these parents' handlers.
TRADE_LOGGER_NAME = "trade"
DIAGNOSTICS_LOGGER_NAME = "diagnostics"
OUTCOME_LOGGER_NAME = "outcomes"

_LOG_FORMAT = "%(asctime)s %(levelname)-8s [%(bot_id)s] %(name)s: %(message)s"
_MAX_BYTES = 5 * 1024 * 1024
_BACKUP_COUNT = 5

# These libraries log raw protocol frames/connection detail at DEBUG, which
# would otherwise drown out our own application-level debug detail and churn
# through the rotation far too fast to be useful.
_NOISY_THIRD_PARTY_LOGGERS = ("websockets", "aiohttp")


class _BotIdFilter(logging.Filter):
    """Stamp record.bot_id from CURRENT_BOT_ID on every record.

    Attached to every handler (not to loggers) so third-party records
    reaching the root handlers get stamped too -- the shared _LOG_FORMAT
    references %(bot_id)s and would otherwise raise on any record without
    the attribute. An explicitly passed extra={"bot_id": ...} wins over
    the ContextVar, for the rare caller that logs on another bot's behalf.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "bot_id", None) is None:
            record.bot_id = CURRENT_BOT_ID.get() or "-"
        return True


def _handler(
    handler: logging.Handler, level: int, formatter: logging.Formatter
) -> logging.Handler:
    handler.setLevel(level)
    handler.setFormatter(formatter)
    handler.addFilter(_BotIdFilter())
    return handler


def configure_logging(log_dir: Path | str = Path("logs")) -> None:
    """Set up the developer log (root logger) and the trade/diagnostics/
    outcomes logger trees.

    Safe to call once at process start, before anything else logs.
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(_LOG_FORMAT)

    def rotating_file(filename: str, level: int) -> logging.Handler:
        return _handler(
            RotatingFileHandler(
                log_dir / filename,
                maxBytes=_MAX_BYTES,
                backupCount=_BACKUP_COUNT,
                encoding="utf-8",
            ),
            level,
            formatter,
        )

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)
    root_logger.addHandler(rotating_file("debug.log", logging.DEBUG))
    root_logger.addHandler(_handler(logging.StreamHandler(), logging.WARNING, formatter))

    for logger_name in _NOISY_THIRD_PARTY_LOGGERS:
        logging.getLogger(logger_name).setLevel(logging.WARNING)

    trade_logger = logging.getLogger(TRADE_LOGGER_NAME)
    trade_logger.setLevel(logging.INFO)
    trade_logger.propagate = False
    trade_logger.addHandler(rotating_file("trades.log", logging.INFO))
    trade_logger.addHandler(_handler(logging.StreamHandler(), logging.INFO, formatter))

    diagnostics_logger = logging.getLogger(DIAGNOSTICS_LOGGER_NAME)
    diagnostics_logger.setLevel(logging.INFO)
    diagnostics_logger.propagate = False
    diagnostics_logger.addHandler(rotating_file("diagnostics.log", logging.INFO))

    outcome_logger = logging.getLogger(OUTCOME_LOGGER_NAME)
    outcome_logger.setLevel(logging.INFO)
    outcome_logger.propagate = False
    outcome_logger.addHandler(rotating_file("outcomes.log", logging.INFO))
    outcome_logger.addHandler(_handler(logging.StreamHandler(), logging.INFO, formatter))


def _bot_child(parent_name: str) -> logging.Logger:
    """The per-bot child logger records are emitted on ("trade.<bot_id>").

    Child loggers propagate to the parent's handlers, so this adds identity
    (both in the logger name and for direct per-bot subscription) without
    any per-bot handler setup. Falls back to the parent itself outside any
    bot task.
    """
    bot_id = CURRENT_BOT_ID.get()
    if bot_id is None:
        return logging.getLogger(parent_name)
    return logging.getLogger(f"{parent_name}.{bot_id}")


def log_trade_event(
    message: str,
    *,
    event: str,
    level: int = logging.INFO,
    **fields: object,
) -> None:
    """Emit one structured trade-log record.

    `event` plus any keyword fields are attached to the LogRecord via
    `extra`, so a future handler (console, file, or a GUI queue handler)
    can read them directly -- see the module docstring for the schema.
    `level` defaults to INFO; pass logging.ERROR/WARNING for failures (e.g.
    a failed live trade) so they're visually distinct from routine events.
    """
    _bot_child(TRADE_LOGGER_NAME).log(level, message, extra={"event": event, **fields})


def log_diagnostic_event(
    message: str,
    *,
    event: str,
    level: int = logging.INFO,
    **fields: object,
) -> None:
    """Emit one structured diagnostics-log record. See module docstring for schema.

    File-only, observational -- nothing reads this back into trading logic.
    """
    _bot_child(DIAGNOSTICS_LOGGER_NAME).log(level, message, extra={"event": event, **fields})


def log_outcome_event(
    message: str,
    *,
    event: str,
    level: int = logging.INFO,
    **fields: object,
) -> None:
    """Emit one structured outcome-catalog record. See module docstring for
    schema. Own logger tree (logs/outcomes.log) so trading/outcome_
    catalog.py's activity doesn't have to be filtered out of the regular
    trade log to watch it.
    """
    _bot_child(OUTCOME_LOGGER_NAME).log(level, message, extra={"event": event, **fields})
