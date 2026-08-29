"""Tests for trading/profiles.py: the wallet manifest shape and its
validation rules.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from trading.funds import PortfolioBankSettings
from trading.profiles import (
    Profile,
    default_profile_from_legacy_configs,
    enabled_profiles,
    get_profile,
    validate_profiles,
)
from trading.risk_rules import RiskSettings


def _profile(
    profile_id="a",
    *,
    enabled=True,
    signature_type=3,
    max_trade_usd=Decimal("10"),
    risk_settings=None,
    portfolio_bank_settings=None,
) -> Profile:
    return Profile(
        profile_id=profile_id,
        display_name=profile_id,
        enabled=enabled,
        signature_type=signature_type,
        max_trade_usd=max_trade_usd,
        risk_settings=risk_settings or RiskSettings(enabled=False),
        portfolio_bank_settings=portfolio_bank_settings
        or PortfolioBankSettings(starting_balance_usd=Decimal("50")),
    )


def test_valid_manifest_passes():
    validate_profiles([_profile("a"), _profile("b")])


def test_duplicate_profile_id_rejected():
    with pytest.raises(ValueError, match="Duplicate profile_id"):
        validate_profiles([_profile("a"), _profile("a")])


def test_invalid_profile_id_characters_rejected():
    with pytest.raises(ValueError, match="Invalid profile_id"):
        validate_profiles([_profile("has-a-dash")])
    with pytest.raises(ValueError, match="Invalid profile_id"):
        validate_profiles([_profile("Has Spaces!")])


def test_empty_profile_id_rejected():
    with pytest.raises(ValueError, match="Invalid profile_id"):
        validate_profiles([_profile("")])


def test_invalid_signature_type_rejected():
    with pytest.raises(ValueError, match="signature_type"):
        validate_profiles([_profile("a", signature_type=7)])


def test_non_positive_max_trade_usd_rejected():
    with pytest.raises(ValueError, match="max_trade_usd"):
        validate_profiles([_profile("a", max_trade_usd=Decimal("0"))])


def test_enabled_profiles_filters_and_preserves_order():
    profiles = [
        _profile("a", enabled=True),
        _profile("b", enabled=False),
        _profile("c", enabled=True),
    ]
    result = enabled_profiles(profiles)
    assert [p.profile_id for p in result] == ["a", "c"]


def test_get_profile_found_and_missing():
    profiles = [_profile("a"), _profile("b")]
    assert get_profile(profiles, "b").profile_id == "b"
    with pytest.raises(ValueError, match="Unknown profile_id"):
        get_profile(profiles, "missing")


def test_default_profile_from_legacy_configs_uses_singletons():
    profile = default_profile_from_legacy_configs()
    assert profile.profile_id == "main"
    assert profile.enabled is True
    validate_profiles([profile])


def test_default_profile_from_legacy_configs_custom_id():
    profile = default_profile_from_legacy_configs(profile_id="custom")
    assert profile.profile_id == "custom"
    validate_profiles([profile])
