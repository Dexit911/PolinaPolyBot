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

class TimeInForce(StrEnum):
    FOK = "fok"
    GTC = "gtc"