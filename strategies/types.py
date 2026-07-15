from enum import StrEnum

class Decision(StrEnum):
    TRADE = "trade"
    NO_TRADE = "no_trade"

class OrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"

class Outcome(StrEnum):
    UP = "up"
    DOWN = "down"
    # A window whose real outcome couldn't be computed -- e.g. a gap in
    # our own anchor captures (see trading/outcome_catalog/catalog.py).
    # Only ever produced there; never a real bet result.
    NONE = "none"

class TimeInForce(StrEnum):
    FOK = "fok"
    GTC = "gtc"

class BetSizingMode(StrEnum):
    # A fresh cycle's first bet is bet_percent of the shared PortfolioBank's
    # current balance -- see strategies/candle_streak.py::
    # CandleStreakSettings.bet_percent.
    PERCENT_OF_BANK = "percent_of_bank"
    # A fresh cycle's first bet is always fixed_bet_amount, independent of
    # the shared bank's balance -- see strategies/candle_streak.py::
    # CandleStreakSettings.fixed_bet_amount.
    FIXED = "fixed"