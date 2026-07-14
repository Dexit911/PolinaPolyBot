"""Tests for trading/outcome_catalog/catalog.py::OutcomeCatalog.

No network, no real waiting -- every test here builds a fresh in-memory
OutcomeCatalog and feeds it synthetic (start_ts, price) pairs directly.
Each test covers a real behavior this catalog is specifically designed
to get right (several of them bugs actually found and fixed this way
during development, not hypothetical edge cases):

    - a single anchor price sets up "pending" but resolves nothing yet
    - two anchors exactly one window apart resolve UP or DOWN correctly
    - a gap (missed anchor(s)) fills every skipped window with
      Outcome.NONE instead of silently discarding history
    - stale/duplicate anchors are ignored rather than corrupting state
    - recent()/recent_with_start_ts() only ever hand out data if it's
      current for the caller's own window, and limit=0 means "nothing"
      (Python's own list[-0:] would otherwise silently mean "everything")
    - the one-time Gamma backfill (seed_gamma_backfill) can only run on
      a catalog that hasn't resolved anything yet, and its own entries
      chain correctly into whatever the live RTDS pairing adds after it
"""

from decimal import Decimal

import pytest

from strategies.types import Outcome
from trading.outcome_catalog import OutcomeCatalog, OutcomeSource

WINDOW_SECONDS = 300


def make_catalog() -> OutcomeCatalog:
    return OutcomeCatalog(market_key="btc-5m", window_seconds=WINDOW_SECONDS)


def test_first_anchor_price_resolves_nothing():
    catalog = make_catalog()

    resolved = catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))

    assert resolved == ()
    assert catalog.outcomes == []


def test_second_anchor_one_window_later_resolves_up_when_price_rises():
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))

    resolved = catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))

    assert resolved == ((1000, Outcome.UP, OutcomeSource.RTDS),)
    assert catalog.outcomes == [Outcome.UP]


def test_second_anchor_one_window_later_resolves_down_when_price_falls():
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))

    resolved = catalog.record_anchor_price(start_ts=1300, price=Decimal("95"))

    assert resolved == ((1000, Outcome.DOWN, OutcomeSource.RTDS),)


def test_equal_price_resolves_up_not_down():
    """The market's own rule: UP if the end price is >= the start price,
    not strictly greater -- a flat window still counts as UP."""
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))

    resolved = catalog.record_anchor_price(start_ts=1300, price=Decimal("100"))

    assert resolved == ((1000, Outcome.UP, OutcomeSource.RTDS),)


def test_gap_fills_none_for_every_skipped_window():
    """Real production scenario this was built for: the process missed
    one or more boundaries (e.g. the websocket-freeze bug this session
    diagnosed and fixed). Every skipped window -- including the one
    whose end price we now can't confirm either -- becomes Outcome.NONE,
    not a silently discarded chain.
    """
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))  # resolves 1000 -> UP

    # Anchor for 2200 arrives next instead of 1600 -- windows 1600 and
    # 1900 were both missed, and 1300's own end price is now unknown too.
    resolved = catalog.record_anchor_price(start_ts=2200, price=Decimal("110"))

    assert resolved == (
        (1300, Outcome.NONE, OutcomeSource.RTDS),
        (1600, Outcome.NONE, OutcomeSource.RTDS),
        (1900, Outcome.NONE, OutcomeSource.RTDS),
    )
    assert catalog.outcomes == [Outcome.UP, Outcome.NONE, Outcome.NONE, Outcome.NONE]


def test_pending_gap_start_ts_values_returns_only_none_entries():
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))  # 1000 -> UP

    # 1900 arrives instead of 1600 -- 1300 and 1600 both become gaps.
    catalog.record_anchor_price(start_ts=1900, price=Decimal("110"))

    assert catalog.pending_gap_start_ts_values() == (1300, 1600)


def test_repair_gap_patches_a_none_entry_and_tags_it_gamma():
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))  # 1000 -> UP
    catalog.record_anchor_price(start_ts=1900, price=Decimal("110"))  # gaps: 1300, 1600

    assert catalog.repair_gap(start_ts=1300, outcome=Outcome.DOWN) is True

    assert catalog.pending_gap_start_ts_values() == (1600,)
    assert catalog.all_with_start_ts(most_recent_start_ts=1600) == (
        (1000, Outcome.UP, OutcomeSource.RTDS),
        (1300, Outcome.DOWN, OutcomeSource.GAMMA),
        (1600, Outcome.NONE, OutcomeSource.RTDS),
    )


def test_repair_gap_is_a_noop_for_an_already_resolved_or_unknown_start_ts():
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))  # 1000 -> UP

    # Already resolved (not a gap) -- refuses to overwrite a real answer.
    assert catalog.repair_gap(start_ts=1000, outcome=Outcome.DOWN) is False
    # Never existed in the catalog at all.
    assert catalog.repair_gap(start_ts=9999, outcome=Outcome.UP) is False
    assert catalog.outcomes == [Outcome.UP]


def test_duplicate_or_earlier_start_ts_is_ignored():
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))

    # Same boundary again, and an earlier one -- neither should resolve
    # anything or disturb what's already there.
    assert catalog.record_anchor_price(start_ts=1300, price=Decimal("999")) == ()
    assert catalog.record_anchor_price(start_ts=900, price=Decimal("999")) == ()
    assert catalog.outcomes == [Outcome.UP]


def test_recent_is_empty_when_stale():
    """A caller must pass the window immediately before its own session
    -- if that doesn't match the newest resolved entry, the catalog
    hands back nothing rather than a stale tail from before a gap.

    After these two calls, window 1000 is resolved (_last_resolved_
    start_ts=1000) -- correct for a caller whose own session starts at
    1300 (most_recent_start_ts=1300-300=1000). A caller starting later
    still, e.g. at 1900 (most_recent_start_ts=1600), doesn't match --
    that's the stale case.
    """
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))

    assert catalog.recent(1, most_recent_start_ts=1000) == (Outcome.UP,)
    assert catalog.recent(1, most_recent_start_ts=1600) == ()


@pytest.mark.parametrize("limit", [0, -1, -5])
def test_recent_with_non_positive_limit_returns_nothing(limit):
    """Regression test for a real bug: Python's list[-0:] equals
    list[0:], which silently means "everything" -- not what a strategy
    with required_history_depth=0 (the default, meaning "no history
    wanted") should get back.
    """
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))

    assert catalog.recent(limit, most_recent_start_ts=1000) == ()
    assert catalog.recent_with_start_ts(limit, most_recent_start_ts=1000) == ()


def test_recent_with_start_ts_returns_only_the_requested_tail():
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))  # 1000 -> UP
    catalog.record_anchor_price(start_ts=1600, price=Decimal("95"))  # 1300 -> DOWN
    catalog.record_anchor_price(start_ts=1900, price=Decimal("95"))  # 1600 -> UP

    assert catalog.recent_with_start_ts(2, most_recent_start_ts=1600) == (
        (1300, Outcome.DOWN),
        (1600, Outcome.UP),
    )


def test_all_with_start_ts_keeps_source_tags():
    catalog = make_catalog()
    catalog.seed_gamma_backfill([(400, Outcome.UP), (700, Outcome.DOWN)])
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))  # resolves 1000 -> UP

    assert catalog.all_with_start_ts(most_recent_start_ts=1000) == (
        (400, Outcome.UP, OutcomeSource.GAMMA),
        (700, Outcome.DOWN, OutcomeSource.GAMMA),
        (1000, Outcome.UP, OutcomeSource.RTDS),
    )


def test_seed_gamma_backfill_populates_entries():
    catalog = make_catalog()

    catalog.seed_gamma_backfill([(100, Outcome.UP), (400, Outcome.DOWN)])

    assert catalog.outcomes == [Outcome.UP, Outcome.DOWN]
    assert catalog.recent(2, most_recent_start_ts=400) == (Outcome.UP, Outcome.DOWN)


def test_seed_gamma_backfill_empty_list_is_a_noop():
    catalog = make_catalog()

    catalog.seed_gamma_backfill([])

    assert catalog.outcomes == []
    # Still fresh -- a later real seed call must still be allowed.
    catalog.seed_gamma_backfill([(100, Outcome.UP)])
    assert catalog.outcomes == [Outcome.UP]


def test_seed_gamma_backfill_raises_if_catalog_already_resolved_something():
    catalog = make_catalog()
    catalog.record_anchor_price(start_ts=1000, price=Decimal("100"))
    catalog.record_anchor_price(start_ts=1300, price=Decimal("105"))  # resolves 1000 -> UP

    with pytest.raises(RuntimeError):
        catalog.seed_gamma_backfill([(700, Outcome.DOWN)])


def test_seed_gamma_backfill_then_live_rtds_chain_continues_seamlessly():
    """The exact startup sequence a real 5m/15m session goes through:
    the current session's own anchor is captured first (setting
    _pending_anchor_start_ts, but resolving nothing since nothing came
    before it in this process), *then* the one-time Gamma backfill
    seeds the history before it. The live RTDS chain must then continue
    correctly from the seeded tail, not get confused by it.
    """
    catalog = make_catalog()

    # This session's own anchor, captured via RTDS before the backfill runs.
    catalog.record_anchor_price(start_ts=5000, price=Decimal("100"))

    # One-time startup Gamma backfill for the windows before it.
    catalog.seed_gamma_backfill(
        [(4100, Outcome.UP), (4400, Outcome.DOWN), (4700, Outcome.UP)]
    )

    # Next live anchor resolves *this* session (5000) via RTDS, chained
    # right after the Gamma-seeded tail.
    resolved = catalog.record_anchor_price(start_ts=5300, price=Decimal("105"))

    assert resolved == ((5000, Outcome.UP, OutcomeSource.RTDS),)
    assert catalog.all_with_start_ts(most_recent_start_ts=5000) == (
        (4100, Outcome.UP, OutcomeSource.GAMMA),
        (4400, Outcome.DOWN, OutcomeSource.GAMMA),
        (4700, Outcome.UP, OutcomeSource.GAMMA),
        (5000, Outcome.UP, OutcomeSource.RTDS),
    )
