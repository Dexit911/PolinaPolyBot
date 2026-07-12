"""Which strategy classes exist and how to build one from its own
configured settings.

Easy idea:
    configs/strategy_config.py holds only a plain string (which key is
    active) -- this file is where that key actually turns into a real
    BaseStrategy instance, since building one means importing both a
    strategy class and its settings module, which configs/ files don't
    otherwise do.

Same error-message convention as configs/market_config.py::get_market_config.
"""

from collections.abc import Callable

from configs.candle_streak_config import DEFAULT_CANDLE_STREAK_SETTINGS
from configs.polina_config import DEFAULT_POLINA_SETTINGS
from strategies.base import BaseStrategy
from strategies.candle_streak import CandleStreakStrategy
from strategies.polina import PolinaStrategy

STRATEGY_FACTORIES: dict[str, Callable[[], BaseStrategy]] = {
    "polina": lambda: PolinaStrategy(settings=DEFAULT_POLINA_SETTINGS),
    "candle_streak": lambda: CandleStreakStrategy(settings=DEFAULT_CANDLE_STREAK_SETTINGS),
}

# Same keys as STRATEGY_FACTORIES, but the class itself rather than an
# instance-building factory -- e.g. ui/tabs/run_tab.py's read-only info
# line only needs to check required_live_feeds (a class attribute), and
# building a real instance just for that would mean needlessly loading
# CandleStreakStrategy's persisted state file.
STRATEGY_CLASSES: dict[str, type[BaseStrategy]] = {
    "polina": PolinaStrategy,
    "candle_streak": CandleStreakStrategy,
}


def build_strategy(key: str) -> BaseStrategy:
    try:
        return STRATEGY_FACTORIES[key]()
    except KeyError as exc:
        available = ", ".join(sorted(STRATEGY_FACTORIES))
        raise ValueError(f"Unknown strategy {key!r}. Available strategies: {available}") from exc
