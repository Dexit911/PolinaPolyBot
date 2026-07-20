"""Prepare the fixed starting state for one market session.

Finds the current (or a specific future) market slug, its up/down token
IDs, and its price_to_beat -- either from REST or, when a clean boundary
is required, by waiting for it and capturing the anchor price live via
market/price_service.py::PriceService (RTDS, shared across every bot on
the same symbol). Does not run the session itself (see bot/session/run.py)
and does not place orders.
"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp

from logging_setup import log_outcome_event, log_trade_event
from bot.windows import next_or_current_window_start, prepare_time_for_start, seconds_until
from configs.market_config import DEFAULT_MARKET_KEY, MarketConfig, get_market_config
from configs.timeframe_config import get_timeframe_config
from market.api import REQUEST_TIMEOUT, et_iso_from_seconds, to_decimal
from market.gamma import find_current_market, get_market_for_start, get_outcome_tokens
from market.price_to_beat import get_price_to_beat
from market.state import LiveMarketState
from trading.outcome_catalog import OutcomeCatalog
from trading.outcome_catalog.ui_snapshot import (
    DEFAULT_OUTCOME_SNAPSHOT_PATH,
    save_outcome_catalog_snapshot,
)

if TYPE_CHECKING:
    from market.price_service import PriceService


async def initialize_market_state(
    market: str | MarketConfig = DEFAULT_MARKET_KEY,
    target_start_ts: int | None = None,
    *,
    price_service: "PriceService",
    outcome_catalog: OutcomeCatalog | None = None,
    require_boundary_prep: bool = False,
    snapshot_path: Path | None = None,
) -> LiveMarketState:

    """Create the fixed starting state for one market session.

    Two independent reasons can require waiting for the next clean
    boundary and capturing its anchor price live via RTDS, instead of
    just finding whatever market is currently active via REST:

    - TimeframeConfig.allow_join_active_session=False (currently only
      5m) -- the REST price-to-beat endpoint is unreliable right at
      window start for that timeframe specifically, regardless of what
      any strategy needs.
    - require_boundary_prep=True -- the active strategy declared a tool
      that needs a real anchor price at a window's own exact start (see
      market/live_feeds.py::FEEDS_REQUIRING_BOUNDARY_PREP and bot/
      heartbeat.py::strategy_requires_boundary_prep()) -- independent of
      timeframe, decided by bot/runner.py from the strategy's own
      required feeds.

    Either one is enough to take the RTDS path below. target_start_ts
    controls which boundary: pass None to target whatever boundary is
    next relative to now, or pass a known future boundary (e.g. bot/
    runner.py preparing the next session while the current one is still
    running) to prepare for that one specifically -- the wait below simply
    sleeps until it's time, however far off that is.

    outcome_catalog is optional, and only meaningful when the RTDS path
    below actually runs -- pass one (built only when the active strategy
    actually declares it needs history, see bot/runner.py) to also feed
    this window's captured anchor price into it. That single call is the
    entire write path for trading/outcome_catalog/catalog.py::
    OutcomeCatalog: two consecutive anchor prices are all it needs to
    compute the window between them's real outcome, with no Gamma call
    involved at all.
    """
    config = get_market_config(market)
    timeframe = get_timeframe_config(config.timeframe_key)
    connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300)

    price_to_beat: Decimal | None = None
    needs_boundary_prep = not timeframe.allow_join_active_session or require_boundary_prep

    if needs_boundary_prep:
        if target_start_ts is None:
            target_start_ts = next_or_current_window_start(
                int(time.time()), config.window_seconds
            )
        prepare_at = prepare_time_for_start(
            target_start_ts, timeframe.prepare_seconds_before_start
        )
        wait_seconds = seconds_until(prepare_at, int(time.time()))
        log_trade_event(
            f"Waiting for next {config.key} window boundary at "
            f"{target_start_ts}; preparing in {wait_seconds}s",
            event="waiting_for_boundary",
            target_start_ts=target_start_ts,
            wait_seconds=wait_seconds,
        )

        async def _wait_and_capture_anchor() -> tuple[Decimal, int]:
            await asyncio.sleep(wait_seconds)
            price, anchor_ts = await price_service.get_anchor_price(
                config,
                target_start_ts,
            )
            log_trade_event(
                f"Anchor price captured: {price} at {anchor_ts}",
                event="anchor_captured",
                price=str(price),
                timestamp_ms=anchor_ts,
            )
            return price, anchor_ts

        async def _resolve_market() -> tuple[dict, int, object]:
            # Independent of the anchor price -- only needs
            # target_start_ts, which is already resolved above -- so this
            # runs concurrently with the RTDS wait instead of only
            # starting once it's done.
            async with aiohttp.ClientSession(
                timeout=REQUEST_TIMEOUT,
                connector=connector,
            ) as session:
                return await get_market_for_start(session, config, target_start_ts)

        (
            (price_to_beat, anchor_ts),
            (market_data, market_start_ts, _server_time),
        ) = await asyncio.gather(_wait_and_capture_anchor(), _resolve_market())

        tokens, _gamma_prices = get_outcome_tokens(market_data)

        if outcome_catalog is not None:
            resolved_entries = outcome_catalog.record_anchor_price(
                start_ts=target_start_ts, price=price_to_beat
            )
            for resolved_start_ts, resolved_outcome, resolved_source in resolved_entries:
                log_outcome_event(
                    f"Catalog: outcome computed: {resolved_outcome.value.upper()} for "
                    f"window ending "
                    f"{et_iso_from_seconds(resolved_start_ts + config.window_seconds)}",
                    event="outcome_computed",
                    market_slug=config.slug_for_start(resolved_start_ts),
                    outcome=resolved_outcome.value,
                    window_start_ts=resolved_start_ts,
                    source=resolved_source.value,
                )

            if resolved_entries:
                # UI-only, same reasoning as run_market_session's own
                # snapshot write (bot/session/run.py) -- this can resolve
                # new entries mid-session (the background next-window prep
                # task also calls initialize_market_state()), which would
                # otherwise leave the Run tab's outcome strip refreshing
                # against a snapshot file that's a whole session stale.
                save_outcome_catalog_snapshot(
                    outcome_catalog.all_with_start_ts(
                        most_recent_start_ts=resolved_entries[-1][0]
                    ),
                    window_seconds=config.window_seconds,
                    path=snapshot_path or DEFAULT_OUTCOME_SNAPSHOT_PATH,
                )
    else:
        async with aiohttp.ClientSession(
            timeout=REQUEST_TIMEOUT,
            connector=connector,
        ) as session:
            if target_start_ts is None:
                market_data, market_start_ts, _server_time = await find_current_market(
                    session,
                    config,
                )
            else:
                market_data, market_start_ts, _server_time = await get_market_for_start(
                    session,
                    config,
                    target_start_ts,
                )

            tokens, _gamma_prices = get_outcome_tokens(market_data)

            ptb = await get_price_to_beat(session, market_start_ts, config)
            price_to_beat = to_decimal(ptb["price_to_beat"], "price_to_beat")

    assert price_to_beat is not None

    return LiveMarketState(
        market_slug=str(market_data.get("_resolved_slug") or market_data.get("slug")),
        price_to_beat=price_to_beat,
        market_window_start=market_start_ts,
        market_window_end=market_start_ts + config.window_seconds,
        up_token_id=tokens["up"],
        down_token_id=tokens["down"],
    )