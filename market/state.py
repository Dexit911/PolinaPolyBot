from dataclasses import dataclass, field
from decimal import Decimal
from collections.abc import Iterable
from typing import Optional
import time

from market.live_feeds import DEFAULT_LIVE_FEEDS, LiveFeed
from strategies.types import Outcome


@dataclass(frozen=True)
class MarketSnapshot:
    """Frozen market data used for one strategy evaluation."""

    market_slug: str

    market_window_start: int
    market_window_end: int

    price_to_beat: Decimal
    current_price: Optional[Decimal]

    up_best_ask: Optional[Decimal]
    down_best_ask: Optional[Decimal]

    up_token_id: str
    down_token_id: str

    current_price_timestamp_ms: Optional[int]
    up_price_timestamp_ms: Optional[int]
    down_price_timestamp_ms: Optional[int]

    captured_at_ms: int

    # Resolved outcomes of recent past sessions, oldest first, e.g.
    # (Outcome.DOWN, Outcome.DOWN, Outcome.UP) -- sourced once per window
    # from trading/outcome_catalog/catalog.py's in-memory OutcomeCatalog (see bot/
    # session.py::run_market_session), not continuously updated like the
    # live feeds above -- it's set once at window start and doesn't change
    # intra-window. Only present for strategies that declare LiveFeed.
    # MARKET_HISTORY in required_live_feeds; everyone else just never reads
    # this field. Empty if there's no history yet.
    market_history: tuple[Outcome, ...] = ()

    # The *next* window's own token IDs and best-bid prices, polled by
    # market/listeners.py::run_next_market_book_listener while this
    # session is still running -- see LiveFeed.NEXT_MARKET_BOOK. None
    # until that listener resolves the next window's tokens via Gamma;
    # only present for strategies that declare that feed (e.g.
    # strategies/nastradamus.py).
    next_market_slug: Optional[str] = None
    next_up_token_id: Optional[str] = None
    next_down_token_id: Optional[str] = None
    next_up_best_bid: Optional[Decimal] = None
    next_down_best_bid: Optional[Decimal] = None

    @property
    def has_price_difference(self) -> bool:
        """Whether price_difference below is safe to read.

        Only true for strategies that requested LiveFeed.CURRENT_PRICE.
        Generic orchestration code that runs for *any* strategy (bot/
        session.py's heartbeat logging, bot/diagnostics.py) checks this
        before ever touching price_difference, instead of each re-deriving
        the same "is current_price there" check inline.
        """
        return self.current_price is not None

    @property
    def price_difference(self) -> Decimal:
        if self.current_price is None:
            raise RuntimeError("Current price is not available")
        return self.current_price - self.price_to_beat


@dataclass
class LiveMarketState:
    """Latest known market data, continuously updated."""
    # Fixed values for this market
    market_slug: str
    price_to_beat: Decimal
    market_window_start: int
    market_window_end: int
    up_token_id: str
    down_token_id: str

    # Live values
    current_price: Optional[Decimal] = None
    up_best_ask: Optional[Decimal] = None
    down_best_ask: Optional[Decimal] = None

    # Source timestamps
    current_price_timestamp_ms: Optional[int] = None
    up_price_timestamp_ms: Optional[int] = None
    down_price_timestamp_ms: Optional[int] = None

    # See MarketSnapshot.market_history above -- set once when this state
    # is built (bot/session/run.py::run_market_session), not updated by any
    # listener.
    market_history: tuple[Outcome, ...] = field(default_factory=tuple)

    # See MarketSnapshot's own next_market_* fields above -- updated by
    # market/listeners.py::run_next_market_book_listener.
    next_market_slug: Optional[str] = None
    next_up_token_id: Optional[str] = None
    next_down_token_id: Optional[str] = None
    next_up_best_bid: Optional[Decimal] = None
    next_down_best_bid: Optional[Decimal] = None
    next_book_timestamp_ms: Optional[int] = None

    def __str__(self) -> str:
        return (
            "LiveMarketState(\n"
            f"  market_slug={self.market_slug!r},\n"
            f"  price_to_beat={self.price_to_beat},\n"
            f"  market_window_start={self.market_window_start},\n"
            f"  market_window_end={self.market_window_end},\n"
            f"  up_token_id={self.up_token_id!r},\n"
            f"  down_token_id={self.down_token_id!r},\n"
            f"  current_price={self.current_price},\n"
            f"  up_best_ask={self.up_best_ask},\n"
            f"  down_best_ask={self.down_best_ask},\n"
            f"  current_price_timestamp_ms="
            f"{self.current_price_timestamp_ms},\n"
            f"  up_price_timestamp_ms={self.up_price_timestamp_ms},\n"
            f"  down_price_timestamp_ms="
            f"{self.down_price_timestamp_ms}\n"
            ")"
        )

    def update_current_price(self, price: Decimal, timestamp_ms: int) -> None:
        self.current_price = price
        self.current_price_timestamp_ms = timestamp_ms

    def update_up_best_ask(self, price: Optional[Decimal], timestamp_ms: int) -> None:
        self.up_best_ask = price
        self.up_price_timestamp_ms = timestamp_ms

    def update_down_best_ask(self, price: Optional[Decimal], timestamp_ms: int) -> None:
        self.down_best_ask = price
        self.down_price_timestamp_ms = timestamp_ms

    def update_market_history(self, history: tuple[Outcome, ...]) -> None:
        self.market_history = history

    def update_next_market(self, slug: str, up_token_id: str, down_token_id: str) -> None:
        """Called once, as soon as market/listeners.py::run_next_market_
        book_listener resolves the next window's tokens via Gamma -- the
        book prices themselves arrive separately via update_next_market_
        book() on the listener's own poll cadence.
        """
        self.next_market_slug = slug
        self.next_up_token_id = up_token_id
        self.next_down_token_id = down_token_id

    def update_next_market_book(
        self,
        up_best_bid: Optional[Decimal],
        down_best_bid: Optional[Decimal],
        timestamp_ms: int,
    ) -> None:
        self.next_up_best_bid = up_best_bid
        self.next_down_best_bid = down_best_bid
        self.next_book_timestamp_ms = timestamp_ms

    def missing_live_feeds(self, required_feeds: Iterable[LiveFeed] = DEFAULT_LIVE_FEEDS) -> list[LiveFeed]:
        """Return feeds that have never been reported by a listener yet.

        Note up_best_ask/down_best_ask are allowed to be None even once a
        feed is no longer "missing": an order book can legitimately have no
        asks (e.g. a side trading near 100%), which is real data, not an
        absence of data. Only the timestamp (has a poll ever come back at
        all) determines whether that feed is still missing.
        """
        missing: list[LiveFeed] = []
        required = set(required_feeds)

        if LiveFeed.CURRENT_PRICE in required and (
            self.current_price is None or self.current_price_timestamp_ms is None
        ):
            missing.append(LiveFeed.CURRENT_PRICE)

        if LiveFeed.UP_BEST_ASK in required and self.up_price_timestamp_ms is None:
            missing.append(LiveFeed.UP_BEST_ASK)

        if LiveFeed.DOWN_BEST_ASK in required and self.down_price_timestamp_ms is None:
            missing.append(LiveFeed.DOWN_BEST_ASK)

        # Waiting on either the token-id resolution or the first book poll
        # both look the same here -- next_book_timestamp_ms is None until
        # the listener has done both (see update_next_market_book()).
        if LiveFeed.NEXT_MARKET_BOOK in required and self.next_book_timestamp_ms is None:
            missing.append(LiveFeed.NEXT_MARKET_BOOK)

        return missing

    def create_snapshot(
        self,
        required_feeds: Iterable[LiveFeed] = DEFAULT_LIVE_FEEDS,
    ) -> MarketSnapshot:
        """
        Create one frozen copy for strategy evaluation.

        Raises RuntimeError when required live data is missing.
        """
        missing = self.missing_live_feeds(required_feeds)
        if missing:
            labels = ", ".join(feed.value for feed in missing)
            raise RuntimeError(f"Live market data is not ready: {labels}")

        return MarketSnapshot(
            market_slug=self.market_slug,
            market_window_start=self.market_window_start,
            market_window_end=self.market_window_end,
            price_to_beat=self.price_to_beat,
            current_price=self.current_price,
            up_best_ask=self.up_best_ask,
            down_best_ask=self.down_best_ask,
            up_token_id=self.up_token_id,
            down_token_id=self.down_token_id,
            current_price_timestamp_ms=self.current_price_timestamp_ms,
            up_price_timestamp_ms=self.up_price_timestamp_ms,
            down_price_timestamp_ms=self.down_price_timestamp_ms,
            captured_at_ms=time.time_ns() // 1_000_000,
            market_history=self.market_history,
            next_market_slug=self.next_market_slug,
            next_up_token_id=self.next_up_token_id,
            next_down_token_id=self.next_down_token_id,
            next_up_best_bid=self.next_up_best_bid,
            next_down_best_bid=self.next_down_best_bid,
        )

    def is_finished(self, current_unix: int) -> bool:
        return current_unix >= self.market_window_end
