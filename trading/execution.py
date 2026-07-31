"""Order execution boundary.

This file owns the act of executing an order. PaperExecutor is a dry-run
that never leaves the process. LiveExecutor places real orders against
Polymarket's CLOB via py_clob_client_v2. Both implement the same
TradeExecutor shape, so callers (bot/session/execute_signal.py) don't
need to know or care which one is active.
"""

import asyncio
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from py_clob_client_v2 import AssetType, BalanceAllowanceParams, ClobClient, MarketOrderArgs, OrderType
from py_clob_client_v2.exceptions import PolyApiException, PolyException

from bot.logging_setup import log_trade_event
from strategies.result import OrderIntent
from strategies.types import OrderSide


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    success: bool
    reason: str
    raw_response: dict[str, Any] | None = None
    # The price Polymarket actually filled at, read back from raw_response --
    # None for PaperExecutor (nothing real to read back) or when a live fill's
    # response didn't carry parseable amounts. Callers (bot/session/
    # execute_signal.py) fall back to the pre-trade snapshot ask when this is
    # None, since that's the only price estimate they have without it.
    actual_price: Decimal | None = None


class TradeExecutor(Protocol):
    async def execute(self, order: OrderIntent) -> ExecutionResult: ...

    async def get_balance_usd(self) -> Decimal | None:
        """Real wallet balance, for cross-session risk-rule checks.

        Returns None where there's no real wallet to check (paper trading)
        or the balance genuinely can't be confirmed right now -- callers
        must treat None as "unknown", not as a zero balance.
        """
        ...


class PaperExecutor:
    async def execute(self, order: OrderIntent) -> ExecutionResult:
        result = ExecutionResult(
            success=True,
            reason=f"Paper trade accepted: {order}",
        )
        log_trade_event(
            result.reason,
            event="trade_execution",
            success=result.success,
            reason=result.reason,
            limit_price=str(order.limit_price) if order.limit_price is not None else None,
            time_in_force=order.time_in_force.value if order.time_in_force else None,
        )
        return result

    async def get_balance_usd(self) -> Decimal | None:
        return None


class LiveExecutor:
    """Places real orders against Polymarket's CLOB.

    Two independent checks run before every order reaches the exchange:
    a hard ceiling (max_live_trade_usd, enforced regardless of what the
    strategy requests) and a real USDC balance check. py_clob_client_v2 is
    a synchronous (httpx-based) client, so every call into it is offloaded
    via asyncio.to_thread -- this process also runs the order-book poller
    and the Chainlink listener on the same event loop, and a blocking call
    would stall both.

    get_balance_allowance()'s "balance" field is raw on-chain USDC units
    (6 decimals), not a dollar amount -- confirmed against a live account
    showing a $13 balance reported as "13000000". _extract_balance()
    divides by _USDC_DECIMALS below to get back to dollars before it's
    compared against amount_usd or the risk-rule wallet thresholds. The
    hard max_live_trade_usd ceiling above does not depend on this and
    holds regardless.
    """

    _USDC_DECIMALS = Decimal(10) ** 6

    def __init__(self, client: ClobClient, max_live_trade_usd: Decimal) -> None:
        self._client = client
        self._max_live_trade_usd = max_live_trade_usd

    async def execute(self, order: OrderIntent) -> ExecutionResult:
        if order.amount_usd is None:
            return self._reject(order, "Order has no amount_usd")

        if order.amount_usd > self._max_live_trade_usd:
            return self._reject(
                order,
                f"Order amount ${order.amount_usd} exceeds max_live_trade_usd "
                f"${self._max_live_trade_usd}",
            )

        try:
            balance_response = await asyncio.to_thread(
                self._client.get_balance_allowance,
                BalanceAllowanceParams(asset_type=AssetType.COLLATERAL),
            )
        except (PolyException, PolyApiException) as exc:
            return self._reject(order, f"Balance check failed: {exc}")

        available = self._extract_balance(balance_response)
        if available is not None and available < order.amount_usd:
            return self._reject(
                order,
                f"Insufficient balance: ${available} < ${order.amount_usd}",
                raw_response=balance_response,
            )

        order_args = MarketOrderArgs(
            token_id=order.token_id,
            amount=float(order.amount_usd),
            side=order.side.value.upper(),
            price=float(order.limit_price) if order.limit_price is not None else 0.0,
            order_type=OrderType.FOK,
        )

        try:
            response = await asyncio.to_thread(
                self._client.create_and_post_market_order,
                order_args=order_args,
                order_type=OrderType.FOK,
            )
        except (PolyException, PolyApiException) as exc:
            return self._reject(
                order,
                f"Order failed: {exc}",
                raw_response=getattr(exc, "error_msg", None),
            )

        success = self._response_indicates_success(response)
        raw_response = response if isinstance(response, dict) else None
        result = ExecutionResult(
            success=success,
            reason=f"Live order {'accepted' if success else 'rejected'}: {response}",
            raw_response=raw_response,
            actual_price=self._extract_actual_price(order, raw_response) if success else None,
        )
        self._log(order, result)
        return result

    async def get_balance_usd(self) -> Decimal | None:
        """Query the real USDC balance, for risk-rule checks between sessions.

        Returns None (rather than raising) on any API failure -- a
        transient hiccup here must read as "can't confirm the balance",
        not as a stop-floor breach.
        """
        try:
            balance_response = await asyncio.to_thread(
                self._client.get_balance_allowance,
                BalanceAllowanceParams(asset_type=AssetType.COLLATERAL),
            )
        except (PolyException, PolyApiException):
            return None
        return self._extract_balance(balance_response)

    def _reject(self, order: OrderIntent, reason: str, *, raw_response: Any = None) -> ExecutionResult:
        result = ExecutionResult(success=False, reason=reason, raw_response=raw_response)
        self._log(order, result)
        return result

    def _log(self, order: OrderIntent, result: ExecutionResult) -> None:
        log_trade_event(
            result.reason,
            event="trade_execution",
            level=logging.INFO if result.success else logging.ERROR,
            success=result.success,
            reason=result.reason,
            limit_price=str(order.limit_price) if order.limit_price is not None else None,
            time_in_force=order.time_in_force.value if order.time_in_force else None,
            raw_response=str(result.raw_response) if result.raw_response is not None else None,
        )

    @classmethod
    def _extract_balance(cls, response: Any) -> Decimal | None:
        if not isinstance(response, dict):
            return None
        value = response.get("balance")
        if value is None:
            return None
        try:
            return Decimal(str(value)) / cls._USDC_DECIMALS
        except Exception:
            return None

    @staticmethod
    def _extract_actual_price(order: OrderIntent, response: dict[str, Any] | None) -> Decimal | None:
        """The price Polymarket actually placed the order at, back-computed
        from the filled makingAmount/takingAmount the exchange echoes in the
        order response -- both scaled by the same fixed-point factor, so
        their ratio is the real per-share price regardless of that factor.
        This is the source of truth for stats; the pre-trade ask snapshot
        (bot/session/execute_signal.py::_ask_price_for_outcome) is only ever
        an estimate of what the strategy saw before slippage/book movement.
        """
        if response is None:
            return None
        try:
            making = Decimal(str(response["makingAmount"]))
            taking = Decimal(str(response["takingAmount"]))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return None

        if order.side == OrderSide.BUY:
            if taking == 0:
                return None
            return making / taking
        if making == 0:
            return None
        return taking / making

    @staticmethod
    def _response_indicates_success(response: Any) -> bool:
        if not isinstance(response, dict):
            return False
        # A transaction hash only exists if the trade actually settled
        # on-chain -- that's real proof, unlike self-reported status fields
        # the API could word inconsistently. Trust it over everything else,
        # since treating a real fill as a failure is what lets
        # max_trades_per_session get silently bypassed.
        if response.get("transactionsHashes"):
            return True
        # Polymarket always includes "errorMsg" in the response, even on
        # success, where it's just "". Check for actual content, not just
        # key presence -- otherwise every successful order is misread as a
        # rejection and max_trades_per_session never trips.
        if response.get("error") or response.get("errorMsg"):
            return False
        return bool(response.get("success", True))


class SwitchableExecutor:
    """Wraps a live executor with a one-way escape hatch to paper trading.

    Starts out delegating every call to `live`. trip_to_paper() flips it to
    delegate to `paper` instead, permanently, for the rest of the process --
    there's no switching back, since the whole point is "stop risking real
    money for the rest of this run" (see trading/funds::LiveLossGuard, the
    only intended caller of trip_to_paper()). Once tripped, get_balance_usd()
    returns None like any paper executor, which is also what makes
    trading/funds::BalanceService's wallet floor/ceiling checks stop
    applying -- same as running with --live omitted entirely.
    """

    def __init__(self, live: TradeExecutor, paper: TradeExecutor) -> None:
        self._live = live
        self._paper = paper
        self._active: TradeExecutor = live

    @property
    def is_live(self) -> bool:
        return self._active is self._live

    def trip_to_paper(self, reason: str) -> None:
        if not self.is_live:
            return
        self._active = self._paper
        log_trade_event(
            f"Switching to PAPER mode: {reason}",
            event="live_trading_disabled",
            level=logging.WARNING,
            reason=reason,
        )

    async def execute(self, order: OrderIntent) -> ExecutionResult:
        return await self._active.execute(order)

    async def get_balance_usd(self) -> Decimal | None:
        return await self._active.get_balance_usd()
