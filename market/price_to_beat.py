"""Price-to-beat fetching and validation.

Easy idea:
    Price to beat is the fixed anchor price for the current market window.
    Your strategy compares live BTC/ETH price against this value.

Why this file matters:
    If price_to_beat comes from the wrong window, the whole strategy can make
    bad decisions. This file should become the safety gate for that.

Current contents:
    get_price_to_beat() has been moved out of market/fetcher.py. Other modules
    should import price-to-beat fetching from here.

Later safety step:
    Return more than just the price:
        - price_to_beat
        - raw API response
        - source timestamp/window if available
        - verified true/false
"""

from typing import Any

import aiohttp

from configs.markets import MarketConfig
from market.api import CRYPTO_PRICE_API, api_iso_from_seconds, request_json


async def get_price_to_beat(
    session: aiohttp.ClientSession,
    market_start_ts: int,
    config: MarketConfig,
) -> dict[str, Any]:
    """Fetch the fixed anchor price for one market window."""
    start_iso = api_iso_from_seconds(market_start_ts)
    end_iso = api_iso_from_seconds(market_start_ts + config.window_seconds)

    data = await request_json(
        session,
        "GET",
        CRYPTO_PRICE_API,
        params={
            "symbol": config.symbol,
            "eventStartTime": start_iso,
            "variant": config.price_variant,
            "endDate": end_iso,
        },
        headers={
            "Accept": "application/json",
            "Referer": "https://polymarket.com/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/142 Safari/537.36",
        },
    )

    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected price-to-beat response: {data!r}")

    open_price = data.get("openPrice")
    if open_price is None:
        raise RuntimeError(f"Price-to-beat response has no openPrice: {data!r}")

    return {"price_to_beat": float(open_price), "raw": data}
