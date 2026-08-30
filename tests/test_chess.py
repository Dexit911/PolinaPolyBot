"""Tests for strategies/chess.py: ChessSettings validation and
ChessStrategy.evaluate()'s king-trigger/pawn-lag/bracket logic.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from market.state import MarketSnapshot, PeerBookSnapshot
from strategies.chess import ChessSettings, ChessStrategy
from strategies.types import Outcome, OrderSide, TimeInForce


def _settings(**overrides) -> ChessSettings:
    defaults = dict(
        king_market_key="btc-5m",
        window_start="00:00",
        window_end="03:00",
        x=Decimal("0.80"),
        diff=Decimal("0.10"),
        take_profit_offset=Decimal("0.10"),
        stop_loss_offset=Decimal("0.10"),
        amount_usd=Decimal("5"),
    )
    defaults.update(overrides)
    return ChessSettings(**defaults)


def _snapshot(
    *,
    elapsed_seconds: int = 90,
    king_up: Decimal | None = None,
    king_down: Decimal | None = None,
    king_market_key: str = "btc-5m",
    king_present: bool = True,
    up_best_ask: Decimal | None = None,
    down_best_ask: Decimal | None = None,
    market_slug: str = "eth-updown-test",
) -> MarketSnapshot:
    window_start = 0
    peer_books = {}
    if king_present:
        peer_books[king_market_key] = PeerBookSnapshot(
            market_key=king_market_key,
            market_slug="btc-updown-test",
            up_price=king_up,
            down_price=king_down,
            timestamp_ms=1_000,
        )
    return MarketSnapshot(
        market_slug=market_slug,
        market_window_start=window_start,
        market_window_end=300,
        price_to_beat=Decimal("100"),
        current_price=None,
        up_best_ask=up_best_ask,
        down_best_ask=down_best_ask,
        up_token_id="up-token",
        down_token_id="down-token",
        current_price_timestamp_ms=None,
        up_price_timestamp_ms=None,
        down_price_timestamp_ms=None,
        captured_at_ms=(window_start + elapsed_seconds) * 1000,
        peer_books=peer_books,
    )


# ----------------------------------------------------------------- ChessSettings


def test_settings_rejects_window_end_before_start():
    with pytest.raises(ValueError, match="window_end must be after window_start"):
        _settings(window_start="03:00", window_end="02:00")


def test_settings_rejects_malformed_window():
    with pytest.raises(ValueError, match="MM:SS"):
        _settings(window_start="not-a-time")


def test_settings_rejects_empty_king_market_key():
    with pytest.raises(ValueError, match="king_market_key"):
        _settings(king_market_key="")


def test_settings_rejects_x_out_of_range():
    with pytest.raises(ValueError, match="x must be between 0 and 1"):
        _settings(x=Decimal("1.5"))


def test_settings_rejects_non_positive_diff():
    with pytest.raises(ValueError, match="diff"):
        _settings(diff=Decimal("0"))


def test_settings_rejects_diff_that_swallows_x():
    with pytest.raises(ValueError, match="x - diff"):
        _settings(x=Decimal("0.10"), diff=Decimal("0.20"))


def test_settings_rejects_non_positive_take_profit_offset():
    with pytest.raises(ValueError, match="take_profit_offset"):
        _settings(take_profit_offset=Decimal("0"))


def test_settings_rejects_non_positive_stop_loss_offset():
    with pytest.raises(ValueError, match="stop_loss_offset"):
        _settings(stop_loss_offset=Decimal("0"))


def test_settings_rejects_non_positive_amount_usd():
    with pytest.raises(ValueError, match="amount_usd"):
        _settings(amount_usd=Decimal("-1"))


def test_settings_rejects_max_entries_below_one():
    with pytest.raises(ValueError, match="max_entries_per_session"):
        _settings(max_entries_per_session=0)


def test_settings_window_seconds_properties():
    settings = _settings(window_start="00:30", window_end="02:15")
    assert settings.window_start_seconds == 30
    assert settings.window_end_seconds == 135


def test_peer_market_keys_returns_king_market_key():
    strategy = ChessStrategy(settings=_settings(king_market_key="btc-15m"))
    assert strategy.peer_market_keys == frozenset({"btc-15m"})


# --------------------------------------------------------------------- evaluate()


def test_no_order_outside_peek_window():
    strategy = ChessStrategy(settings=_settings(window_start="00:00", window_end="01:00"))
    snapshot = _snapshot(elapsed_seconds=120, king_up=Decimal("0.9"))

    result = strategy.evaluate(snapshot)

    assert not result.should_trade
    assert "peek window" in result.reason


def test_no_order_when_king_data_missing():
    strategy = ChessStrategy(settings=_settings())
    snapshot = _snapshot(king_present=False)

    result = strategy.evaluate(snapshot)

    assert not result.should_trade
    assert "No data yet" in result.reason


def test_no_order_when_king_hasnt_crossed_x():
    strategy = ChessStrategy(settings=_settings(x=Decimal("0.80")))
    snapshot = _snapshot(king_up=Decimal("0.5"), king_down=Decimal("0.5"))

    result = strategy.evaluate(snapshot)

    assert not result.should_trade
    assert "hasn't crossed" in result.reason


def test_enters_up_when_king_up_crosses_x_and_pawn_lags():
    strategy = ChessStrategy(
        settings=_settings(
            x=Decimal("0.80"),
            diff=Decimal("0.10"),
            take_profit_offset=Decimal("0.10"),
            stop_loss_offset=Decimal("0.05"),
            amount_usd=Decimal("7"),
        )
    )
    snapshot = _snapshot(king_up=Decimal("0.85"), up_best_ask=Decimal("0.65"))

    result = strategy.evaluate(snapshot)

    assert result.should_trade
    order = result.order
    assert order.outcome == Outcome.UP
    assert order.side == OrderSide.BUY
    assert order.token_id == "up-token"
    assert order.limit_price == Decimal("0.65")
    assert order.amount_usd == Decimal("7")
    assert order.time_in_force == TimeInForce.GTC
    assert order.bracket is not None
    assert order.bracket.take_profit.limit_price == Decimal("0.75")
    assert order.bracket.take_profit.side == OrderSide.SELL
    assert order.bracket.take_profit.outcome == Outcome.UP
    assert order.bracket.stop_loss.limit_price == Decimal("0.60")
    assert order.bracket.stop_loss.side == OrderSide.SELL


def test_enters_down_when_king_down_crosses_x_and_pawn_lags():
    strategy = ChessStrategy(settings=_settings())
    snapshot = _snapshot(king_down=Decimal("0.85"), down_best_ask=Decimal("0.65"))

    result = strategy.evaluate(snapshot)

    assert result.should_trade
    assert result.order.outcome == Outcome.DOWN
    assert result.order.token_id == "down-token"
    assert result.order.limit_price == Decimal("0.65")


def test_no_order_when_pawn_already_caught_up():
    strategy = ChessStrategy(settings=_settings(x=Decimal("0.80"), diff=Decimal("0.10")))
    snapshot = _snapshot(king_up=Decimal("0.85"), up_best_ask=Decimal("0.75"))

    result = strategy.evaluate(snapshot)

    assert not result.should_trade
    assert "hasn't lagged enough" in result.reason


def test_no_order_when_pawn_ask_missing():
    strategy = ChessStrategy(settings=_settings())
    snapshot = _snapshot(king_up=Decimal("0.85"), up_best_ask=None)

    result = strategy.evaluate(snapshot)

    assert not result.should_trade
    assert "no" in result.reason.lower()


def test_no_order_when_stop_loss_would_go_non_positive():
    strategy = ChessStrategy(
        settings=_settings(x=Decimal("0.20"), diff=Decimal("0.05"), stop_loss_offset=Decimal("0.5"))
    )
    snapshot = _snapshot(king_up=Decimal("0.25"), up_best_ask=Decimal("0.1"))

    result = strategy.evaluate(snapshot)

    assert not result.should_trade
    assert "stop_loss_offset" in result.reason


def test_ties_prefer_up():
    strategy = ChessStrategy(settings=_settings(x=Decimal("0.80"), diff=Decimal("0.10")))
    snapshot = _snapshot(
        king_up=Decimal("0.85"),
        king_down=Decimal("0.85"),
        up_best_ask=Decimal("0.65"),
        down_best_ask=Decimal("0.65"),
    )

    result = strategy.evaluate(snapshot)

    assert result.should_trade
    assert result.order.outcome == Outcome.UP


def test_max_entries_per_session_gating():
    strategy = ChessStrategy(settings=_settings(max_entries_per_session=1))

    first = strategy.evaluate(
        _snapshot(king_up=Decimal("0.85"), up_best_ask=Decimal("0.65"), market_slug="eth-updown-1")
    )
    assert first.should_trade

    second = strategy.evaluate(
        _snapshot(king_up=Decimal("0.85"), up_best_ask=Decimal("0.65"), market_slug="eth-updown-1")
    )
    assert not second.should_trade
    assert "Already placed" in second.reason

    third = strategy.evaluate(
        _snapshot(king_up=Decimal("0.85"), up_best_ask=Decimal("0.65"), market_slug="eth-updown-2")
    )
    assert third.should_trade


def test_settings_allows_none_take_profit_and_stop_loss_offsets():
    _settings(take_profit_offset=None, stop_loss_offset=None)


def test_settings_rejects_non_positive_take_profit_offset_when_given():
    with pytest.raises(ValueError, match="take_profit_offset"):
        _settings(take_profit_offset=Decimal("0"))


def test_settings_rejects_non_positive_stop_loss_offset_when_given():
    with pytest.raises(ValueError, match="stop_loss_offset"):
        _settings(stop_loss_offset=Decimal("-1"))


def test_no_stop_loss_leg_when_stop_loss_offset_is_none():
    strategy = ChessStrategy(
        settings=_settings(take_profit_offset=Decimal("0.10"), stop_loss_offset=None)
    )
    snapshot = _snapshot(king_up=Decimal("0.85"), up_best_ask=Decimal("0.65"))

    result = strategy.evaluate(snapshot)

    assert result.should_trade
    assert result.order.bracket is not None
    assert result.order.bracket.stop_loss is None
    assert result.order.bracket.take_profit is not None
    assert result.order.bracket.take_profit.limit_price == Decimal("0.75")


def test_no_take_profit_leg_when_take_profit_offset_is_none():
    strategy = ChessStrategy(
        settings=_settings(take_profit_offset=None, stop_loss_offset=Decimal("0.10"))
    )
    snapshot = _snapshot(king_up=Decimal("0.85"), up_best_ask=Decimal("0.65"))

    result = strategy.evaluate(snapshot)

    assert result.should_trade
    assert result.order.bracket is not None
    assert result.order.bracket.take_profit is None
    assert result.order.bracket.stop_loss is not None
    assert result.order.bracket.stop_loss.limit_price == Decimal("0.55")


def test_no_bracket_at_all_when_both_offsets_are_none():
    strategy = ChessStrategy(
        settings=_settings(take_profit_offset=None, stop_loss_offset=None)
    )
    snapshot = _snapshot(king_up=Decimal("0.85"), up_best_ask=Decimal("0.65"))

    result = strategy.evaluate(snapshot)

    assert result.should_trade
    assert result.order.bracket is None


def test_max_entries_per_session_allows_more_than_one_when_configured():
    strategy = ChessStrategy(settings=_settings(max_entries_per_session=2))

    first = strategy.evaluate(
        _snapshot(king_up=Decimal("0.85"), up_best_ask=Decimal("0.65"), market_slug="eth-updown-1")
    )
    second = strategy.evaluate(
        _snapshot(king_up=Decimal("0.85"), up_best_ask=Decimal("0.65"), market_slug="eth-updown-1")
    )
    third = strategy.evaluate(
        _snapshot(king_up=Decimal("0.85"), up_best_ask=Decimal("0.65"), market_slug="eth-updown-1")
    )

    assert first.should_trade
    assert second.should_trade
    assert not third.should_trade
