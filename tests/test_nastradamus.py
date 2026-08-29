"""Tests for strategies/nastradamus.py: NastradamusSettings validation and
NastradamusStrategy.evaluate()'s entry/bracket logic.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from market.state import MarketSnapshot
from strategies.nastradamus import NastradamusSettings, NastradamusStrategy
from strategies.types import Outcome, OrderSide, TimeInForce


def _settings(**overrides) -> NastradamusSettings:
    defaults = dict(
        window_start="03:00",
        window_end="04:00",
        entry_threshold=Decimal("0.55"),
        take_profit_offset=Decimal("0.05"),
        stop_loss_offset=Decimal("0.05"),
        amount_usd=Decimal("5"),
    )
    defaults.update(overrides)
    return NastradamusSettings(**defaults)


def _snapshot(
    *,
    elapsed_seconds: int = 210,
    next_up_best_bid: Decimal | None = None,
    next_down_best_bid: Decimal | None = None,
    next_up_token_id: str | None = "next-up-token",
    next_down_token_id: str | None = "next-down-token",
) -> MarketSnapshot:
    window_start = 0
    return MarketSnapshot(
        market_slug="btc-updown-test",
        market_window_start=window_start,
        market_window_end=300,
        price_to_beat=Decimal("100"),
        current_price=None,
        up_best_ask=None,
        down_best_ask=None,
        up_token_id="up-token",
        down_token_id="down-token",
        current_price_timestamp_ms=None,
        up_price_timestamp_ms=None,
        down_price_timestamp_ms=None,
        captured_at_ms=(window_start + elapsed_seconds) * 1000,
        next_market_slug="btc-updown-test-next",
        next_up_token_id=next_up_token_id,
        next_down_token_id=next_down_token_id,
        next_up_best_bid=next_up_best_bid,
        next_down_best_bid=next_down_best_bid,
    )


# --------------------------------------------------------- NastradamusSettings


def test_settings_rejects_window_end_before_start():
    with pytest.raises(ValueError, match="window_end must be after window_start"):
        _settings(window_start="04:00", window_end="03:00")


def test_settings_rejects_malformed_window():
    with pytest.raises(ValueError, match="MM:SS"):
        _settings(window_start="not-a-time")


def test_settings_rejects_entry_threshold_out_of_range():
    with pytest.raises(ValueError, match="entry_threshold"):
        _settings(entry_threshold=Decimal("1.5"))


def test_settings_rejects_non_positive_take_profit_offset():
    with pytest.raises(ValueError, match="take_profit_offset"):
        _settings(take_profit_offset=Decimal("0"))


def test_settings_rejects_non_positive_amount_usd():
    with pytest.raises(ValueError, match="amount_usd"):
        _settings(amount_usd=Decimal("-1"))


def test_settings_window_seconds_properties():
    settings = _settings(window_start="03:30", window_end="04:15")
    assert settings.window_start_seconds == 210
    assert settings.window_end_seconds == 255


# --------------------------------------------------------- evaluate()


def test_no_order_outside_peek_window():
    strategy = NastradamusStrategy(settings=_settings(window_start="03:00", window_end="04:00"))
    snapshot = _snapshot(elapsed_seconds=60, next_up_best_bid=Decimal("0.9"))

    result = strategy.evaluate(snapshot)

    assert not result.should_trade
    assert "peek window" in result.reason


def test_no_order_when_no_bids_available():
    strategy = NastradamusStrategy(settings=_settings())
    snapshot = _snapshot(elapsed_seconds=210, next_up_best_bid=None, next_down_best_bid=None)

    result = strategy.evaluate(snapshot)

    assert not result.should_trade


def test_no_order_when_highest_bid_below_threshold():
    strategy = NastradamusStrategy(settings=_settings(entry_threshold=Decimal("0.6")))
    snapshot = _snapshot(elapsed_seconds=210, next_up_best_bid=Decimal("0.55"))

    result = strategy.evaluate(snapshot)

    assert not result.should_trade
    assert "entry_threshold" in result.reason


def test_enters_up_when_up_bid_is_highest_and_above_threshold():
    strategy = NastradamusStrategy(
        settings=_settings(
            entry_threshold=Decimal("0.55"),
            take_profit_offset=Decimal("0.05"),
            stop_loss_offset=Decimal("0.04"),
            amount_usd=Decimal("7"),
        )
    )
    snapshot = _snapshot(
        elapsed_seconds=210, next_up_best_bid=Decimal("0.6"), next_down_best_bid=Decimal("0.3")
    )

    result = strategy.evaluate(snapshot)

    assert result.should_trade
    order = result.order
    assert order.outcome == Outcome.UP
    assert order.side == OrderSide.BUY
    assert order.token_id == "next-up-token"
    assert order.limit_price == Decimal("0.6")
    assert order.amount_usd == Decimal("7")
    assert order.time_in_force == TimeInForce.GTC
    assert order.bracket is not None
    assert order.bracket.take_profit.limit_price == Decimal("0.65")
    assert order.bracket.take_profit.side == OrderSide.SELL
    assert order.bracket.take_profit.outcome == Outcome.UP
    assert order.bracket.stop_loss.limit_price == Decimal("0.56")
    assert order.bracket.stop_loss.side == OrderSide.SELL


def test_enters_down_when_down_bid_is_highest():
    strategy = NastradamusStrategy(settings=_settings())
    snapshot = _snapshot(
        elapsed_seconds=210, next_up_best_bid=Decimal("0.2"), next_down_best_bid=Decimal("0.7")
    )

    result = strategy.evaluate(snapshot)

    assert result.should_trade
    assert result.order.outcome == Outcome.DOWN
    assert result.order.token_id == "next-down-token"
    assert result.order.limit_price == Decimal("0.7")


def test_ties_prefer_up():
    strategy = NastradamusStrategy(settings=_settings(entry_threshold=Decimal("0.5")))
    snapshot = _snapshot(
        elapsed_seconds=210, next_up_best_bid=Decimal("0.6"), next_down_best_bid=Decimal("0.6")
    )

    result = strategy.evaluate(snapshot)

    assert result.order.outcome == Outcome.UP


def test_no_order_when_stop_loss_would_go_non_positive():
    strategy = NastradamusStrategy(
        settings=_settings(entry_threshold=Decimal("0.1"), stop_loss_offset=Decimal("0.5"))
    )
    snapshot = _snapshot(elapsed_seconds=210, next_up_best_bid=Decimal("0.3"))

    result = strategy.evaluate(snapshot)

    assert not result.should_trade
    assert "stop_loss_offset" in result.reason


def test_only_down_bid_available_still_considered():
    strategy = NastradamusStrategy(settings=_settings())
    snapshot = _snapshot(elapsed_seconds=210, next_up_best_bid=None, next_down_best_bid=Decimal("0.8"))

    result = strategy.evaluate(snapshot)

    assert result.should_trade
    assert result.order.outcome == Outcome.DOWN
