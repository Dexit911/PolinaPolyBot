"""Interprets trading/orders/tracker.py's fill/cancel events for one
session -- promoting a filled entry, opening/closing exit brackets, and
routing a closed position to the right settlement path. Orchestration
only; the mechanics (placing/cancelling/polling one order) live in
trading/orders/, same split as this package's own execute_signal.py vs
trading/execution.py.
"""

from __future__ import annotations

from collections.abc import Mapping

from bot.settlement import settle_bracket_fill
from strategies.base import BaseStrategy
from trading.orders.bracket import BracketManager
from trading.orders.tracker import OrderFillEvent
from trading.orders.types import OrderPurpose, OrderStatus, RestingOrderHandle
from trading.profiles import ProfileRuntime
from trading.session_state import SessionState
from trading.trade_history import TradeHistory


def gather_open_handles(session_state: SessionState) -> list[RestingOrderHandle]:
    """Every resting order still worth polling this tick -- pending
    entries plus both legs of any open bracket. bot/session/run.py calls
    this once per tick to build trading/orders/tracker.py::
    RestingOrderTracker.poll()'s `handles` argument.
    """
    handles = list(session_state.pending_orders.values())
    for bracket_handles in session_state.open_brackets.values():
        if bracket_handles.take_profit is not None:
            handles.append(bracket_handles.take_profit)
        if bracket_handles.stop_loss is not None:
            handles.append(bracket_handles.stop_loss)
    return handles


async def handle_resting_order_events(
    *,
    events: list[OrderFillEvent],
    session_state: SessionState,
    profile_runtimes: Mapping[str, ProfileRuntime],
    strategy: BaseStrategy,
    bracket_manager: BracketManager,
    trade_history: TradeHistory,
    bot_id: str | None,
    strategy_key: str | None,
    market_key: str,
    now_ms: int,
) -> None:
    for event in events:
        runtime = profile_runtimes.get(event.handle.profile_id)
        if runtime is None:
            continue

        if event.handle.purpose == OrderPurpose.ENTRY:
            await _handle_entry_event(
                event=event,
                runtime=runtime,
                session_state=session_state,
                strategy=strategy,
                bracket_manager=bracket_manager,
                now_ms=now_ms,
            )
        else:
            await _handle_exit_leg_event(
                event=event,
                runtime=runtime,
                session_state=session_state,
                bracket_manager=bracket_manager,
                trade_history=trade_history,
                bot_id=bot_id,
                strategy_key=strategy_key,
                market_key=market_key,
            )

    # A resting entry that got cancelled rather than filled resolves this
    # signal's fate as "nothing happened" -- but only once every wallet's
    # own attempt has resolved one way or another, and only if nothing
    # anywhere already filled (a real fill fires the True call eagerly,
    # inside _handle_entry_event, without waiting for every wallet).
    if (
        session_state.awaiting_entry_result
        and not session_state.pending_orders
        and not session_state.entries
    ):
        session_state.awaiting_entry_result = False
        strategy.on_order_result(submitted=False)


async def cleanup_unfilled_orders(
    *,
    session_state: SessionState,
    profile_runtimes: Mapping[str, ProfileRuntime],
    strategy: BaseStrategy,
    bracket_manager: BracketManager,
) -> None:
    """Called once the session's window has ended -- cancels whatever
    resting orders are still open rather than letting them ride into the
    next window.

    A still-pending entry never became a position, so there's nothing
    further to do for it once cancelled. A still-open bracket means its
    entry DID fill but neither exit leg did -- cancelling both legs and
    leaving the entry in session_state.entries untouched is the
    deliberate choice here: the position falls back to the ordinary
    hold-to-resolution path, settled the normal way once bot/runner.py
    calls bot/settlement.py::settle_session on this session.
    """
    for profile_id, handle in list(session_state.pending_orders.items()):
        runtime = profile_runtimes.get(profile_id)
        if runtime is not None:
            await runtime.executor.cancel_resting_order(handle)
    session_state.pending_orders.clear()
    session_state.pending_brackets.clear()

    for profile_id, handles in list(session_state.open_brackets.items()):
        runtime = profile_runtimes.get(profile_id)
        if runtime is not None:
            await bracket_manager.cancel_all(executor=runtime.executor, handles=handles)
    session_state.open_brackets.clear()

    if session_state.awaiting_entry_result:
        # An entry can only still be awaiting_entry_result here if it
        # never filled -- the moment one does, _handle_entry_event above
        # clears the flag right there, before this can ever run.
        session_state.awaiting_entry_result = False
        strategy.on_order_result(submitted=False)


async def _handle_entry_event(
    *,
    event: OrderFillEvent,
    runtime: ProfileRuntime,
    session_state: SessionState,
    strategy: BaseStrategy,
    bracket_manager: BracketManager,
    now_ms: int,
) -> None:
    handle = event.handle
    profile_id = handle.profile_id
    session_state.pending_orders.pop(profile_id, None)
    bracket_spec = session_state.pending_brackets.pop(profile_id, None)

    if event.status != OrderStatus.FILLED:
        return

    already_had_entry = bool(session_state.entries)
    session_state.record_entry(
        profile_id,
        outcome=handle.outcome,
        # No live price feed backs a resting-order entry the way a FOK
        # fill's snapshot does -- None, same as any strategy that never
        # requested LiveFeed.CURRENT_PRICE (see EntryContext's docstring).
        price_difference=None,
        entered_at_ms=now_ms,
        entry_price=handle.limit_price,
        amount_usd=handle.amount_usd,
    )

    if session_state.awaiting_entry_result and not already_had_entry:
        session_state.awaiting_entry_result = False
        strategy.on_order_result(submitted=True)

    if bracket_spec is not None:
        handles = await bracket_manager.open(
            executor=runtime.executor, profile_id=profile_id, spec=bracket_spec
        )
        if handles is not None:
            session_state.open_brackets[profile_id] = handles


async def _handle_exit_leg_event(
    *,
    event: OrderFillEvent,
    runtime: ProfileRuntime,
    session_state: SessionState,
    bracket_manager: BracketManager,
    trade_history: TradeHistory,
    bot_id: str | None,
    strategy_key: str | None,
    market_key: str,
) -> None:
    handle = event.handle
    profile_id = handle.profile_id
    if event.status != OrderStatus.FILLED:
        return

    sibling = session_state.bracket_sibling(profile_id, handle)
    session_state.open_brackets.pop(profile_id, None)
    entry = session_state.entries.get(profile_id)
    if entry is None:
        # Shouldn't happen -- a bracket only ever opens after its own
        # entry was recorded -- but there's no safe settlement to do
        # without the original entry_price/amount_usd, so just cancel the
        # sibling and stop rather than guess.
        if sibling is not None:
            await runtime.executor.cancel_resting_order(sibling)
        return

    if sibling is not None:
        await bracket_manager.on_leg_filled(executor=runtime.executor, filled=handle, sibling=sibling)

    await settle_bracket_fill(
        session_state=session_state,
        profile_id=profile_id,
        entry=entry,
        exit_price=handle.limit_price,
        close_reason=handle.purpose.value,
        trade_history=trade_history,
        profile_runtimes={profile_id: runtime},
        bot_id=bot_id,
        strategy_key=strategy_key,
        market_key=market_key,
    )
