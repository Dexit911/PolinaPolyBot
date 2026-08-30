"""The multi-bot manifest: which bot instances exist.

Easy idea:
    One process now runs N bot instances (see bot/supervisor.py), each
    trading its own market on its own strategy/settings, fanning its
    trades out across every enabled wallet (see trading/profiles.py).
    This module defines the shape of one entry (BotInstance) and the
    rules a manifest of them must satisfy. A BotInstance never
    references a wallet -- every enabled wallet independently applies to
    every bot's trades (see bot/session/execute_signal.py's fan-out).

Round-1 restriction, deliberately: validate_instances() rejects two bots
on the same market_key. Two strategies sharing one market would need a
shared per-market OutcomeCatalog/boundary-prep registry that doesn't
exist yet (see CLAUDE.md's LiveFeed section) -- lifting this is future
work, not a limitation baked into BotInstance itself.

Manifest order is cosmetic only (it just staggers each bot's startup,
see bot/supervisor.py::_STARTUP_STAGGER_SECONDS) -- there is no shared
trading slot to prioritize for anymore.

This module never imports configs/instances.py (the generated manifest
file) -- that would invert the dependency direction every other configs/*
module already follows (configs/ imports trading/, never the reverse).
Callers (main.py) import the manifest themselves and pass it in.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

from configs.market_config import MARKET_CONFIGS
from strategies.candle_streak import CandleStreakSettings
from strategies.chess import ChessSettings
from strategies.nastradamus import NastradamusSettings
from strategies.polina import PolinaSettings
from strategies.registry import SETTINGS_TYPES, STRATEGY_FACTORIES

_BOT_ID_PATTERN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")


@dataclass(frozen=True, slots=True)
class BotInstance:
    """One configured, individually runnable bot.

    bot_id identifies this instance everywhere a multi-bot process needs
    to tell bots apart: log lines ([bot_id] tag), the shared trade_
    history.jsonl ledger (SessionRecord.bot_id), and per-bot file paths
    (outcome snapshot, CandleStreak state). Must be filesystem- and
    logger-name-safe -- see validate_instances().

    max_consecutive_losses is this bot's own circuit breaker (trading/
    risk_rules.py::check_loss_limit) -- the wallet floor/ceiling that
    used to sit alongside it now belongs to each wallet instead (see
    trading/profiles.py::Profile.risk_settings), checked independently
    per wallet at trade time, not per bot. The no-trade schedule
    (trading/schedule.py::ScheduleConfig) is global (configs/
    schedule_config.py, edited from the GLOBAL tab) rather than a field
    here -- every bot in the manifest observes the same blackout windows.
    """

    bot_id: str
    enabled: bool
    market_key: str
    strategy_key: str
    max_consecutive_losses: int | None
    strategy_settings: PolinaSettings | CandleStreakSettings | NastradamusSettings | ChessSettings


def validate_instances(instances: Sequence[BotInstance]) -> None:
    """Raise ValueError/TypeError on any manifest that isn't safe to run.

    Called both by configs/instances.py at import time (so a hand-edited
    manifest fails loudly, in whichever process imports it) and by tests
    exercising this directly.
    """
    bot_ids = [instance.bot_id for instance in instances]
    _reject_duplicates(bot_ids, what="bot_id")

    market_keys = [instance.market_key for instance in instances]
    _reject_duplicates(
        market_keys,
        what="market_key (round-1 restriction: one bot per market)",
    )

    for instance in instances:
        if not instance.bot_id or any(
            ch not in _BOT_ID_PATTERN_CHARS for ch in instance.bot_id
        ):
            raise ValueError(
                f"Invalid bot_id {instance.bot_id!r} -- must be non-empty and contain only "
                "lowercase letters, digits, '_' or '-' (it's used in log tags and file names)"
            )

        if instance.market_key not in MARKET_CONFIGS:
            available = ", ".join(sorted(MARKET_CONFIGS))
            raise ValueError(
                f"Bot {instance.bot_id!r} references unknown market_key "
                f"{instance.market_key!r}. Available markets: {available}"
            )

        if instance.strategy_key not in STRATEGY_FACTORIES:
            available = ", ".join(sorted(STRATEGY_FACTORIES))
            raise ValueError(
                f"Bot {instance.bot_id!r} references unknown strategy_key "
                f"{instance.strategy_key!r}. Available strategies: {available}"
            )

        expected_type = SETTINGS_TYPES[instance.strategy_key]
        if not isinstance(instance.strategy_settings, expected_type):
            raise TypeError(
                f"Bot {instance.bot_id!r} (strategy_key={instance.strategy_key!r}) needs "
                f"{expected_type.__name__} settings, got "
                f"{type(instance.strategy_settings).__name__}"
            )

        if (
            instance.max_consecutive_losses is not None
            and instance.max_consecutive_losses <= 0
        ):
            raise ValueError(
                f"Bot {instance.bot_id!r}: max_consecutive_losses must be greater than 0"
            )


def _reject_duplicates(values: Sequence[str], *, what: str) -> None:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    if duplicates:
        raise ValueError(f"Duplicate {what}: {', '.join(sorted(duplicates))}")


def enabled_instances(instances: Sequence[BotInstance]) -> list[BotInstance]:
    """Just the bots the manifest currently has switched on, in the same
    (priority) order -- disabling a bot removes it from the roster
    bot/supervisor.py actually runs without touching its saved settings.
    """
    return [instance for instance in instances if instance.enabled]


def get_bot_instance(instances: Sequence[BotInstance], bot_id: str) -> BotInstance:
    for instance in instances:
        if instance.bot_id == bot_id:
            return instance
    raise ValueError(f"Unknown bot_id {bot_id!r}")


def default_instance_from_legacy_configs(
    *,
    bot_id: str = "main",
    market_key: str | None = None,
    strategy_key: str | None = None,
) -> BotInstance:
    """Synthesize a single BotInstance from today's single-bot DEFAULT_*
    config singletons -- what main.py falls back to when configs/
    instances.py hasn't been created yet (a pre-migration install) or the
    user passed --market/--strategy on the CLI, so both paths run through
    the same bot/supervisor.py code instead of two different ones.

    market_key/strategy_key override the DEFAULT_MARKET_KEY/DEFAULT_
    STRATEGY_KEY singletons (main.py's --market/--strategy flags) --
    strategy_settings always follows whichever strategy_key is actually
    used, never a mismatched leftover default.
    """
    from configs.candle_streak_config import DEFAULT_CANDLE_STREAK_SETTINGS
    from configs.chess_config import DEFAULT_CHESS_SETTINGS
    from configs.market_config import DEFAULT_MARKET_KEY
    from configs.nastradamus_config import DEFAULT_NASTRADAMUS_SETTINGS
    from configs.polina_config import DEFAULT_POLINA_SETTINGS
    from configs.risk_config import DEFAULT_RISK_SETTINGS
    from configs.strategy_config import DEFAULT_STRATEGY_KEY

    settings_by_strategy_key = {
        "polina": DEFAULT_POLINA_SETTINGS,
        "candle_streak": DEFAULT_CANDLE_STREAK_SETTINGS,
        "nastradamus": DEFAULT_NASTRADAMUS_SETTINGS,
        "chess": DEFAULT_CHESS_SETTINGS,
    }
    resolved_strategy_key = strategy_key or DEFAULT_STRATEGY_KEY

    return BotInstance(
        bot_id=bot_id,
        enabled=True,
        market_key=market_key or DEFAULT_MARKET_KEY,
        strategy_key=resolved_strategy_key,
        max_consecutive_losses=DEFAULT_RISK_SETTINGS.max_consecutive_losses,
        strategy_settings=settings_by_strategy_key[resolved_strategy_key],
    )


def chess_instances(
    *,
    king_market_key: str,
    pawns: Sequence[str],
    settings: ChessSettings,
    bot_id_prefix: str = "chess",
    max_consecutive_losses: int | None = None,
) -> tuple[BotInstance, ...]:
    """Config-authoring convenience: expand one king + a list of pawns into
    one ordinary BotInstance per pawn, all sharing the same king_market_key
    and the rest of `settings` -- see strategies/chess.py's module
    docstring for why runtime stays N independent bots (each pawn keeps its
    own session/window/settlement, exactly like any other strategy) rather
    than one bot trading several markets. This is purely a way to configure
    it once per king instead of hand-duplicating settings per pawn; a
    future GUI form would present the same shape (pick king, check off
    pawns) over this same helper.

    `settings.king_market_key` is overridden to match `king_market_key`
    for every pawn, so a caller can't accidentally pass a `settings` object
    already pointing at a different king.
    """
    resolved_settings = replace(settings, king_market_key=king_market_key)
    return tuple(
        BotInstance(
            bot_id=f"{bot_id_prefix}-{pawn}",
            enabled=True,
            market_key=pawn,
            strategy_key="chess",
            max_consecutive_losses=max_consecutive_losses,
            strategy_settings=resolved_settings,
        )
        for pawn in pawns
    )
