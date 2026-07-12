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