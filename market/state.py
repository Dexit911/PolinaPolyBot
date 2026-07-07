from dataclasses import dataclass
from decimal import Decimal
from collections.abc import Iterable
from typing import Optional
import time

from market.live_feeds import DEFAULT_LIVE_FEEDS, LiveFeed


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

    def missing_live_feeds(self, required_feeds: Iterable[LiveFeed] = DEFAULT_LIVE_FEEDS) -> list[LiveFeed]:
        missing: list[LiveFeed] = []
        required = set(required_feeds)

        if LiveFeed.CURRENT_PRICE in required and (
            self.current_price is None or self.current_price_timestamp_ms is None
        ):
            missing.append(LiveFeed.CURRENT_PRICE)

        if LiveFeed.UP_BEST_ASK in required and (
            self.up_best_ask is None or self.up_price_timestamp_ms is None
        ):
            missing.append(LiveFeed.UP_BEST_ASK)

        if LiveFeed.DOWN_BEST_ASK in required and (
            self.down_best_ask is None or self.down_price_timestamp_ms is None
        ):
            missing.append(LiveFeed.DOWN_BEST_ASK)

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
        )

    def is_finished(self, current_unix: int) -> bool:
        return current_unix >= self.market_window_end
