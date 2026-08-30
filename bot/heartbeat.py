"""One heartbeat pulse for an active market session.

A heartbeat is deliberately small:
    - wait until required live data exists
    - freeze one market snapshot
    - ask the strategy what it wants
    - return a structured result

It does not sleep, start sessions, restart sessions, place orders, or enforce
future rule layers. Those belong around the heartbeat, not inside it.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from market.live_feeds import DEFAULT_LIVE_FEEDS, FEEDS_REQUIRING_BOUNDARY_PREP, LiveFeed
from market.state import LiveMarketState, MarketSnapshot
from strategies.base import BaseStrategy
from strategies.result import StrategyResult


class HeartbeatStatus(StrEnum):
    WAITING_FOR_DATA = "waiting_for_data"
    NO_TRADE = "no_trade"
    TRADE_SIGNAL = "trade_signal"


@dataclass(frozen=True, slots=True)
class HeartbeatResult:
    status: HeartbeatStatus
    reason: str
    snapshot: MarketSnapshot | None = None
    strategy_result: StrategyResult | None = None

    @property
    def has_trade_signal(self) -> bool:
        return self.status == HeartbeatStatus.TRADE_SIGNAL


def strategy_live_feeds(strategy: object) -> frozenset[LiveFeed]:
    """Ask a strategy which live feeds it needs before each heartbeat."""
    feeds: Iterable[LiveFeed] = getattr(
        strategy,
        "required_live_feeds",
        DEFAULT_LIVE_FEEDS,
    )
    return frozenset(feeds)


def strategy_peer_market_keys(strategy: object) -> frozenset[str]:
    """Ask a strategy which other markets' live prices it needs, alongside
    its own -- see BaseStrategy.peer_market_keys / LiveFeed.PEER_MARKET_BOOK.
    """
    return frozenset(getattr(strategy, "peer_market_keys", frozenset()))


def strategy_requires_boundary_prep(strategy: object) -> bool:
    """Whether any tool this strategy declared (see strategy_live_feeds())
    needs a real anchor price at a window's own exact start -- see
    market/live_feeds.py::FEEDS_REQUIRING_BOUNDARY_PREP. Decides, in bot/
    runner.py, whether a session must wait for the next clean boundary
    (bot/session/prepare.py::initialize_market_state()'s
    require_boundary_prep) instead of dropping into whatever's currently
    active, independent of
    TimeframeConfig.allow_join_active_session's own separate constraint.
    """
    return bool(strategy_live_feeds(strategy) & FEEDS_REQUIRING_BOUNDARY_PREP)


async def run_heartbeat_once(*, live_state: LiveMarketState, strategy: BaseStrategy) -> HeartbeatResult:
    """Run one strategy evaluation pulse using the latest live state."""
    required_feeds = strategy_live_feeds(strategy)
    peer_market_keys = strategy_peer_market_keys(strategy)
    missing = live_state.missing_live_feeds(required_feeds, peer_market_keys)

    if missing:
        labels = ", ".join(feed.value for feed in missing)
        return HeartbeatResult(
            status=HeartbeatStatus.WAITING_FOR_DATA,
            reason=f"Waiting for live data: {labels}",
        )

    # Snapshot is frozen on purpose: the strategy sees one consistent market
    # view, even while listeners keep updating live_state in the background.
    snapshot = live_state.create_snapshot(required_feeds, peer_market_keys)
    strategy_result = strategy.evaluate(snapshot)

    if not strategy_result.should_trade:
        return HeartbeatResult(
            status=HeartbeatStatus.NO_TRADE,
            reason=strategy_result.reason,
            snapshot=snapshot,
            strategy_result=strategy_result,
        )

    return HeartbeatResult(
        status=HeartbeatStatus.TRADE_SIGNAL,
        reason=strategy_result.reason,
        snapshot=snapshot,
        strategy_result=strategy_result,
    )
