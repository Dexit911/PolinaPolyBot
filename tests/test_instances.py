"""Tests for trading/instances.py: the multi-bot manifest shape and its
validation rules.
"""

from __future__ import annotations

import pytest

from configs.candle_streak_config import DEFAULT_CANDLE_STREAK_SETTINGS
from configs.polina_config import DEFAULT_POLINA_SETTINGS
from configs.schedule_config import DEFAULT_SCHEDULE_CONFIG
from trading.instances import (
    BotInstance,
    default_instance_from_legacy_configs,
    enabled_instances,
    get_bot_instance,
    validate_instances,
)


def _instance(
    bot_id="a",
    *,
    enabled=True,
    market_key="btc-5m",
    strategy_key="polina",
    strategy_settings=None,
    max_consecutive_losses=None,
) -> BotInstance:
    if strategy_settings is None:
        strategy_settings = (
            DEFAULT_POLINA_SETTINGS if strategy_key == "polina" else DEFAULT_CANDLE_STREAK_SETTINGS
        )
    return BotInstance(
        bot_id=bot_id,
        enabled=enabled,
        market_key=market_key,
        strategy_key=strategy_key,
        max_consecutive_losses=max_consecutive_losses,
        strategy_settings=strategy_settings,
        schedule=DEFAULT_SCHEDULE_CONFIG,
    )


def test_valid_manifest_passes():
    validate_instances(
        [_instance("a", market_key="btc-5m"), _instance("b", market_key="eth-5m")]
    )


def test_duplicate_bot_id_rejected():
    with pytest.raises(ValueError, match="Duplicate bot_id"):
        validate_instances(
            [_instance("a", market_key="btc-5m"), _instance("a", market_key="eth-5m")]
        )


def test_duplicate_market_key_rejected():
    with pytest.raises(ValueError, match="Duplicate market_key"):
        validate_instances(
            [_instance("a", market_key="btc-5m"), _instance("b", market_key="btc-5m")]
        )


def test_unknown_market_key_rejected():
    with pytest.raises(ValueError, match="unknown market_key"):
        validate_instances([_instance("a", market_key="not-a-real-market")])


def test_unknown_strategy_key_rejected():
    instance = BotInstance(
        bot_id="a",
        enabled=True,
        market_key="btc-5m",
        strategy_key="not-a-real-strategy",
        max_consecutive_losses=None,
        strategy_settings=DEFAULT_POLINA_SETTINGS,
        schedule=DEFAULT_SCHEDULE_CONFIG,
    )
    with pytest.raises(ValueError, match="unknown strategy_key"):
        validate_instances([instance])


def test_settings_type_mismatch_rejected():
    with pytest.raises(TypeError):
        validate_instances(
            [_instance("a", strategy_key="candle_streak", strategy_settings=DEFAULT_POLINA_SETTINGS)]
        )


def test_invalid_bot_id_characters_rejected():
    with pytest.raises(ValueError, match="Invalid bot_id"):
        validate_instances([_instance("Has Spaces!")])


def test_empty_bot_id_rejected():
    with pytest.raises(ValueError, match="Invalid bot_id"):
        validate_instances([_instance("")])


def test_non_positive_max_consecutive_losses_rejected():
    with pytest.raises(ValueError, match="max_consecutive_losses"):
        validate_instances([_instance("a", max_consecutive_losses=0)])


def test_enabled_instances_filters_and_preserves_order():
    instances = [
        _instance("a", enabled=True, market_key="btc-5m"),
        _instance("b", enabled=False, market_key="eth-5m"),
        _instance("c", enabled=True, market_key="sol-5m"),
    ]
    result = enabled_instances(instances)
    assert [i.bot_id for i in result] == ["a", "c"]


def test_get_bot_instance_found_and_missing():
    instances = [_instance("a", market_key="btc-5m"), _instance("b", market_key="eth-5m")]
    assert get_bot_instance(instances, "b").market_key == "eth-5m"
    with pytest.raises(ValueError, match="Unknown bot_id"):
        get_bot_instance(instances, "missing")


def test_default_instance_from_legacy_configs_uses_singletons():
    instance = default_instance_from_legacy_configs(bot_id="main")
    assert instance.bot_id == "main"
    assert instance.enabled is True
    validate_instances([instance])


def test_default_instance_from_legacy_configs_overrides():
    instance = default_instance_from_legacy_configs(
        bot_id="main", market_key="eth-15m", strategy_key="candle_streak"
    )
    assert instance.market_key == "eth-15m"
    assert instance.strategy_key == "candle_streak"
    assert isinstance(instance.strategy_settings, type(DEFAULT_CANDLE_STREAK_SETTINGS))
    validate_instances([instance])
