"""CLOB order-book and server-time helpers.

Easy idea:
    CLOB is Polymarket's order-book API. This file should own things like:

    - Polymarket server time
    - Up/Down token order books
    - best ask / best bid calculations

Why separate it:
    These functions are about contract/token prices, not BTC/ETH oracle prices
    and not market slug discovery.

Current contents:
    The CLOB helpers have been moved out of market/fetcher.py. Other modules
    should import order-book/server-time helpers from here.
"""

from typing import Any

import aiohttp

from market.api import CLOB_API, request_json


async def get_polymarket_server_time(session: aiohttp.ClientSession) -> int:
    """Return Polymarket CLOB server time as Unix seconds."""
    value = await request_json(session, "GET", f"{CLOB_API}/time")
    if not isinstance(value, (int, float)):
        raise RuntimeError(f"Unexpected CLOB /time response: {value!r}")
    return int(value)


async def get_order_book(
    session: aiohttp.ClientSession,
    token_id: str,
) -> dict[str, Any]:
    """Fetch the CLOB order book for one outcome token."""
    data = await request_json(
        session,
        "GET",
        f"{CLOB_API}/book",
        params={"token_id": token_id},
    )
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected CLOB order-book response: {data!r}")
    return data


def best_ask(book: dict[str, Any]) -> float | None:
    """Return the lowest ask price from an order book."""
    asks = book.get("asks") or []
    prices: list[float] = []
    for level in asks:
        try:
            prices.append(float(level["price"]))
        except (KeyError, TypeError, ValueError):
            continue
    return min(prices) if prices else None


def best_bid(book: dict[str, Any]) -> float | None:
    """Return the highest bid price from an order book."""
    bids = book.get("bids") or []
    prices: list[float] = []
    for level in bids:
        try:
            prices.append(float(level["price"]))
        except (KeyError, TypeError, ValueError):
            continue
    return max(prices) if prices else None
