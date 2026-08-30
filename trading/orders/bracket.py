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
    # None means that leg was never requested (BracketSpec.take_profit/
    # stop_loss was None) -- not a placement failure. open() below never
    # returns a BracketHandles with a None where a leg *was* requested but
    # failed to place; that case returns None (no bracket at all) instead.
    take_profit: RestingOrderHandle | None
    stop_loss: RestingOrderHandle | None


class BracketManager:
    async def open(
        self, *, executor: TradeExecutor, profile_id: str, spec: BracketSpec
    ) -> BracketHandles | None:
        """Place whichever exit leg(s) spec actually requests. Returns
        None if any *requested* leg is rejected, after cancelling whichever
        requested leg *did* place -- a partially-placed two-leg bracket
        (take-profit posted, stop-loss rejected, or vice versa) is worse
        than no bracket at all, since it leaves the position exposed on the
        side that failed to post. A spec that only ever requested one leg
        has nothing to leave "exposed" on the other side -- see
        strategies/result.py::BracketSpec's own docstring.
        """
        tp_result = (
            await executor.place_resting_order(
                spec.take_profit, purpose=OrderPurpose.TAKE_PROFIT, profile_id=profile_id
            )
            if spec.take_profit is not None
            else None
        )
        sl_result = (
            await executor.place_resting_order(
                spec.stop_loss, purpose=OrderPurpose.STOP_LOSS, profile_id=profile_id
            )
            if spec.stop_loss is not None
            else None
        )

        tp_ok = tp_result is None or tp_result.success
        sl_ok = sl_result is None or sl_result.success

        if tp_ok and sl_ok:
            return BracketHandles(
                take_profit=tp_result.handle if tp_result is not None else None,
                stop_loss=sl_result.handle if sl_result is not None else None,
            )

        log_trade_event(
            f"Bracket open failed for wallet {profile_id}: "
            f"take_profit={tp_result.reason if tp_result is not None else 'not requested'!r} "
            f"stop_loss={sl_result.reason if sl_result is not None else 'not requested'!r}",
            event="bracket_open_failed",
            profile_id=profile_id,
            take_profit_reason=tp_result.reason if tp_result is not None else None,
            stop_loss_reason=sl_result.reason if sl_result is not None else None,
        )
        if tp_result is not None and tp_result.handle is not None:
            await executor.cancel_resting_order(tp_result.handle)
        if sl_result is not None and sl_result.handle is not None:
            await executor.cancel_resting_order(sl_result.handle)
        return None

    async def on_leg_filled(
        self,
        *,
        executor: TradeExecutor,
        filled: RestingOrderHandle,
        sibling: RestingOrderHandle | None,
    ) -> None:
        """One leg of a bracket filled -- cancel the other (OCO). No-op if
        there was no sibling to begin with (a single-leg bracket).
        """
        if sibling is None:
            return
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
        """Window ended with neither leg filled -- cancel whichever leg(s)
        were actually placed, caller falls back to letting the entry
        resolve normally.
        """
        if handles.take_profit is not None:
            await executor.cancel_resting_order(handles.take_profit)
        if handles.stop_loss is not None:
            await executor.cancel_resting_order(handles.stop_loss)
