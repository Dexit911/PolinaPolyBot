"""Slippage checks and the per-wallet fan-out -- the last step before a
strategy's trade signal either becomes one or more real orders (one per
enabled wallet that can afford it) or gets skipped for this window.
"""

from collections.abc import Mapping
from decimal import Decimal

from bot.heartbeat import HeartbeatResult
from bot.logging_setup import log_trade_event
from market.state import LiveMarketState, MarketSnapshot
from strategies.base import BaseStrategy
from strategies.types import Outcome, TimeInForce
from trading.orders.types import OrderPurpose
from trading.profiles import ProfileRuntime
from trading.session_state import SessionState


def _ask_price_for_outcome(snapshot: MarketSnapshot, outcome: Outcome) -> Decimal | None:
    return snapshot.up_best_ask if outcome == Outcome.UP else snapshot.down_best_ask


async def execute_trade_signal(
    *,
    result: HeartbeatResult,
    session_state: SessionState,
    live_state: LiveMarketState,
    profile_runtimes: Mapping[str, ProfileRuntime],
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
    # Checked once, before any wallet-specific logic below -- market
    # conditions, not a per-wallet concern.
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

    session_state.record_signal_attempt()

    # Per-wallet fan-out: no shared exclusivity between wallets or bots
    # (see CLAUDE.md's "Multi-wallet" section for why that's safe) --
    # every enabled wallet independently checks its own floor/ceiling
    # against its own cached balance and, if allowed, executes through
    # its own executor (which enforces that wallet's own max_trade_usd
    # ceiling internally). A wallet that's blocked or rejected just sits
    # this trade out; every other wallet still gets its own attempt.
    is_resting = order.time_in_force == TimeInForce.GTC
    any_filled = False
    any_placed = False
    for profile_id, runtime in profile_runtimes.items():
        if not runtime.profile.enabled:
            continue

        risk_result = await runtime.balance_service.check_global_risk()
        if not risk_result.allowed:
            log_trade_event(
                f"Skipping trade on wallet {profile_id}: {risk_result.reason}",
                event="wallet_blocked",
                profile_id=profile_id,
                reason=risk_result.reason,
            )
            continue

        if is_resting:
            # GTC entry: posts to the book and waits, rather than filling
            # (or failing) immediately -- bot/session/run.py's resting-
            # order tracker discovers the eventual fill/no-fill later, so
            # there's nothing to record_entry() yet.
            resting_result = await runtime.executor.place_resting_order(
                order, purpose=OrderPurpose.ENTRY, profile_id=profile_id
            )
            if not resting_result.success:
                log_trade_event(
                    f"Resting order rejected on wallet {profile_id}: {resting_result.reason}",
                    event="wallet_order_rejected",
                    profile_id=profile_id,
                    reason=resting_result.reason,
                )
                continue

            any_placed = True
            assert resting_result.handle is not None
            await runtime.balance_service.force_refresh()
            session_state.record_pending_order(
                profile_id, resting_result.handle, bracket=order.bracket
            )
            continue

        execution_result = await runtime.executor.execute(order)
        if not execution_result.success:
            log_trade_event(
                f"Order rejected on wallet {profile_id}: {execution_result.reason}",
                event="wallet_order_rejected",
                profile_id=profile_id,
                reason=execution_result.reason,
            )
            continue

        any_filled = True
        # The cache must reflect spent funds immediately, not wait out the
        # rest of BalanceService's TTL window -- the next risk check for
        # this same wallet (this bot's or a different bot's) could
        # otherwise see a stale, too-high balance.
        await runtime.balance_service.force_refresh()
        session_state.record_entry(
            profile_id,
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

    if is_resting:
        # A resting entry's fate isn't known yet -- only fire the result
        # now if nothing ever got as far as resting (every wallet
        # declined/was rejected), since then there's nothing left to
        # discover later. Otherwise defer: bot/session/run.py's tracker
        # loop makes this same call once the entry actually fills, or
        # once the window ends without it filling.
        if any_placed:
            session_state.awaiting_entry_result = True
        else:
            strategy.on_order_result(submitted=False)
        return

    strategy.on_order_result(submitted=any_filled)
