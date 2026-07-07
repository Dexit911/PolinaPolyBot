from enum import StrEnum


class LiveFeed(StrEnum):
    CURRENT_PRICE = "current_price"
    UP_BEST_ASK = "up_best_ask"
    DOWN_BEST_ASK = "down_best_ask"


DEFAULT_LIVE_FEEDS = frozenset(
    {
        LiveFeed.CURRENT_PRICE,
        LiveFeed.UP_BEST_ASK,
        LiveFeed.DOWN_BEST_ASK,
    }
)
