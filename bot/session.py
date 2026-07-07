"""Bot session initialization.

Easy idea:
    A bot session is one active Polymarket slug/window.

This file should do the one-time setup:
    - find the current market slug
    - get up/down token IDs
    - get price_to_beat
    - create LiveMarketState

What it should not do:
    - keep listening to live prices
    - run a strategy
    - place orders

Current contents:
    initialize_market_state() creates the fixed starting state that main.py
    needs before listeners and heartbeat evaluation can run.
"""

import aiohttp

from configs.markets import DEFAULT_MARKET_KEY, MarketConfig, get_market_config
from market.api import REQUEST_TIMEOUT, to_decimal
from market.gamma import (
    find_current_market,
    get_market_for_start,
    get_outcome_tokens,
)
from market.price_to_beat import get_price_to_beat
from market.state import LiveMarketState


async def initialize_market_state(
    market: str | MarketConfig = DEFAULT_MARKET_KEY,
    target_start_ts: int | None = None,
) -> LiveMarketState:
    """Create the fixed starting state for one market session.

    When target_start_ts is None, this finds the current active market.
    When target_start_ts is provided, this loads that exact slug/window.
    """
    config = get_market_config(market)
    connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300)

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

    return LiveMarketState(
        market_slug=str(market_data.get("_resolved_slug") or market_data.get("slug")),
        price_to_beat=to_decimal(
            ptb["price_to_beat"],
            "price_to_beat",
        ),
        market_window_start=market_start_ts,
        market_window_end=market_start_ts + config.window_seconds,
        up_token_id=tokens["up"],
        down_token_id=tokens["down"],
    )
