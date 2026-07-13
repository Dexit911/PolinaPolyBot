"""Tests for ui/config_writer.py::render_instances_config.

Only the multi-bot manifest renderer is covered here -- the other
render_*_config functions have no existing test coverage and are out of
scope for this change.
"""

from __future__ import annotations

import ast

from configs.candle_streak_config import DEFAULT_CANDLE_STREAK_SETTINGS
from configs.schedule_config import DEFAULT_SCHEDULE_CONFIG
from trading.instances import BotInstance, default_instance_from_legacy_configs
from ui.config_writer import render_instances_config


def test_render_instances_config_produces_valid_python():
    instance = default_instance_from_legacy_configs(bot_id="main")
    content = render_instances_config([instance])
    ast.parse(content)


def test_render_instances_config_round_trips_polina_and_candle_streak():
    polina_instance = default_instance_from_legacy_configs(
        bot_id="btc-5m-polina", market_key="btc-5m", strategy_key="polina"
    )
    candle_streak_instance = BotInstance(
        bot_id="eth-15m-streak",
        enabled=False,
        market_key="eth-15m",
        strategy_key="candle_streak",
        max_consecutive_losses=5,
        strategy_settings=DEFAULT_CANDLE_STREAK_SETTINGS,
        schedule=DEFAULT_SCHEDULE_CONFIG,
    )

    content = render_instances_config([polina_instance, candle_streak_instance])
    ast.parse(content)

    namespace: dict[str, object] = {}
    exec(content, namespace)

    assert namespace["BOT_INSTANCES"] == (polina_instance, candle_streak_instance)


def test_render_instances_config_preserves_priority_order():
    """BOT_INSTANCES order encodes priority (index 0 highest) -- the
    renderer must never reorder entries (e.g. by sorting bot_id).
    """
    first = default_instance_from_legacy_configs(bot_id="zzz-last-alphabetically")
    second = default_instance_from_legacy_configs(bot_id="aaa-first-alphabetically", market_key="eth-5m")

    content = render_instances_config([first, second])
    namespace: dict[str, object] = {}
    exec(content, namespace)

    assert [instance.bot_id for instance in namespace["BOT_INSTANCES"]] == [
        "zzz-last-alphabetically",
        "aaa-first-alphabetically",
    ]


def test_render_instances_config_empty_blackout_windows(tmp_path):
    from dataclasses import replace

    instance = default_instance_from_legacy_configs(bot_id="main")
    instance = replace(instance, schedule=replace(instance.schedule, blackout_windows=()))

    content = render_instances_config([instance])
    ast.parse(content)

    namespace: dict[str, object] = {}
    exec(content, namespace)
    assert namespace["BOT_INSTANCES"][0].schedule.blackout_windows == ()
