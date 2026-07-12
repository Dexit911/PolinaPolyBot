"""Logging setup: a curated trade log plus a verbose developer log.

Two independent logger trees:
    - Developer log (the root logger, used via logging.getLogger(__name__)
      in each module): connection/reconnect/retry detail. Goes to
      logs/debug.log (everything, DEBUG+) and the console (WARNING+ only).
    - Trade log (name TRADE_LOGGER_NAME, "<strategy_key>.trade" -- e.g.
      "polina.trade" or "candle_streak.trade", matching whichever
      strategy configure_logging()'s strategy_key argument names, see
      main.py): the curated events a person watching the bot trade
      actually cares about -- session start, heartbeat status, anchor
      prices, trade execution. Goes to logs/trades.log and the console,
      both at INFO+. Does not propagate to the root logger, so nothing
      is double-printed.

GUI readiness:
    A future UI (e.g. a Tkinter settings/status screen) can subscribe to
    the trade log without any change to bot/market/trading/strategies code:
    attach a logging.Handler to logging.getLogger(TRADE_LOGGER_NAME) from
    wherever the UI boots itself. Every trade-log call goes through
    log_trade_event() below, which attaches structured fields via `extra`
    so a handler can read record.event/record.<field> directly instead of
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

Third logger tree, diagnostics (name DIAGNOSTICS_LOGGER_NAME,
"<strategy_key>.diagnostics"):
    observational data only, never read by trading logic. Goes to
    logs/diagnostics.log (file only -- no console handler, since it ticks
    every heartbeat and would drown out the trade log). Currently used by
    bot/diagnostics.py to record how price_difference moves after a trade
    has already fired, so a later stop-loss design can be checked against
    real data instead of guesswork. Event schema:

        post_entry_tick -- market_slug, outcome, entry_price_difference,
                            current_price_difference, up_best_ask,
                            down_best_ask, elapsed_ms

Fourth logger tree, outcomes (name OUTCOME_LOGGER_NAME,
"<strategy_key>.outcomes"):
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
                             bot/loop.py) -- the backfill's own equivalent
                             of catalog_snapshot below, not a duplicate of
                             it
        catalog_snapshot -- market_slug, count -- the full list the
                             catalog is handing a session at its start
                             (see bot/session.py::run_market_session)
"""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Defaults, overwritten by configure_logging()'s strategy_key argument --
# kept as plain module globals (not a class/singleton) since log_trade_
# event() etc. below look these up by name at call time, so reassigning
# them here takes effect for every call made after configure_logging()
# runs, with no other code needing to know the active strategy at all.
TRADE_LOGGER_NAME = "polina.trade"
DIAGNOSTICS_LOGGER_NAME = "polina.diagnostics"
OUTCOME_LOGGER_NAME = "polina.outcomes"

_LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
_MAX_BYTES = 5 * 1024 * 1024
_BACKUP_COUNT = 5

# These libraries log raw protocol frames/connection detail at DEBUG, which
# would otherwise drown out our own application-level debug detail and churn
# through the rotation far too fast to be useful.
_NOISY_THIRD_PARTY_LOGGERS = ("websockets", "aiohttp")


def configure_logging(log_dir: Path | str = Path("logs"), *, strategy_key: str = "polina") -> None:
    """Set up the developer log (root logger) and the trade/diagnostics/
    outcomes logger trees, named after whichever strategy is actually
    running -- e.g. "candle_streak.trade" rather than an always-"polina"
    name left over from before more than one strategy existed.

    Safe to call once at process start, before anything else logs.
    """
    global TRADE_LOGGER_NAME, DIAGNOSTICS_LOGGER_NAME, OUTCOME_LOGGER_NAME
    TRADE_LOGGER_NAME = f"{strategy_key}.trade"
    DIAGNOSTICS_LOGGER_NAME = f"{strategy_key}.diagnostics"
    OUTCOME_LOGGER_NAME = f"{strategy_key}.outcomes"

    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(_LOG_FORMAT)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    dev_file_handler = RotatingFileHandler(
        log_dir / "debug.log",
        maxBytes=_MAX_BYTES,
        backupCount=_BACKUP_COUNT,
        encoding="utf-8",
    )
    dev_file_handler.setLevel(logging.DEBUG)
    dev_file_handler.setFormatter(formatter)
    root_logger.addHandler(dev_file_handler)

    dev_console_handler = logging.StreamHandler()
    dev_console_handler.setLevel(logging.WARNING)
    dev_console_handler.setFormatter(formatter)
    root_logger.addHandler(dev_console_handler)

    for logger_name in _NOISY_THIRD_PARTY_LOGGERS:
        logging.getLogger(logger_name).setLevel(logging.WARNING)

    trade_logger = logging.getLogger(TRADE_LOGGER_NAME)
    trade_logger.setLevel(logging.INFO)
    trade_logger.propagate = False

    trade_file_handler = RotatingFileHandler(
        log_dir / "trades.log",
        maxBytes=_MAX_BYTES,
        backupCount=_BACKUP_COUNT,
        encoding="utf-8",
    )
    trade_file_handler.setLevel(logging.INFO)
    trade_file_handler.setFormatter(formatter)
    trade_logger.addHandler(trade_file_handler)

    trade_console_handler = logging.StreamHandler()
    trade_console_handler.setLevel(logging.INFO)
    trade_console_handler.setFormatter(formatter)
    trade_logger.addHandler(trade_console_handler)

    diagnostics_logger = logging.getLogger(DIAGNOSTICS_LOGGER_NAME)
    diagnostics_logger.setLevel(logging.INFO)
    diagnostics_logger.propagate = False

    diagnostics_file_handler = RotatingFileHandler(
        log_dir / "diagnostics.log",
        maxBytes=_MAX_BYTES,
        backupCount=_BACKUP_COUNT,
        encoding="utf-8",
    )
    diagnostics_file_handler.setLevel(logging.INFO)
    diagnostics_file_handler.setFormatter(formatter)
    diagnostics_logger.addHandler(diagnostics_file_handler)

    outcome_logger = logging.getLogger(OUTCOME_LOGGER_NAME)
    outcome_logger.setLevel(logging.INFO)
    outcome_logger.propagate = False

    outcome_file_handler = RotatingFileHandler(
        log_dir / "outcomes.log",
        maxBytes=_MAX_BYTES,
        backupCount=_BACKUP_COUNT,
        encoding="utf-8",
    )
    outcome_file_handler.setLevel(logging.INFO)
    outcome_file_handler.setFormatter(formatter)
    outcome_logger.addHandler(outcome_file_handler)

    outcome_console_handler = logging.StreamHandler()
    outcome_console_handler.setLevel(logging.INFO)
    outcome_console_handler.setFormatter(formatter)
    outcome_logger.addHandler(outcome_console_handler)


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
    logging.getLogger(TRADE_LOGGER_NAME).log(level, message, extra={"event": event, **fields})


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
    logging.getLogger(DIAGNOSTICS_LOGGER_NAME).log(level, message, extra={"event": event, **fields})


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
    logging.getLogger(OUTCOME_LOGGER_NAME).log(level, message, extra={"event": event, **fields})
