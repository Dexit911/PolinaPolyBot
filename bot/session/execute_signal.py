"""Slippage checks, shared-slot arbitration, and handing an order to the
executor -- the last step before a strategy's trade signal either becomes
a real order or gets skipped for this window.
"""

from decimal import Decimal

from bot.heartbeat import HeartbeatResult
from bot.logging_setup import log_trade_event
from market.state import LiveMarketState, MarketSnapshot
from strategies.base import BaseStrategy
from strategies.types import Outcome
from trading.execution import TradeExecutor
from trading.funds import BalanceService, TradingSlotArbiter
from trading.session_state import SessionState


def _ask_price_for_outcome(snapshot: MarketSnapshot, outcome: Outcome) -> Decimal | None:
    return snapshot.up_best_ask if outcome == Outcome.UP else snapshot.down_best_ask


async def execute_trade_signal(
    *,
    result: HeartbeatResult,
    executor: TradeExecutor,
    session_state: SessionState,
    live_state: LiveMarketState,
    arbiter: TradingSlotArbiter,
    balance_service: BalanceService,
    bot_id: str,
    strategy: BaseStrategy,
) -> None:
    if not result.has_trade_signal:
        return

    if result.strategy_result is None or result.strategy_result.order is None:
        return

    order = result.strategy_result.order
    snapshot = result.snapshot
    if snapshot is None:
        return

    entry_ask_price = _ask_price_for_outcome(snapshot, order.outcome)

    # Buy slippage: only blocks the trade if the ask has dropped past the
    # allowance since the strategy decided -- a rise never blocks it, no
    # matter how large. This can't be expressed as the order's own price
    # (that can only ever be a ceiling, never a floor -- see
    # strategies/polina.py::PolinaSettings.buy_slippage), so it's checked
    # here, right before submission, against a freshly read current ask.
    if order.buy_slippage is not None:
        current_ask = (
            live_state.up_best_ask if order.outcome == Outcome.UP else live_state.down_best_ask
        )
        if entry_ask_price is None or current_ask is None:
            log_trade_event(
                "Skipping trade: ask price unavailable for buy-slippage check",
                event="trade_skipped",
                reason="buy_slippage_ask_unavailable",
            )
            strategy.on_order_result(submitted=False)
            return

        if current_ask < entry_ask_price - order.buy_slippage:
            log_trade_event(
                f"Skipping trade: {order.outcome.value.upper()} ask dropped from "
                f"{entry_ask_price} to {current_ask}, past buy_slippage {order.buy_slippage}",
                event="trade_skipped",
                reason="buy_slippage",
                entry_ask_price=str(entry_ask_price),
                current_ask=str(current_ask),
                buy_slippage=str(order.buy_slippage),
            )
            strategy.on_order_result(submitted=False)
            return

    # Same idea, on price_difference instead of the ask price: only blocks
    # if the signal itself moved against this outcome past the allowance.
    # UP entered on a positive difference -- blocks if it fell too far.
    # DOWN entered on a negative difference -- blocks if it rose too far
    # (i.e. moved back toward/through zero). Either side moving further in
    # its own favor never blocks, no matter how large.
    if order.price_difference_slippage is not None:
        if live_state.current_price is None:
            log_trade_event(
                "Skipping trade: current price unavailable for "
                "price-difference slippage check",
                event="trade_skipped",
                reason="price_difference_slippage_price_unavailable",
            )
            strategy.on_order_result(submitted=False)
            return

        entry_difference = snapshot.price_difference
        current_difference = live_state.current_price - live_state.price_to_beat
        allowance = order.price_difference_slippage

        breached = (
            current_difference < entry_difference - allowance
            if order.outcome == Outcome.UP
            else current_difference > entry_difference + allowance
        )
        if breached:
            log_trade_event(
                f"Skipping trade: price difference moved from {entry_difference} to "
                f"{current_difference}, past price_difference_slippage {allowance}",
                event="trade_skipped",
                reason="price_difference_slippage",
                entry_difference=str(entry_difference),
                current_difference=str(current_difference),
                price_difference_slippage=str(allowance),
            )
            strategy.on_order_result(submitted=False)
            return

    # Shared-wallet gate: only the bot holding the trading slot may place
    # an order (see trading/funds::TradingSlotArbiter). Denied claims
    # skip this window's trade entirely -- never queued -- so a lower-
    # priority bot's history/catalog still keeps updating normally while
    # blocked.
    claim = await arbiter.try_claim(bot_id)
    if not claim.granted:
        log_trade_event(
            f"Skipping trade: trading slot unavailable ({claim.reason})",
            event="slot_blocked",
            reason=claim.reason,
        )
        strategy.on_order_result(submitted=False, slot_denied=True)
        return

    if claim.reason == "granted":
        # Only a genuinely new grant, not "already holding" (a mid-cycle
        # strategy re-claiming across sessions) -- see trading/funds::
        # TradingSlotArbiter.try_claim(). Lets a UI (ui/log_hub.py) derive
        # "who holds the slot right now" from the log stream alone, since
        # the arbiter itself is in-process and never crosses the bot
        # subprocess boundary (see ui/bot_process.py).
        log_trade_event("Trading slot claimed", event="slot_claimed")

    execution_result = await executor.execute(order)
    strategy.on_order_result(submitted=execution_result.success)

    if execution_result.success:
        # The cache must reflect spent funds immediately, not wait out the
        # rest of BalanceService's TTL window -- the next risk check (this
        # bot's or another's) could otherwise see a stale, too-high balance.
        await balance_service.force_refresh()
        session_state.record_trade(
            outcome=order.outcome,
            # None for strategies that never requested LiveFeed.CURRENT_
            # PRICE -- see MarketSnapshot.has_price_difference and
            # EntryContext.price_difference.
            price_difference=(
                snapshot.price_difference if snapshot.has_price_difference else None
            ),
            entered_at_ms=snapshot.captured_at_ms,
            # The real fill price Polymarket reports beats the pre-trade ask
            # snapshot whenever a live order's response carried one (see
            # TradeExecutor.execute/LiveExecutor._extract_actual_price) --
            # PaperExecutor never sets it, so paper trades keep using the
            # snapshot ask as their only estimate.
            entry_price=(
                execution_result.actual_price
                if execution_result.actual_price is not None
                else entry_ask_price
            ),
            amount_usd=order.amount_usd,
        )

    # Release right away once this decision is fully resolved (filled or
    # not) if the strategy has no reason to keep exclusive access -- e.g.
    # Polina places at most one trade per session and never enters a
    # cross-session recovery, so once that trade is placed there is
    # nothing left for it to do with the slot; holding it until this
    # session's window ends would starve a different-timeframe bot for no
    # reason (this is what used to make two Polina bots on different
    # timeframes look like they were "waiting on" each other). Skipped
    # when the strategy already considers itself mid-cycle (e.g.
    # CandleStreak sets its pending state as part of deciding to bet,
    # before execution is attempted, and has_open_trade_cycle stays True
    # until the cycle resolves) -- that case releases the normal way, via
    # bot/runner.py's post-resolution check.
    if not strategy.has_open_trade_cycle:
        await arbiter.release(bot_id)
        log_trade_event("Trading slot released", event="slot_released")