"""Gamma market-discovery helpers.

Easy idea:
    Gamma is where we ask, "What is the current market slug and token IDs?"

This file should own:
    - finding the current slug for a market config
    - parsing Gamma market responses
    - mapping outcomes to up/down token IDs

Why separate it:
    Slug/token discovery happens once per market session. It should not be mixed
    with live listeners or strategy evaluation.

Current contents:
    The Gamma helpers have been moved out of market/fetcher.py. Other modules
    should import market slug/token helpers from here.
"""

import asyncio
from decimal import Decimal
from typing import Any

import aiohttp

from configs.market_config import MarketConfig
from market.api import GAMMA_API, parse_json_array, request_json
from market.clob import get_polymarket_server_time
from strategies.types import Outcome


def normalize_market_response(data: Any) -> dict[str, Any] | None:
    """Gamma sometimes returns one market object and sometimes a list."""
    if isinstance(data, dict):
        return data
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return None


async def find_current_market(session: aiohttp.ClientSession, config: MarketConfig) -> tuple[dict[str, Any], int, int]:
    """Find the current configured market once Gamma token metadata is ready."""
    last_error: Exception | None = None

    for attempt in range(config.max_lookup_attempts):
        server_time = await get_polymarket_server_time(session)
        current_start = (
            server_time // config.window_seconds
        ) * config.window_seconds

        for start_ts in (current_start, current_start - config.window_seconds):
            slug = config.slug_for_start(start_ts)
            try:
                raw_market = await request_json(
                    session,
                    "GET",
                    f"{GAMMA_API}/markets/slug/{slug}",
                )
                market = normalize_market_response(raw_market)
                if market is None:
                    raise RuntimeError(
                        f"Unexpected Gamma market response for {slug}: {raw_market!r}"
                    )

                end_ts = start_ts + config.window_seconds
                is_time_match = start_ts <= server_time < end_ts
                is_open = not bool(market.get("closed", False))
                is_active = bool(market.get("active", True))

                # New markets can exist before token IDs are ready. Waiting here
                # prevents the rest of the bot from parsing empty token fields.
                token_raw = market.get("clobTokenIds")
                token_ready = bool(token_raw and str(token_raw).strip())

                if is_time_match and is_open and is_active and token_ready:
                    market["_resolved_slug"] = slug
                    return market, start_ts, server_time
            except Exception as exc:
                last_error = exc

        if attempt < config.max_lookup_attempts - 1:
            await asyncio.sleep(config.lookup_retry_seconds)

    raise RuntimeError(
        f"Could not obtain the current {config.key} market with ready token IDs. "
        f"Last error: {last_error!r}"
    )


async def get_market_for_start(
    session: aiohttp.ClientSession,
    config: MarketConfig,
    start_ts: int,
) -> tuple[dict[str, Any], int, int]:
    """Load one exact slug/window once Gamma token metadata is ready."""
    slug = config.slug_for_start(start_ts)
    last_error: Exception | None = None

    for attempt in range(config.max_lookup_attempts):
        server_time = await get_polymarket_server_time(session)

        try:
            raw_market = await request_json(
                session,
                "GET",
                f"{GAMMA_API}/markets/slug/{slug}",
            )
            market = normalize_market_response(raw_market)
            if market is None:
                raise RuntimeError(
                    f"Unexpected Gamma market response for {slug}: {raw_market!r}"
                )

            is_open = not bool(market.get("closed", False))
            is_active = bool(market.get("active", True))
            token_raw = market.get("clobTokenIds")
            token_ready = bool(token_raw and str(token_raw).strip())

            if is_open and is_active and token_ready:
                market["_resolved_slug"] = slug
                return market, start_ts, server_time

            last_error = RuntimeError(
                f"Gamma market {slug} is not ready yet: "
                f"open={is_open}, active={is_active}, token_ready={token_ready}"
            )
        except Exception as exc:
            last_error = exc

        if attempt < config.max_lookup_attempts - 1:
            await asyncio.sleep(config.lookup_retry_seconds)

    raise RuntimeError(
        f"Could not obtain {config.key} market for exact start {start_ts}. "
        f"Slug: {slug}. Last error: {last_error!r}"
    )


def get_outcome_tokens(
    market: dict[str, Any],
) -> tuple[dict[str, str], dict[str, float | None]]:
    """Map Gamma outcomes into the CLOB token IDs the bot can trade/watch."""
    outcomes = parse_json_array(market.get("outcomes"), "outcomes", required=True)
    token_ids = parse_json_array(
        market.get("clobTokenIds"), "clobTokenIds", required=True
    )

    if len(outcomes) != len(token_ids):
        raise RuntimeError(
            "Gamma outcomes and clobTokenIds have different lengths: "
            f"{len(outcomes)} vs {len(token_ids)}"
        )

    # outcomePrices is informational only and can legitimately be empty while
    # the market is initializing. It must never stop the snapshot.
    gamma_price_values = parse_json_array(
        market.get("outcomePrices"), "outcomePrices", required=False
    )

    tokens: dict[str, str] = {}
    gamma_prices: dict[str, float | None] = {"up": None, "down": None}

    for index, (outcome, token_id) in enumerate(zip(outcomes, token_ids)):
        normalized = str(outcome).strip().lower()
        if normalized in {"up", "yes"}:
            key = "up"
        elif normalized in {"down", "no"}:
            key = "down"
        else:
            continue

        tokens[key] = str(token_id)
        if index < len(gamma_price_values):
            try:
                gamma_prices[key] = float(gamma_price_values[index])
            except (TypeError, ValueError):
                gamma_prices[key] = None

    if "up" not in tokens or "down" not in tokens:
        raise RuntimeError(f"Could not map Up/Down outcomes: {outcomes!r}")

    return tokens, gamma_prices


def _winner_from_outcomes(outcomes: list[Any], prices: list[Any]) -> Outcome | None:
    """Used by get_resolved_outcome() below to turn Gamma's two parallel
    arrays (["Up", "Down"], ["1", "0"]) into "which one actually won".

    A resolved binary market settles its winning outcome price at 1 --
    anything short of decisively over half isn't a real settlement yet
    (e.g. still 0.5/0.5, or a "closed" market pending resolution).
    """
    if not outcomes or len(outcomes) != len(prices):
        return None

    winning_key: str | None = None
    winning_price = Decimal("-1")
    for outcome, price in zip(outcomes, prices):
        normalized = str(outcome).strip().lower()
        if normalized in {"up", "yes"}:
            key = "up"
        elif normalized in {"down", "no"}:
            key = "down"
        else:
            continue

        try:
            price_decimal = Decimal(str(price))
        except Exception:
            continue

        if price_decimal > winning_price:
            winning_price = price_decimal
            winning_key = key

    if winning_key is None or winning_price < Decimal("0.5"):
        return None

    return Outcome.UP if winning_key == "up" else Outcome.DOWN


async def get_resolved_outcome(
    session: aiohttp.ClientSession,
    slug: str,
) -> Outcome | None:
    """Ask Gamma which side actually won a market, once it has resolved.

    This is Polymarket's own settlement -- ground truth for win/loss
    bookkeeping (trading/trade_history.py). Wrapped by trading/outcome_
    resolution.py::resolve_session_outcome(), which callers elsewhere
    should use instead of this function directly -- there's no self-
    computed fallback (removed on purpose: a wrong-but-confident guess is
    worse than a gap that trading/pending_resolution.py retries later).

    Returns None whenever the real outcome isn't known yet -- market still
    open, not yet settled, or a malformed/inconclusive response -- so
    callers can fall back rather than record a guess.
    """
    try:
        raw_market = await request_json(
            session, "GET", f"{GAMMA_API}/markets/slug/{slug}"
        )
    except Exception:
        return None

    market = normalize_market_response(raw_market)
    if market is None or not bool(market.get("closed", False)):
        return None

    outcomes = parse_json_array(market.get("outcomes"), "outcomes", required=False)
    prices = parse_json_array(
        market.get("outcomePrices"), "outcomePrices", required=False
    )
    return _winner_from_outcomes(outcomes, prices)
