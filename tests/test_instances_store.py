"""Tests for ui/instances_store.py: manifest CRUD, redirected to a tmp_path
file instead of the real configs/instances.py.

INSTANCES_CONFIG_PATH is the only thing monkeypatched -- load_instances()
reads and exec()s the file's text directly (see its docstring for why),
so no sys.path/sys.modules juggling is needed to isolate it.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

import ui.instances_store as instances_store
from configs.polina_config import DEFAULT_POLINA_SETTINGS
from configs.schedule_config import DEFAULT_SCHEDULE_CONFIG
from trading.instances import BotInstance


@pytest.fixture(autouse=True)
def _isolated_manifest(tmp_path, monkeypatch):
    manifest_path = tmp_path / "instances.py"
    monkeypatch.setattr(instances_store, "INSTANCES_CONFIG_PATH", manifest_path)
    return manifest_path


def _instance(bot_id: str, market_key: str = "btc-5m") -> BotInstance:
    return BotInstance(
        bot_id=bot_id,
        enabled=True,
        market_key=market_key,
        strategy_key="polina",
        max_consecutive_losses=None,
        strategy_settings=DEFAULT_POLINA_SETTINGS,
        schedule=DEFAULT_SCHEDULE_CONFIG,
    )


def test_load_instances_returns_empty_when_no_manifest_exists():
    assert instances_store.load_instances() == []


def test_save_then_load_round_trips():
    instances_store.save_instances([_instance("a"), _instance("b", "eth-5m")])
    loaded = instances_store.load_instances()
    assert [i.bot_id for i in loaded] == ["a", "b"]


def test_upsert_appends_new_bot():
    instances_store.save_instances([_instance("a")])
    instances_store.upsert_instance(_instance("b", "eth-5m"))
    loaded = instances_store.load_instances()
    assert [i.bot_id for i in loaded] == ["a", "b"]


def test_upsert_replaces_existing_bot_in_place():
    instances_store.save_instances([_instance("a"), _instance("b", "eth-5m")])
    updated = replace(_instance("a"), enabled=False)
    instances_store.upsert_instance(updated)

    loaded = instances_store.load_instances()
    assert [i.bot_id for i in loaded] == ["a", "b"]
    assert loaded[0].enabled is False


def test_remove_instance_drops_it():
    instances_store.save_instances([_instance("a"), _instance("b", "eth-5m")])
    instances_store.remove_instance("a")
    loaded = instances_store.load_instances()
    assert [i.bot_id for i in loaded] == ["b"]


def test_set_enabled_toggles_only_that_bot():
    instances_store.save_instances([_instance("a"), _instance("b", "eth-5m")])
    instances_store.set_enabled("a", False)
    loaded = instances_store.load_instances()
    assert loaded[0].enabled is False
    assert loaded[1].enabled is True


def test_move_instance_swaps_priority_order():
    instances_store.save_instances(
        [_instance("a"), _instance("b", "eth-5m"), _instance("c", "sol-5m")]
    )
    instances_store.move_instance("c", delta=-1)
    loaded = instances_store.load_instances()
    assert [i.bot_id for i in loaded] == ["a", "c", "b"]


def test_move_instance_past_either_end_is_a_no_op():
    instances_store.save_instances([_instance("a"), _instance("b", "eth-5m")])
    instances_store.move_instance("a", delta=-1)
    instances_store.move_instance("b", delta=1)
    loaded = instances_store.load_instances()
    assert [i.bot_id for i in loaded] == ["a", "b"]


def test_rapid_back_to_back_writes_are_not_served_stale():
    """Regression test: load_instances() must never serve a previous
    write's cached content when called immediately after a new write --
    see the module docstring for the importlib.reload() bytecode-cache
    staleness bug this replaced.
    """
    instances_store.save_instances([_instance("a"), _instance("b", "eth-5m")])
    instances_store.save_instances([_instance("a"), _instance("c", "eth-5m")])
    loaded = instances_store.load_instances()
    assert [i.bot_id for i in loaded] == ["a", "c"]


def test_migrate_if_needed_creates_manifest_when_missing(_isolated_manifest):
    assert not _isolated_manifest.exists()
    instances_store.migrate_if_needed()
    assert _isolated_manifest.exists()
    loaded = instances_store.load_instances()
    assert len(loaded) == 1
    assert loaded[0].bot_id == "main"


def test_migrate_if_needed_is_a_no_op_when_manifest_exists(_isolated_manifest):
    instances_store.save_instances([_instance("a")])
    instances_store.migrate_if_needed()
    loaded = instances_store.load_instances()
    assert [i.bot_id for i in loaded] == ["a"]
