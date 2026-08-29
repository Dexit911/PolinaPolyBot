"""Polls open resting orders each tick and reports fill/cancel events.

Purely mechanical -- it doesn't decide what a fill *means* (a filled
entry vs. a filled bracket leg); that's the caller's job (bot/session/
run.py), same layering as bot/heartbeat.py never placing orders itself.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal

import aiohttp

from market.clob import best_ask, best_bid, get_order_book
from trading.execution import TradeExecutor
from trading.orders.types import BestPrices, OrderStatus, RestingOrderHandle

logger = logging.getLogger(__name__)

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)


@dataclass(frozen=True, slots=True)
class OrderFillEvent:
    handle: RestingOrderHandle
    status: OrderStatus


class RestingOrderTracker:
    """Owns its own aiohttp session, same lifecycle pattern as market/
    listeners.py::run_order_book_updater -- created once per market
    session, closed in the caller's `finally` block.
    """

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def poll(
        self,
        *,
        handles: Iterable[RestingOrderHandle],
        executors: Mapping[str, TradeExecutor],
    ) -> list[OrderFillEvent]:
        """Poll every given handle's status once. executors is keyed by
        profile_id (see trading/profiles.py::ProfileRuntime), same shape
        bot/session/execute_signal.py already fans out over. Only returns
        events for handles that changed away from OPEN -- callers don't
        need to see "still resting" every tick.
        """
        handles = list(handles)
        if not handles:
            return []

        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT)

        prices_by_token = await self._fetch_prices({handle.token_id for handle in handles})

        events: list[OrderFillEvent] = []
        for handle in handles:
            executor = executors.get(handle.profile_id)
            if executor is None:
                # Wallet was disabled/removed mid-session -- nothing to
                # poll it with; leave it be rather than guessing a status.
                continue
            status = await executor.poll_resting_order(
                handle, market_price=prices_by_token.get(handle.token_id)
            )
            if status != OrderStatus.OPEN:
                events.append(OrderFillEvent(handle=handle, status=status))
        return events

    async def _fetch_prices(self, token_ids: set[str]) -> dict[str, BestPrices]:
        """One order-book fetch per distinct token per call, even if
        several handles (different wallets, or an entry plus its two
        bracket legs) share a token -- mirrors the per-call dedup cache
        already in trading/pending_resolution.py::retry_pending_resolutions.
        """
        assert self._session is not None
        prices: dict[str, BestPrices] = {}
        for token_id in token_ids:
            try:
                book = await get_order_book(self._session, token_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Order-book fetch failed for token %s; treating as no price", token_id
                )
                prices[token_id] = BestPrices(best_bid=None, best_ask=None)
                continue
            prices[token_id] = BestPrices(
                best_bid=_optional_decimal(best_bid(book)),
                best_ask=_optional_decimal(best_ask(book)),
            )
        return prices


def _optional_decimal(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))
