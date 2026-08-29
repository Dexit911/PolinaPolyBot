"""Tests for ui/profiles_store.py: wallet manifest CRUD, redirected to a
tmp_path file instead of the real configs/profiles.py.

PROFILES_CONFIG_PATH is the only thing monkeypatched -- load_profiles()
reads and exec()s the file's text directly (see ui/instances_store.py's
docstring for why this module follows the same pattern), so no
sys.path/sys.modules juggling is needed to isolate it.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

import ui.profiles_store as profiles_store
from trading.funds import PortfolioBankSettings
from trading.profiles import Profile
from trading.risk_rules import RiskSettings


@pytest.fixture(autouse=True)
def _isolated_manifest(tmp_path, monkeypatch):
    manifest_path = tmp_path / "profiles.py"
    monkeypatch.setattr(profiles_store, "PROFILES_CONFIG_PATH", manifest_path)
    return manifest_path


def _profile(profile_id: str) -> Profile:
    return Profile(
        profile_id=profile_id,
        display_name=profile_id,
        enabled=True,
        signature_type=3,
        max_trade_usd=Decimal("10"),
        risk_settings=RiskSettings(enabled=False),
        portfolio_bank_settings=PortfolioBankSettings(starting_balance_usd=Decimal("50")),
    )


def test_load_profiles_returns_empty_when_no_manifest_exists():
    assert profiles_store.load_profiles() == []


def test_save_then_load_round_trips():
    profiles_store.save_profiles([_profile("a"), _profile("b")])
    loaded = profiles_store.load_profiles()
    assert [p.profile_id for p in loaded] == ["a", "b"]


def test_upsert_appends_new_wallet():
    profiles_store.save_profiles([_profile("a")])
    profiles_store.upsert_profile(_profile("b"))
    loaded = profiles_store.load_profiles()
    assert [p.profile_id for p in loaded] == ["a", "b"]


def test_upsert_replaces_existing_wallet_in_place():
    profiles_store.save_profiles([_profile("a"), _profile("b")])
    updated = replace(_profile("a"), enabled=False)
    profiles_store.upsert_profile(updated)

    loaded = profiles_store.load_profiles()
    assert [p.profile_id for p in loaded] == ["a", "b"]
    assert loaded[0].enabled is False


def test_remove_profile_drops_it():
    profiles_store.save_profiles([_profile("a"), _profile("b")])
    profiles_store.remove_profile("a")
    loaded = profiles_store.load_profiles()
    assert [p.profile_id for p in loaded] == ["b"]


def test_set_enabled_toggles_only_that_wallet():
    profiles_store.save_profiles([_profile("a"), _profile("b")])
    profiles_store.set_enabled("a", False)
    loaded = profiles_store.load_profiles()
    assert loaded[0].enabled is False
    assert loaded[1].enabled is True


def test_migrate_if_needed_creates_manifest_when_missing(_isolated_manifest):
    assert not _isolated_manifest.exists()
    profiles_store.migrate_if_needed()
    assert _isolated_manifest.exists()
    loaded = profiles_store.load_profiles()
    assert len(loaded) == 1
    assert loaded[0].profile_id == "main"


def test_migrate_if_needed_is_a_no_op_when_manifest_exists(_isolated_manifest):
    profiles_store.save_profiles([_profile("a")])
    profiles_store.migrate_if_needed()
    loaded = profiles_store.load_profiles()
    assert [p.profile_id for p in loaded] == ["a"]
