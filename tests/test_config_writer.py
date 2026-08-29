"""Tests for ui/config_writer.py::render_instances_config,
render_schedule_config, and render_telegram_config.

The remaining render_*_config functions have no existing test coverage
and are out of scope for this change.
"""

from __future__ import annotations

import ast
from datetime import time as dt_time

from configs.candle_streak_config import DEFAULT_CANDLE_STREAK_SETTINGS
from configs.nastradamus_config import DEFAULT_NASTRADAMUS_SETTINGS
from configs.schedule_config import DEFAULT_SCHEDULE_CONFIG
from notifications.config import TelegramSettings
from trading.instances import BotInstance, default_instance_from_legacy_configs
from trading.schedule import ScheduleConfig, ScheduleMode, TimeWindow
from ui.config_writer import (
    render_instances_config,
    render_schedule_config,
    render_telegram_config,
)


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
    )

    content = render_instances_config([polina_instance, candle_streak_instance])
    ast.parse(content)

    namespace: dict[str, object] = {}
    exec(content, namespace)

    assert namespace["BOT_INSTANCES"] == (polina_instance, candle_streak_instance)


def test_render_instances_config_round_trips_nastradamus():
    nastradamus_instance = BotInstance(
        bot_id="btc-5m-nastradamus",
        enabled=True,
        market_key="btc-5m",
        strategy_key="nastradamus",
        max_consecutive_losses=None,
        strategy_settings=DEFAULT_NASTRADAMUS_SETTINGS,
    )

    content = render_instances_config([nastradamus_instance])
    ast.parse(content)

    namespace: dict[str, object] = {}
    exec(content, namespace)

    assert namespace["BOT_INSTANCES"] == (nastradamus_instance,)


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


def test_render_schedule_config_round_trips():
    content = render_schedule_config(DEFAULT_SCHEDULE_CONFIG)
    ast.parse(content)

    namespace: dict[str, object] = {}
    exec(content, namespace)
    assert namespace["DEFAULT_SCHEDULE_CONFIG"] == DEFAULT_SCHEDULE_CONFIG


def test_render_schedule_config_empty_windows():
    config = ScheduleConfig(enabled=True, windows=())

    content = render_schedule_config(config)
    ast.parse(content)

    namespace: dict[str, object] = {}
    exec(content, namespace)
    assert namespace["DEFAULT_SCHEDULE_CONFIG"].windows == ()


def test_render_schedule_config_whitelist_mode_round_trips():
    config = ScheduleConfig(
        enabled=True,
        mode=ScheduleMode.WHITELIST,
        windows=(TimeWindow(label="trading-hours", start_time=dt_time(9, 0), end_time=dt_time(17, 0)),),
    )

    content = render_schedule_config(config)
    ast.parse(content)

    namespace: dict[str, object] = {}
    exec(content, namespace)
    assert namespace["DEFAULT_SCHEDULE_CONFIG"] == config


def test_render_telegram_config_round_trips():
    settings = TelegramSettings(enabled=False, bot_token="123:abc", chat_id="-5434621699")

    content = render_telegram_config(settings)
    ast.parse(content)

    namespace: dict[str, object] = {}
    exec(content, namespace)
    assert namespace["DEFAULT_TELEGRAM_SETTINGS"] == settings
