"""Tests for trading/risk_rules.py::RiskSettings validation."""

from __future__ import annotations

import pytest

from trading.risk_rules import RiskSettings


def test_switch_to_paper_after_losses_defaults_to_off():
    assert RiskSettings(enabled=True).switch_to_paper_after_losses is None


def test_switch_to_paper_after_losses_accepts_positive_int():
    settings = RiskSettings(enabled=True, switch_to_paper_after_losses=3)
    assert settings.switch_to_paper_after_losses == 3


@pytest.mark.parametrize("value", [0, -1])
def test_switch_to_paper_after_losses_rejects_non_positive(value):
    with pytest.raises(ValueError, match="switch_to_paper_after_losses"):
        RiskSettings(enabled=True, switch_to_paper_after_losses=value)
