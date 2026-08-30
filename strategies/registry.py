"""Which strategy classes exist and how to build one from its own
configured settings.

Easy idea:
    configs/strategy_config.py holds only a plain string (which key is
    active) -- this file is where that key actually turns into a real
    BaseStrategy instance, since building one means importing both a
    strategy class and its settings module, which configs/ files don't
    otherwise do.

Same error-message convention as configs/market_config.py::get_market_config.

Multi-bot settings/state_path:
    A single process can now run several bot instances on the same
    strategy_key with different settings (see trading/instances.py) --
    build_strategy() accepts settings/state_path overrides for that.
    Passing neither reproduces exactly today's single-bot behavior (the
    DEFAULT_* singleton, and CandleStreakStrategy's own default state
    file path), which is what main.py's CLI-override / legacy-manifest
    path still relies on.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from configs.candle_streak_config import DEFAULT_CANDLE_STREAK_SETTINGS
from configs.chess_config import DEFAULT_CHESS_SETTINGS
from configs.nastradamus_config import DEFAULT_NASTRADAMUS_SETTINGS
from configs.polina_config import DEFAULT_POLINA_SETTINGS
from configs.portfolio_bank_config import DEFAULT_PORTFOLIO_BANK_SETTINGS
from strategies.base import BaseStrategy
from strategies.candle_streak import CandleStreakSettings, CandleStreakStrategy
from strategies.chess import ChessSettings, ChessStrategy
from strategies.nastradamus import NastradamusSettings, NastradamusStrategy
from strategies.polina import PolinaSettings, PolinaStrategy
from trading.funds import PortfolioBank

# Only ever used for their *keys* (UI dropdown choices, membership checks
# -- see trading/instances.py::validate_instances, ui/tabs/roster.py) --
# build_strategy() below is the real, bank-aware construction path every
# actual run uses. candle_streak's factory still needs a bank to satisfy
# CandleStreakStrategy's constructor if ever called directly; it gets its
# own throwaway one rather than sharing the real multi-bot roster's,
# since a caller reaching for this dict-of-factories has no roster
# context to share anyway.
STRATEGY_FACTORIES: dict[str, Callable[[], BaseStrategy]] = {
    "polina": lambda: PolinaStrategy(settings=DEFAULT_POLINA_SETTINGS),
    "candle_streak": lambda: CandleStreakStrategy(
        settings=DEFAULT_CANDLE_STREAK_SETTINGS,
        bank=PortfolioBank(DEFAULT_PORTFOLIO_BANK_SETTINGS.starting_balance_usd),
    ),
    "nastradamus": lambda: NastradamusStrategy(settings=DEFAULT_NASTRADAMUS_SETTINGS),
    "chess": lambda: ChessStrategy(settings=DEFAULT_CHESS_SETTINGS),
}

# Same keys as STRATEGY_FACTORIES, but the class itself rather than an
# instance-building factory -- e.g. ui/tabs/run_tab.py's read-only info
# line only needs to check required_live_feeds (a class attribute), and
# building a real instance just for that would mean needlessly loading
# CandleStreakStrategy's persisted state file.
STRATEGY_CLASSES: dict[str, type[BaseStrategy]] = {
    "polina": PolinaStrategy,
    "candle_streak": CandleStreakStrategy,
    "nastradamus": NastradamusStrategy,
    "chess": ChessStrategy,
}

# The settings type each strategy_key expects -- trading/instances.py
# validates a manifest's BotInstance.strategy_settings against this before
# a mismatched settings object (e.g. PolinaSettings handed to a
# candle_streak bot) can ever reach build_strategy() below.
SETTINGS_TYPES: dict[str, type] = {
    "polina": PolinaSettings,
    "candle_streak": CandleStreakSettings,
    "nastradamus": NastradamusSettings,
    "chess": ChessSettings,
}

_DEFAULT_SETTINGS: dict[str, Any] = {
    "polina": DEFAULT_POLINA_SETTINGS,
    "candle_streak": DEFAULT_CANDLE_STREAK_SETTINGS,
    "nastradamus": DEFAULT_NASTRADAMUS_SETTINGS,
    "chess": DEFAULT_CHESS_SETTINGS,
}


def build_strategy(
    key: str,
    *,
    settings: Any | None = None,
    state_path: Path | None = None,
    bank: PortfolioBank | None = None,
) -> BaseStrategy:
    """Build one strategy instance.

    settings=None uses that strategy's DEFAULT_* singleton (today's
    single-bot behavior); state_path=None uses CandleStreakStrategy's own
    default file path and is ignored by strategies that don't persist
    state. Both are per-bot overrides for a multi-instance manifest.

    bank is the shared trading/funds::PortfolioBank every bot's task
    constructs once and passes through here -- required for
    "candle_streak" (its bet sizing reads it directly), ignored by
    strategies that don't use it (e.g. "polina").
    """
    if key not in STRATEGY_FACTORIES:
        available = ", ".join(sorted(STRATEGY_FACTORIES))
        raise ValueError(f"Unknown strategy {key!r}. Available strategies: {available}")

    resolved_settings = _DEFAULT_SETTINGS[key] if settings is None else settings

    if key == "candle_streak":
        if bank is None:
            raise ValueError("build_strategy(\"candle_streak\", ...) requires bank")
        kwargs: dict[str, Any] = {}
        if state_path is not None:
            kwargs["state_path"] = state_path
        return CandleStreakStrategy(settings=resolved_settings, bank=bank, **kwargs)

    return STRATEGY_CLASSES[key](settings=resolved_settings)
