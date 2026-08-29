
"""Post-entry market diagnostics.

Purely observational. Once a trade has fired, the session's heartbeat loop
stops evaluating the strategy for the rest of the window (by design --
max_trades_per_session gates it), which meant we had zero visibility into
how price_difference moved between entry and resolution. This module reads
the same live_state that's already being updated by the background
listeners and logs a tick each time the main loop would otherwise have
done nothing, so we can later check whether a price-difference reversal
reliably precedes a loss (and doesn't fire on trades that go on to win)
before building any actual exit logic on top of it.

Never evaluates the strategy, never places orders, never changes what
session_rules allows. Read-only against live_state and session_state.
"""

from bot.heartbeat import strategy_live_feeds
from bot.logging_setup import log_diagnostic_event
from market.state import LiveMarketState
from strategies.base import BaseStrategy
from trading.session_state import SessionState


def record_post_entry_tick(
    *,
    live_state: LiveMarketState,
    strategy: BaseStrategy,
    session_state: SessionState,
) -> None:
    """Log one observation of how price_difference has moved since entry.

    No-op if no trade has been recorded yet this session, or if the live
    feeds the strategy relies on aren't available right now.
    """
    entry = session_state.any_entry
    if entry is None:
        return

    required_feeds = strategy_live_feeds(strategy)
    if live_state.missing_live_feeds(required_feeds):
        return

    snapshot = live_state.create_snapshot(required_feeds)

    # A strategy that never requested LiveFeed.CURRENT_PRICE has nothing
    # meaningful to observe here.
    if not snapshot.has_price_difference:
        return

    log_diagnostic_event(
        f"post_entry outcome={entry.outcome.value} "
        f"entry_diff={entry.price_difference} now_diff={snapshot.price_difference} "
        f"elapsed_ms={snapshot.captured_at_ms - entry.entered_at_ms}",
        event="post_entry_tick",
        market_slug=snapshot.market_slug,
        outcome=entry.outcome.value,
        entry_price_difference=str(entry.price_difference),
        current_price_difference=str(snapshot.price_difference),
        up_best_ask=str(snapshot.up_best_ask) if snapshot.up_best_ask is not None else None,
        down_best_ask=str(snapshot.down_best_ask) if snapshot.down_best_ask is not None else None,
        elapsed_ms=snapshot.captured_at_ms - entry.entered_at_ms,
    )
