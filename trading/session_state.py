"""Mutable trading state for one market session."""

from dataclasses import dataclass, field
from decimal import Decimal

from strategies.result import BracketSpec
from strategies.types import Outcome
from trading.orders.bracket import BracketHandles
from trading.orders.types import OrderPurpose, RestingOrderHandle


@dataclass(frozen=True, slots=True)
class EntryContext:
    """What the market looked like at the moment we entered, for one
    wallet's fill.

    Read-only after the trade fires -- it never feeds back into a trading
    decision. Three things consume it: bot/diagnostics.py (watching how
    price_difference moves after entry), trading/risk_rules.py (resolving
    win/loss for the consecutive-loss circuit breaker, via
    SessionState.any_entry), and trading/trade_history.py (per-wallet
    win/loss resolution, logged for the win/loss/profit-factor stats
    instead of the risk circuit breaker).

    outcome/price_difference/entered_at_ms are the same for every wallet
    that filled this session's signal -- one strategy decision, evaluated
    once (see bot/session/execute_signal.py). Only entry_price/amount_usd
    can differ per wallet: entry_price because each wallet's own fill
    response can carry a different actual price, amount_usd because each
    wallet's own max_trade_usd ceiling can cap the strategy's requested
    amount differently.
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
    # How many trade *signals* this bot has acted on this session -- what
    # trading/session_rules.py::check_session_rules' max_trades_per_session
    # counts against. Incremented once per execute_trade_signal() call
    # that had a real signal to act on, regardless of how many wallets
    # that signal fans out to (see record_signal_attempt()) -- a signal
    # that fills on 3 wallets is still one trade attempt this session, not
    # three.
    trade_count: int = 0
    # profile_id -> that wallet's own fill this session. Empty means no
    # wallet took this session's signal (either nothing was signalled, or
    # every enabled wallet's own risk rules blocked it / the order was
    # rejected -- see bot/session/execute_signal.py's fan-out).
    entries: dict[str, EntryContext] = field(default_factory=dict)

    # profile_id -> that wallet's own still-open resting (GTC) order for
    # this session's signal -- deliberately separate from `entries`
    # (fills only, see its own docstring above; a resting order that
    # hasn't filled yet is not a fill). trading/orders/tracker.py polls
    # these each tick (bot/session/run.py); once one reports FILLED, the
    # caller removes it here and calls record_entry() below, exactly as
    # the FOK path already does today.
    pending_orders: dict[str, RestingOrderHandle] = field(default_factory=dict)

    # profile_id -> the exit bracket to open once that wallet's pending
    # entry above fills, for a GTC entry that requested one (see
    # strategies/result.py::OrderIntent.bracket). Only ever set for
    # profile_ids also placed into pending_orders at the same time;
    # popped the moment that entry's fill is handled.
    pending_brackets: dict[str, BracketSpec] = field(default_factory=dict)

    # True from the moment bot/session/execute_signal.py places at least
    # one pending GTC entry until bot/session/run.py makes the deferred
    # BaseStrategy.on_order_result() call once that entry's fate (filled,
    # or never filled by window end) is known -- a resting entry's result
    # isn't known at signal time the way a FOK fill/rejection is, so the
    # call has to happen later, exactly once, from wherever that fate is
    # actually discovered.
    awaiting_entry_result: bool = False

    # profile_ids whose entry above was already settled by bot/
    # settlement.py::settle_bracket_fill (a take-profit/stop-loss sell
    # closed it before the window ended) -- settle_session() must skip
    # these when the session finishes, or it would credit that wallet's
    # bank/ledger a second time for the same entry, once via the bracket
    # fill and again via market resolution.
    closed_early: set[str] = field(default_factory=set)

    # profile_id -> that wallet's currently-resting take-profit/stop-loss
    # pair, once its entry above filled and trading/orders/bracket.py::
    # BracketManager.open() placed both legs. Tracked separately from
    # pending_orders (entry-only -- at most one resting order per wallet
    # at a time there) since a wallet has *two* simultaneously-open
    # orders once a bracket is live; popped once either leg fills or the
    # window ends and both get cancelled.
    open_brackets: dict[str, BracketHandles] = field(default_factory=dict)

    def mark_closed_early(self, profile_id: str) -> None:
        self.closed_early.add(profile_id)

    def bracket_sibling(
        self, profile_id: str, filled: RestingOrderHandle
    ) -> RestingOrderHandle | None:
        """The other leg of profile_id's open bracket, given one leg that
        just filled -- None if this wallet has no open bracket (shouldn't
        happen for a TAKE_PROFIT/STOP_LOSS-purpose handle, but a
        defensive lookup beats a KeyError if state ever gets out of sync).
        """
        handles = self.open_brackets.get(profile_id)
        if handles is None:
            return None
        if filled.purpose == OrderPurpose.TAKE_PROFIT:
            return handles.stop_loss
        return handles.take_profit

    @property
    def any_entry(self) -> EntryContext | None:
        """Any one wallet's entry for this session, or None if nobody
        filled -- every entry shares the same outcome/price_difference/
        entered_at_ms (see EntryContext's own docstring), so this is
        exactly what callers that only care about "did this bot trade,
        and on what outcome" need (trading/risk_rules.py's consecutive-
        loss breaker, bot/diagnostics.py), without caring which/how many
        wallets actually filled.
        """
        return next(iter(self.entries.values()), None)

    def record_signal_attempt(self) -> None:
        """Call once per trade signal bot/session/execute_signal.py acts
        on, before fanning it out across wallets -- see trade_count's own
        docstring for why this must not be tied to per-wallet fills.
        """
        self.trade_count += 1

    def record_pending_order(
        self,
        profile_id: str,
        handle: RestingOrderHandle,
        *,
        bracket: BracketSpec | None = None,
    ) -> None:
        """Record one wallet's still-open resting order -- a no-op if that
        wallet already has one pending (shouldn't happen; each wallet
        only ever gets one resting-order attempt per signal, same as
        record_entry() below). The caller removes it from pending_orders
        once trading/orders/tracker.py reports it FILLED or CANCELLED.
        """
        if profile_id in self.pending_orders:
            return
        self.pending_orders[profile_id] = handle
        if bracket is not None:
            self.pending_brackets[profile_id] = bracket

    def record_entry(
        self,
        profile_id: str,
        *,
        outcome: Outcome,
        price_difference: Decimal | None,
        entered_at_ms: int,
        entry_price: Decimal,
        amount_usd: Decimal,
    ) -> None:
        """Record one wallet's fill for this session's signal -- a no-op
        if that wallet already has an entry (shouldn't happen; each
        wallet is only ever offered one fill attempt per signal).
        """
        if profile_id not in self.entries:
            self.entries[profile_id] = EntryContext(
                outcome=outcome,
                price_difference=price_difference,
                entered_at_ms=entered_at_ms,
                entry_price=entry_price,
                amount_usd=amount_usd,
            )
