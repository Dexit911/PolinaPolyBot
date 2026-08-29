"""Tests for trading/trade_history.py's derived stats.

Regression coverage for a real bug found this session: win_rate divided
by trades_placed (which includes trades still awaiting Gamma
confirmation, won=None), silently diluting the rate with something that
hasn't resolved at all. Strategy-agnostic on purpose -- these stats
don't know or care which strategy placed a trade, so this covers Polina
and CandleStreak sessions alike.
"""

from decimal import Decimal
from pathlib import Path

import pytest

from strategies.types import Outcome
from trading import trade_history as trade_history_module
from trading.trade_history import (
    SessionRecord,
    TradeHistory,
    compute_pnl_usd_from_exit,
    pending_records,
    update_resolved_outcome,
)


def _record(
    *,
    traded=True,
    outcome_held=None,
    resolved_outcome=None,
    won=None,
    pnl_usd=None,
    market_slug="btc-updown-5m-1",
    bot_id=None,
    strategy_key=None,
    market_key=None,
    record_id=None,
    entered_at_ms=None,
    exit_price=None,
    close_reason=None,
):
    return SessionRecord(
        market_slug=market_slug,
        resolved_at_ms=1,
        traded=traded,
        outcome_held=outcome_held,
        resolved_outcome=resolved_outcome,
        won=won,
        entry_price=Decimal("0.5") if traded else None,
        amount_usd=Decimal("5.00") if traded else None,
        pnl_usd=pnl_usd,
        bot_id=bot_id,
        strategy_key=strategy_key,
        market_key=market_key,
        record_id=record_id,
        entered_at_ms=entered_at_ms,
        exit_price=exit_price,
        close_reason=close_reason,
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


def test_session_record_json_round_trip_preserves_bot_identity():
    record = _record(
        outcome_held=Outcome.UP,
        resolved_outcome=Outcome.UP,
        won=True,
        pnl_usd=Decimal("5.00"),
        bot_id="btc-5m-streak",
        strategy_key="candle_streak",
        market_key="btc-5m",
        record_id="abc123",
    )
    restored = SessionRecord.from_json_dict(record.to_json_dict())
    assert restored == record


def test_session_record_json_round_trip_preserves_entered_at_ms():
    """entered_at_ms is the timestamp analysis should bucket by (hour of
    day, day of week, etc.) to find when trading is most active --
    resolved_at_ms lags behind it by however long the session window ran
    after entry, so it must survive the round trip separately.
    """
    record = _record(
        outcome_held=Outcome.UP,
        resolved_outcome=Outcome.UP,
        won=True,
        pnl_usd=Decimal("5.00"),
        entered_at_ms=1_700_000_000_000,
    )
    restored = SessionRecord.from_json_dict(record.to_json_dict())
    assert restored == record
    assert restored.entered_at_ms == 1_700_000_000_000


def test_legacy_json_line_without_identity_fields_loads_with_none():
    legacy_dict = {
        "market_slug": "btc-updown-5m-1",
        "resolved_at_ms": 1,
        "traded": False,
        "outcome_held": None,
        "resolved_outcome": None,
        "won": None,
        "entry_price": None,
        "amount_usd": None,
        "pnl_usd": None,
    }
    restored = SessionRecord.from_json_dict(legacy_dict)
    assert restored.bot_id is None
    assert restored.strategy_key is None
    assert restored.market_key is None
    assert restored.record_id is None
    assert restored.entered_at_ms is None


def test_update_resolved_outcome_matches_by_record_id_not_slug(tmp_path):
    """Two bots trading a same-templated slug (not possible with unique
    market keys today, but the whole point of record_id is to not depend
    on that) -- resolving one record_id must not touch the other.
    """
    path = tmp_path / "trade_history.jsonl"
    record_a = _record(
        outcome_held=Outcome.UP, resolved_outcome=None, bot_id="bot-a", record_id="rec-a"
    )
    record_b = _record(
        outcome_held=Outcome.DOWN, resolved_outcome=None, bot_id="bot-b", record_id="rec-b"
    )
    history = TradeHistory(records=[record_a, record_b])

    update_resolved_outcome(history, record_a, Outcome.UP, path=path)

    resolved_a = next(r for r in history.records if r.record_id == "rec-a")
    still_pending_b = next(r for r in history.records if r.record_id == "rec-b")
    assert resolved_a.resolved_outcome == Outcome.UP
    assert resolved_a.won is True
    assert still_pending_b.resolved_outcome is None
    assert still_pending_b.won is None


def test_update_resolved_outcome_legacy_fallback_matches_by_slug(tmp_path):
    """A record written before bot identity existed (record_id=None) can
    only be matched by market_slug -- the legacy behavior this replaces.
    """
    path = tmp_path / "trade_history.jsonl"
    legacy_record = _record(outcome_held=Outcome.UP, resolved_outcome=None, record_id=None)
    history = TradeHistory(records=[legacy_record])

    update_resolved_outcome(history, legacy_record, Outcome.UP, path=path)

    (resolved,) = history.records
    assert resolved.resolved_outcome == Outcome.UP
    assert resolved.won is True


def test_pending_records_returns_only_unresolved():
    pending = _record(resolved_outcome=None)
    resolved = _record(resolved_outcome=Outcome.UP, won=True, pnl_usd=Decimal("1"))
    history = TradeHistory(records=[pending, resolved])
    assert pending_records(history) == [pending]


def test_pending_records_excludes_bracket_closed_rows():
    """A row closed early by a take-profit/stop-loss (bot/settlement.py::
    settle_bracket_fill) has resolved_outcome=None forever -- it never
    needs Gamma -- so without the close_reason check it would look
    pending to trading/pending_resolution.py forever too.
    """
    still_pending = _record(resolved_outcome=None)
    bracket_closed = _record(
        resolved_outcome=None,
        won=True,
        pnl_usd=Decimal("1"),
        exit_price=Decimal("0.6"),
        close_reason="take_profit",
    )
    history = TradeHistory(records=[still_pending, bracket_closed])
    assert pending_records(history) == [still_pending]


def test_session_record_json_round_trip_preserves_bracket_close_fields():
    record = _record(
        outcome_held=Outcome.UP,
        resolved_outcome=None,
        won=True,
        pnl_usd=Decimal("1.25"),
        exit_price=Decimal("0.625"),
        close_reason="stop_loss",
    )
    restored = SessionRecord.from_json_dict(record.to_json_dict())
    assert restored == record
    assert restored.exit_price == Decimal("0.625")
    assert restored.close_reason == "stop_loss"


def test_compute_pnl_usd_from_exit_profit_on_price_rise():
    profit = compute_pnl_usd_from_exit(
        entry_price=Decimal("0.5"), exit_price=Decimal("0.6"), amount_usd=Decimal("10")
    )
    # 10 / 0.5 = 20 shares bought, sold at 0.6 = 12, net +2.
    assert profit == Decimal("2")


def test_compute_pnl_usd_from_exit_loss_on_price_drop():
    loss = compute_pnl_usd_from_exit(
        entry_price=Decimal("0.5"), exit_price=Decimal("0.4"), amount_usd=Decimal("10")
    )
    # 20 shares sold at 0.4 = 8, net -2.
    assert loss == Decimal("-2")


def test_compute_pnl_usd_from_exit_zero_entry_price_is_total_loss():
    loss = compute_pnl_usd_from_exit(
        entry_price=Decimal("0"), exit_price=Decimal("0.4"), amount_usd=Decimal("10")
    )
    assert loss == Decimal("-10")


def test_update_resolved_outcome_retries_through_transient_permission_error(
    tmp_path, monkeypatch
):
    """Regression for a real crash: on Windows, antivirus/cloud-sync can
    briefly hold the just-written .tmp file, so os.replace() raises
    PermissionError even though nothing in this process holds a lock.
    Before this fix that one-off error bubbled up and bot/supervisor.py
    killed the bot for good; it should now be absorbed by a short retry.
    """
    monkeypatch.setattr(trade_history_module.time, "sleep", lambda _seconds: None)

    real_replace = Path.replace
    calls = {"count": 0}

    def flaky_replace(self, target):
        calls["count"] += 1
        if calls["count"] < 3:
            raise PermissionError(5, "Access is denied")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)

    path = tmp_path / "trade_history.jsonl"
    record = _record(outcome_held=Outcome.UP, resolved_outcome=None, record_id="rec-a")
    history = TradeHistory(records=[record])

    update_resolved_outcome(history, record, Outcome.UP, path=path)

    assert calls["count"] == 3
    (resolved,) = history.records
    assert resolved.resolved_outcome == Outcome.UP
    assert path.exists()


def test_update_resolved_outcome_gives_up_after_exhausting_retries(tmp_path, monkeypatch):
    """A persistent (not transient) lock should still surface as a real
    error instead of retrying forever or silently swallowing it.
    """
    monkeypatch.setattr(trade_history_module.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        Path,
        "replace",
        lambda self, target: (_ for _ in ()).throw(PermissionError(5, "Access is denied")),
    )

    path = tmp_path / "trade_history.jsonl"
    record = _record(outcome_held=Outcome.UP, resolved_outcome=None, record_id="rec-a")
    history = TradeHistory(records=[record])

    with pytest.raises(PermissionError):
        update_resolved_outcome(history, record, Outcome.UP, path=path)
