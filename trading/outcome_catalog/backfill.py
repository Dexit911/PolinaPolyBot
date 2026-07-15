"""One-time, startup-only Gamma seed for trading/outcome_catalog/catalog.py.

Easy idea:
    RTDS can't answer for an instant nobody was listening at -- there's no
    way to retroactively ask it for a price from before this process
    existed. Gamma can: it already knows which side won any window that's
    closed, with no lag concern once a window is well in the past. So at
    startup, walk backward through Gamma once to give the catalog a real
    history to start from, then never call Gamma for this purpose again --
    ongoing updates (currently 5m/15m, whichever a strategy's own declared
    feeds require) come from the catalog's own live RTDS anchor pairing
    (see catalog.py::record_anchor_price).

Why this file, not catalog.py itself:
    OutcomeCatalog stays plain data with no network calls of its own (see
    its module docstring) -- this is the orchestration that fetches
    real answers and hands them to OutcomeCatalog.seed_gamma_backfill().
    Same shape as trading/outcome_resolution.py and trading/pending_
    resolution.py: Gamma-facing. The final seeded list is still returned
    for the caller (bot/runner.py) to log as a whole, but "still waiting"
    progress updates are logged directly here -- same precedent as
    trading/pending_resolution.py's own "still not resolved by Gamma yet"
    retries, which log the same way for the same reason.

Complete-or-nothing, on purpose: the catalog must hand a strategy a
history with no unknown gaps in it, not a partial list with silent holes
where Gamma happened to be slow -- so this never gives up. It only ever
calls OutcomeCatalog.seed_gamma_backfill() once every one of the `count`
windows has a real, confirmed outcome.
"""

from __future__ import annotations

import asyncio

from bot.logging_setup import log_outcome_event
from configs.market_config import MarketConfig
from strategies.types import Outcome
from trading.outcome_resolution import resolve_session_outcome

from .catalog import OutcomeCatalog


async def _resolve_with_retry(slug: str, *, retry_poll_seconds: float) -> Outcome:
    """resolve_session_outcome(), retried forever until Gamma settles it.

    Only really matters for the newest window backfill asks about -- the
    one immediately before the session we're about to run, which closed
    at the exact instant this process started, so Gamma has had the
    least possible time to settle it (observed lag typically ~15-20s, but
    with no fixed upper bound -- confirmed directly in logs/trades.log,
    where even a session's own real-money resolution sometimes took
    multiple retry cycles). Every older window here is already well in
    the past and settles on the first attempt.

    Deliberately never gives up -- see module docstring. Logs once, on the
    first retry, so a slow settlement is visible in logs/outcomes.log
    rather than looking like a silent hang -- not on every subsequent
    attempt, which just spammed one line per retry_poll_seconds for
    however long Gamma took.
    """
    attempt = 0
    while True:
        outcome = await resolve_session_outcome(market_slug=slug)
        if outcome is not None:
            return outcome
        attempt += 1
        if attempt == 1:
            log_outcome_event(
                f"Catalog: startup backfill, {slug} not resolved by Gamma yet, "
                "still waiting",
                event="backfill_waiting",
                market_slug=slug,
                attempt=attempt,
            )
        await asyncio.sleep(retry_poll_seconds)


async def backfill_outcome_catalog(
    catalog: OutcomeCatalog,
    config: MarketConfig,
    *,
    before_start_ts: int,
    count: int = 15,
    retry_poll_seconds: float = 15.0,
) -> tuple[tuple[int, Outcome], ...]:
    """Seed `catalog` with Polymarket's own settled outcomes for the
    `count` windows immediately before before_start_ts (the session about
    to run). Real ground truth (same Gamma path trading/outcome_
    resolution.py uses for actual bet win/loss) -- and, per
    _resolve_with_retry() above, always a complete list: every slug is
    retried until Gamma actually resolves it, never recorded as unknown.

    Returns every (start_ts, outcome) pair seeded, oldest first, so the
    caller (bot/runner.py) can log the completed list as a whole.
    """
    oldest_start_ts = before_start_ts - count * config.window_seconds
    entries: list[tuple[int, Outcome]] = []
    for start_ts in range(oldest_start_ts, before_start_ts, config.window_seconds):
        outcome = await _resolve_with_retry(
            config.slug_for_start(start_ts), retry_poll_seconds=retry_poll_seconds
        )
        entries.append((start_ts, outcome))

    catalog.seed_gamma_backfill(entries)
    return tuple(entries)
