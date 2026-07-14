"""Tests for bot/heartbeat.py::strategy_requires_boundary_prep.

This is the switch that decides whether a session must wait for a clean
window boundary (and capture its anchor price live via RTDS) instead of
dropping into whatever's already active -- driven entirely by which
LiveFeed a strategy declares, not by a strategy's name or type. No
network, no waiting -- just checking the declared-feeds logic itself.

PolinaStrategy no longer declares LiveFeed.MARKET_HISTORY (that was only
ever a placeholder for "a future history-reading strategy" before one
existed) -- CandleStreakStrategy is that strategy now, and is the one
that actually needs this.
"""

from decimal import Decimal

from bot.heartbeat import strategy_requires_boundary_prep
from market.live_feeds import LiveFeed
from strategies.base import BaseStrategy
from strategies.candle_streak import CandleStreakSettings, CandleStreakStrategy
from strategies.polina import PolinaSettings, PolinaStrategy
from strategies.result import StrategyResult
from trading.funds import PortfolioBank


class _BareStrategy(BaseStrategy):
    """A strategy that only ever asks for the live current price -- no
    history, so it should never require waiting for a clean boundary.
    """

    key = "bare"
    display_name = "Bare"
    required_live_feeds = frozenset({LiveFeed.CURRENT_PRICE})

    def evaluate(self, market):
        return StrategyResult(reason="never trades", order=None)


def _make_polina() -> PolinaStrategy:
    settings = PolinaSettings(
        threshold_up=Decimal("30"),
        threshold_down=Decimal("30"),
        min_stake_value=Decimal("0.1"),
        max_stake_value=Decimal("0.9"),
        trade_amount_usd=Decimal("10"),
        buy_slippage=Decimal("0.05"),
        price_difference_slippage=Decimal("1"),
    )
    return PolinaStrategy(settings=settings)


def _make_candle_streak(tmp_path) -> CandleStreakStrategy:
    settings = CandleStreakSettings(
        streak_length=3,
        bet_percent=Decimal("0.05"),
        max_doublings=3,
        buy_slippage=Decimal("0.05"),
    )
    return CandleStreakStrategy(
        settings=settings,
        bank=PortfolioBank(Decimal("100")),
        state_path=tmp_path / "state.json",
    )


def test_polina_does_not_require_boundary_prep():
    """PolinaStrategy's own evaluate() never reads market_history, and it
    no longer declares LiveFeed.MARKET_HISTORY -- it's free to join a
    session already in progress on timeframes that allow it.
    """
    assert strategy_requires_boundary_prep(_make_polina()) is False


def test_bare_strategy_without_market_history_does_not_require_prep():
    assert strategy_requires_boundary_prep(_BareStrategy()) is False


def test_candle_streak_requires_boundary_prep(tmp_path):
    """CandleStreakStrategy declares LiveFeed.MARKET_HISTORY and actually
    reads it for every decision -- see market/live_feeds.py::
    FEEDS_REQUIRING_BOUNDARY_PREP.
    """
    assert strategy_requires_boundary_prep(_make_candle_streak(tmp_path)) is True


def test_works_with_the_class_itself_not_just_an_instance():
    """ui/tabs/run_tab.py-style callers may pass a strategy class itself,
    not an instance (no settings needed just to show read-only info) --
    required_live_feeds is a class attribute, so this must resolve the
    same way either way.
    """
    assert strategy_requires_boundary_prep(CandleStreakStrategy) is True
    assert strategy_requires_boundary_prep(PolinaStrategy) is False
