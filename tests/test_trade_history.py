"""Tests for trading/trade_history.py's derived stats.

Regression coverage for a real bug found this session: win_rate divided
by trades_placed (which includes trades still awaiting Gamma
confirmation, won=None), silently diluting the rate with something that
hasn't resolved at all. Strategy-agnostic on purpose -- these stats
don't know or care which strategy placed a trade, so this covers Polina
and CandleStreak sessions alike.
"""

from decimal import Decimal

from strategies.types import Outcome
from trading.trade_history import SessionRecord, TradeHistory


def _record(*, traded=True, outcome_held=None, resolved_outcome=None, won=None, pnl_usd=None):
    return SessionRecord(
        market_slug="btc-updown-5m-1",
        resolved_at_ms=1,
        traded=traded,
        outcome_held=outcome_held,
        resolved_outcome=resolved_outcome,
        won=won,
        entry_price=Decimal("0.5") if traded else None,
        amount_usd=Decimal("5.00") if traded else None,
        pnl_usd=pnl_usd,
    )


def test_win_rate_excludes_still_pending_trades():
    """One resolved win, one still-pending trade (won=None) -- win_rate
    must be 100%, not diluted to 50% by the pending one.
    """
    history = TradeHistory(
        records=[
            _record(outcome_held=Outcome.DOWN, resolved_outcome=None, won=None, pnl_usd=None),
            _record(
                outcome_held=Outcome.UP, resolved_outcome=Outcome.UP, won=True,
                pnl_usd=Decimal("5.00"),
            ),
        ]
    )
    assert history.win_rate == Decimal("1")


def test_win_rate_is_none_when_nothing_has_resolved_yet():
    history = TradeHistory(records=[_record(won=None, pnl_usd=None)])
    assert history.win_rate is None


def test_total_pnl_ignores_pending_trades():
    history = TradeHistory(
        records=[
            _record(won=None, pnl_usd=None),
            _record(won=True, pnl_usd=Decimal("5.00")),
            _record(won=False, pnl_usd=Decimal("-5.00")),
        ]
    )
    assert history.total_pnl_usd == Decimal("0.00")


def test_win_and_loss_counts_do_not_count_pending():
    history = TradeHistory(
        records=[
            _record(won=None, pnl_usd=None),
            _record(won=True, pnl_usd=Decimal("5.00")),
        ]
    )
    assert history.win_count == 1
    assert history.loss_count == 0
    assert history.trades_placed == 2


def test_profit_factor_none_with_no_losses():
    history = TradeHistory(records=[_record(won=True, pnl_usd=Decimal("5.00"))])
    assert history.profit_factor is None


def test_profit_factor_computed_from_resolved_trades_only():
    history = TradeHistory(
        records=[
            _record(won=None, pnl_usd=None),
            _record(won=True, pnl_usd=Decimal("10.00")),
            _record(won=False, pnl_usd=Decimal("-5.00")),
        ]
    )
    assert history.profit_factor == Decimal("2")


def test_session_record_json_round_trip_preserves_pending_state():
    record = _record(outcome_held=Outcome.DOWN, resolved_outcome=None, won=None, pnl_usd=None)
    restored = SessionRecord.from_json_dict(record.to_json_dict())
    assert restored == record
