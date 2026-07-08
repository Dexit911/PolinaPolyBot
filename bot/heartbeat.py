

from dataclasses  import dataclass
@dataclass(frozen=True, slots=True)
class HeartbeatResult:
    reason: str
    should_stop_session: bool

class HeartbeatStatus(StrEnum):
    SKIPPED = "skipped"
    NO_TRADE = "no_trade"
    TRADE_SIGNAL = "trade_signal"
    STOP_SESSION = "stop_session"