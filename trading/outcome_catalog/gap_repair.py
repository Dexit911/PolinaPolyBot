"""Retry Gamma for every catalog gap (an Outcome.NONE entry, see
OutcomeCatalog.record_anchor_price()) left by a missed RTDS anchor
capture -- e.g. a slow Gamma/CLOB lookup for the *current* window
eating the whole prep window budgeted for the *next* one's RTDS
capture (see bot/session/prepare.py::initialize_market_state and market/
price_to_beat.py::get_price_to_beat_from_rtds's remaining-time guard).

Same shape as trading/pending_resolution.py, deliberately: called once
per bot/runner.py iteration, no network calls at all if the catalog has
no gaps. Every gap here is for a window that's already closed by
construction -- record_anchor_price() only ever marks a *past* window
NONE, once a later anchor has arrived -- so, same as trading/pending_
resolution.py's ledger retries, this only ever waits on Gamma's own
settlement lag, never on a market that hasn't ended yet.

Piggybacks on the exact same resolve_session_outcome() call and per-
iteration cadence trading/pending_resolution.py already uses for the
ledger, rather than a separate poll loop -- one more Gamma call per bot
per iteration, and only while a gap is actually unresolved, never a new
source of sustained load. Never touches RTDS at all: a repaired entry
is tagged OutcomeSource.GAMMA, not RTDS (see OutcomeCatalog.repair_gap).
"""

from __future__ import annotations

from bot.logging_setup import log_outcome_event
from configs.market_config import MarketConfig
from trading.outcome_resolution import resolve_session_outcome

from .catalog import OutcomeCatalog

# Which still-open gaps we've already logged "still awaiting Gamma" for --
# same reasoning and same module-level, process-lifetime, slug-keyed shape
# as trading/pending_resolution.py::_already_logged_pending (a gap only
# ever needs the "still waiting" line once, and naturally drops out of
# OutcomeCatalog.pending_gap_start_ts_values() for good once repaired).
# Keyed by slug rather than start_ts alone since every 5m-timeframe bot
# shares the same boundaries -- two different markets can have a gap at
# the same start_ts, and slug already disambiguates that (see market_key
# baked into MarketConfig.slug_template).
_already_logged_waiting: set[str] = set()


async def retry_catalog_gaps(catalog: OutcomeCatalog, config: MarketConfig) -> None:
    """Re-check Gamma for every catalog entry still Outcome.NONE; patch any
    that have since settled. No-op, no network calls, if the catalog has
    no gaps.
    """
    for start_ts in catalog.pending_gap_start_ts_values():
        slug = config.slug_for_start(start_ts)
        outcome = await resolve_session_outcome(market_slug=slug)

        if outcome is None:
            if slug not in _already_logged_waiting:
                log_outcome_event(
                    f"Catalog: gap at {slug} still awaiting Gamma confirmation",
                    event="gap_still_unresolved",
                    market_slug=slug,
                    window_start_ts=start_ts,
                )
                _already_logged_waiting.add(slug)
            continue

        _already_logged_waiting.discard(slug)
        if catalog.repair_gap(start_ts=start_ts, outcome=outcome):
            log_outcome_event(
                f"Catalog: gap repaired, {slug} was {outcome.value.upper()} "
                "(confirmed by Gamma after a missed RTDS capture)",
                event="gap_repaired",
                market_slug=slug,
                window_start_ts=start_ts,
                outcome=outcome.value,
            )
