"""Mutable trading state for one market session."""

from dataclasses import dataclass
from decimal import Decimal

from strategies.types import Outcome


@dataclass(frozen=True, slots=True)
class EntryContext:
    """What the market looked like at the moment we entered.

    Read-only after the trade fires -- it never feeds back into a trading
    decision. Three things consume it: bot/diagnostics.py (watching how
    price_difference moves after entry), trading/risk_rules.py (resolving
    win/loss for the consecutive-loss circuit breaker), and
    trading/trade_history.py (the same win/loss resolution, logged for
    the win/loss/profit-factor stats instead of the risk circuit breaker).
    """

    outcome: Outcome
    # None for strategies that don't request LiveFeed.CURRENT_PRICE at all --
    # optional on purpose, so entry recording doesn't depend on a feed a
    # given strategy never asked for. bot/diagnostics.py is the only
    # consumer, and already skips itself when this is unavailable.
    price_difference: Decimal | None
    entered_at_ms: int
    # For a live fill, the actual price Polymarket reports back (see
    # trading/execution.py::LiveExecutor._extract_actual_price) -- the exact
    # per-share cost the exchange charged. Falls back to the pre-trade ask
    # snapshot (bot/session/execute_signal.py::_ask_price_for_outcome) only
    # when there's no real fill to read back from, i.e. paper trades, where
    # it's a simulated estimate rather than something a real book confirmed.
    entry_price: Decimal
    amount_usd: Decimal


@dataclass(slots=True)
class SessionState:
    market_slug: str
    trade_count: int = 0
    entry: EntryContext | None = None

    def record_trade(
        self,
        *,
        outcome: Outcome | None = None,
        price_difference: Decimal | None = None,
        entered_at_ms: int | None = None,
        entry_price: Decimal | None = None,
        amount_usd: Decimal | None = None,
    ) -> None:
        self.trade_count += 1

        # price_difference is deliberately not required here -- see
        # EntryContext.price_difference above.
        have_entry_context = (
            outcome is not None
            and entered_at_ms is not None
            and entry_price is not None
            and amount_usd is not None
        )
        if self.entry is None and have_entry_context:
            self.entry = EntryContext(
                outcome=outcome,
                price_difference=price_difference,
                entered_at_ms=entered_at_ms,
                entry_price=entry_price,
                amount_usd=amount_usd,
            )
