"""Tests for bot/runner.py::_fast_loss_detected -- the RTDS-derived early
loss signal trading/funds::LiveLossGuard.record_fast_loss() acts on (see
that class's own docstring for the full asymmetric-trust reasoning). Pure
logic, no asyncio loop needed -- the async wiring itself (bot/runner.py's
while-loop) is exercised indirectly by tests/test_supervisor.py.
"""

from __future__ import annotations

from decimal import Decimal

from bot.runner import _fast_loss_detected
from strategies.types import Outcome
from trading.outcome_catalog import OutcomeCatalog


def _catalog_with_resolved_window(
    *, start_ts: int, window_seconds: int, start_price: str, end_price: str
) -> OutcomeCatalog:
    catalog = OutcomeCatalog(market_key="btc-5m", window_seconds=window_seconds)
    catalog.record_anchor_price(start_ts=start_ts, price=Decimal(start_price))
    catalog.record_anchor_price(start_ts=start_ts + window_seconds, price=Decimal(end_price))
    return catalog


def test_detects_a_loss_when_rtds_disagrees_with_the_bet():
    catalog = _catalog_with_resolved_window(
        start_ts=1000, window_seconds=300, start_price="100", end_price="90"  # resolves DOWN
    )
    assert (
        _fast_loss_detected(
            outcome_catalog=catalog, just_ended_start_ts=1000, entry_outcome=Outcome.UP
        )
        is True
    )


def test_no_loss_when_rtds_agrees_with_the_bet():
    catalog = _catalog_with_resolved_window(
        start_ts=1000, window_seconds=300, start_price="100", end_price="110"  # resolves UP
    )
    assert (
        _fast_loss_detected(
            outcome_catalog=catalog, just_ended_start_ts=1000, entry_outcome=Outcome.UP
        )
        is False
    )


def test_no_loss_when_catalog_has_not_resolved_that_window_yet():
    """No RTDS answer at all (e.g. this strategy never requested
    LiveFeed.MARKET_HISTORY, so the catalog was never fed) -- must fall
    back to False (not a loss), never guess.
    """
    catalog = OutcomeCatalog(market_key="btc-5m", window_seconds=300)
    assert (
        _fast_loss_detected(
            outcome_catalog=catalog, just_ended_start_ts=1000, entry_outcome=Outcome.UP
        )
        is False
    )


def test_no_loss_when_catalog_is_stale_for_a_different_window():
    """OutcomeCatalog.recent()'s own staleness check -- asking about a
    window that isn't the catalog's most-recently-resolved one must not
    be treated as a loss, even though the catalog has data.
    """
    catalog = _catalog_with_resolved_window(
        start_ts=1000, window_seconds=300, start_price="100", end_price="90"
    )
    assert (
        _fast_loss_detected(
            outcome_catalog=catalog, just_ended_start_ts=2000, entry_outcome=Outcome.UP
        )
        is False
    )


def test_no_loss_for_a_gap_entry():
    """A missed anchor capture resolves to Outcome.NONE, never a guess --
    must not be treated as a loss (or a win).
    """
    catalog = OutcomeCatalog(market_key="btc-5m", window_seconds=300)
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1600, price=Decimal("110"))  # skips 1300 -> gap
    assert (
        _fast_loss_detected(
            outcome_catalog=catalog, just_ended_start_ts=1300, entry_outcome=Outcome.UP
        )
        is False
    )
