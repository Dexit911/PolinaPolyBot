from abc import ABC, abstractmethod

from market.live_feeds import LiveFeed
from market.state import MarketSnapshot
from strategies.result import StrategyResult


class BaseStrategy(ABC):
    key: str
    display_name: str
    required_live_feeds: frozenset[LiveFeed]

    @abstractmethod
    def evaluate(self, market: MarketSnapshot) -> StrategyResult:
        ...
