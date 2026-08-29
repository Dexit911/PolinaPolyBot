"""OCO (one-cancels-other) take-profit/stop-loss bracket management.

Stateless -- every method takes the executor and handle(s) it needs
directly rather than holding its own registry, so the caller (bot/
session/run.py, via trading/session_state.py) owns where bracket state
actually lives. This mirrors trading/orders/tracker.py: mechanics live
here, "what a fill means for this session" stays with the caller.
"""

from dataclasses import dataclass

from bot.logging_setup import log_trade_event
from strategies.result import BracketSpec
from trading.execution import TradeExecutor
from trading.orders.types import OrderPurpose, RestingOrderHandle


@dataclass(frozen=True, slots=True)
class BracketHandles:
    take_profit: RestingOrderHandle
    stop_loss: RestingOrderHandle


class BracketManager:
    async def open(
        self, *, executor: TradeExecutor, profile_id: str, spec: BracketSpec
    ) -> BracketHandles | None:
        """Place both exit legs. Returns None if either is rejected,
        after cancelling whichever leg *did* place -- a single-sided
        resting exit (take-profit with no stop-loss, or vice versa) is
        worse than no bracket at all, since it leaves the position
        exposed on the side that failed to post.
        """
        tp_result = await executor.place_resting_order(
            spec.take_profit, purpose=OrderPurpose.TAKE_PROFIT, profile_id=profile_id
        )
        sl_result = await executor.place_resting_order(
            spec.stop_loss, purpose=OrderPurpose.STOP_LOSS, profile_id=profile_id
        )

        if tp_result.success and sl_result.success:
            assert tp_result.handle is not None and sl_result.handle is not None
            return BracketHandles(take_profit=tp_result.handle, stop_loss=sl_result.handle)

        log_trade_event(
            f"Bracket open failed for wallet {profile_id}: "
            f"take_profit={tp_result.reason!r} stop_loss={sl_result.reason!r}",
            event="bracket_open_failed",
            profile_id=profile_id,
            take_profit_reason=tp_result.reason,
            stop_loss_reason=sl_result.reason,
        )
        if tp_result.handle is not None:
            await executor.cancel_resting_order(tp_result.handle)
        if sl_result.handle is not None:
            await executor.cancel_resting_order(sl_result.handle)
        return None

    async def on_leg_filled(
        self, *, executor: TradeExecutor, filled: RestingOrderHandle, sibling: RestingOrderHandle
    ) -> None:
        """One leg of a bracket filled -- cancel the other (OCO)."""
        await executor.cancel_resting_order(sibling)
        log_trade_event(
            f"Bracket leg {filled.purpose.value} filled for wallet "
            f"{filled.profile_id}, cancelling sibling {sibling.purpose.value}",
            event="bracket_leg_filled",
            profile_id=filled.profile_id,
            filled_purpose=filled.purpose.value,
            sibling_purpose=sibling.purpose.value,
        )

    async def cancel_all(self, *, executor: TradeExecutor, handles: BracketHandles) -> None:
        """Window ended with neither leg filled -- cancel both, caller
        falls back to letting the entry resolve normally.
        """
        await executor.cancel_resting_order(handles.take_profit)
        await executor.cancel_resting_order(handles.stop_loss)
