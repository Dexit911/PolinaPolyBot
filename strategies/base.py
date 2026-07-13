from abc import ABC, abstractmethod
from decimal import Decimal

from market.live_feeds import LiveFeed
from market.state import MarketSnapshot
from strategies.result import StrategyResult
from strategies.types import Outcome


class BaseStrategy(ABC):
    key: str
    display_name: str
    required_live_feeds: frozenset[LiveFeed]

    @property
    def has_open_trade_cycle(self) -> bool:
        """True while this strategy is mid-cycle and must keep holding
        the shared trading slot (see trading/funds.py::TradingSlotArbiter)
        across session boundaries -- e.g. a martingale recovery that isn't
        done until it wins or gives up. bot/loop.py checks this right
        after a session resolves: if False, the slot is released for the
        next bot in priority order; if True, this bot keeps it into the
        next session.

        Default False -- most strategies (e.g. PolinaStrategy) place at
        most one trade per session with no cross-session recovery, so the
        slot is held only from that trade's fill to its own resolution.
        Same declarative, open-to-every-strategy shape as required_
        live_feeds: a strategy that needs different slot-holding behavior
        overrides this rather than the loop special-casing it by name.
        """
        return False

    @property
    def required_history_depth(self) -> int:
        """How many resolved past outcomes (market.market_history) this
        strategy needs. 0 by default -- most strategies never read history
        at all. Only meaningful for strategies that declare LiveFeed.
        MARKET_HISTORY in required_live_feeds; bot/loop.py's startup seed
        and bot/session.py's per-window refresh both read this instead of
        assuming a fixed buffer size, so the amount of history kept around
        always matches what the active strategy's own settings actually
        need.
        """
        return 0

    @abstractmethod
    def evaluate(self, market: MarketSnapshot) -> StrategyResult:
        ...

    def on_session_resolved(
        self,
        *,
        traded: bool,
        won: bool | None,
        amount_usd: Decimal | None,
        profit_usd: Decimal | None,
        outcome: Outcome | None,
    ) -> str | None:
        """Called once per finished session, after the real outcome is known.

        Default no-op -- evaluate() is a pure function of the snapshot for
        most strategies (e.g. PolinaStrategy), so there's nothing to update.
        Only override this if the strategy carries its own cross-session
        state that reacts to its own win/loss (e.g. a martingale-style bet
        sizer). traded=False means this strategy placed no entry this
        session -- won/amount_usd/profit_usd/outcome are None in that case,
        and also whenever the outcome couldn't be resolved yet (won is
        None, but traded is still True) -- see trading/pending_
        resolution.py, which calls this a second time, once the real result
        finally lands, for exactly that case. outcome is which side this
        strategy actually held (bot/loop.py's session_state.entry.outcome,
        or trading/trade_history.py's SessionRecord.outcome_held for a
        delayed call) -- lets a strategy know which side to keep betting
        during e.g. a martingale recovery run, without having to separately
        remember its own last bet.

        Returns an optional short human-readable note describing what
        changed (e.g. "last bet lost, doubling") -- callers log it via
        bot/logging_setup.py::log_trade_event if not None, same as
        evaluate()'s StrategyResult.reason, so strategies stay pure
        decision logic and never do their own logging. None means nothing
        worth reporting (the default no-op, or e.g. still awaiting a
        result that's already visible via evaluate()'s own reason).

        Called from bot/loop.py (immediately, possibly with won=None) and
        from trading/pending_resolution.py (later, once Gamma actually
        confirms it), generically, for whichever strategy is running -- it
        never needs to know which strategy that is.
        """
        return None
