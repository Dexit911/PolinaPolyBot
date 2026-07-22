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
        the shared trading slot (see trading/funds::TradingSlotArbiter)
        across session boundaries -- e.g. a martingale recovery that isn't
        done until it wins or gives up. bot/runner.py checks this right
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
        MARKET_HISTORY in required_live_feeds; bot/session/run.py's
        per-window refresh reads this instead of assuming a fixed buffer
        size, so the amount of history handed to market.market_history
        always matches what the active strategy's own settings actually
        need. The one-time startup seed (trading/outcome_catalog/
        backfill.py::backfill_outcome_catalog) does not -- it always seeds
        a fixed count, independent of any one strategy's depth.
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
        strategy actually held (bot/session/execute_signal.py's
        session_state.entry.outcome, or trading/trade_history.py's
        SessionRecord.outcome_held for a delayed call) -- lets a strategy
        know which side to keep betting during e.g. a martingale recovery
        run, without having to separately remember its own last bet.

        Returns an optional short human-readable note describing what
        changed (e.g. "last bet lost, doubling") -- callers log it via
        bot/logging_setup.py::log_trade_event if not None, same as
        evaluate()'s StrategyResult.reason, so strategies stay pure
        decision logic and never do their own logging. None means nothing
        worth reporting (the default no-op, or e.g. still awaiting a
        result that's already visible via evaluate()'s own reason).

        Called from bot/settlement.py::settle_session (immediately,
        possibly with won=None) and from trading/pending_resolution.py
        (later, once Gamma actually confirms it), generically, for
        whichever strategy is running -- it never needs to know which
        strategy that is.
        """
        return None

    def on_order_result(self, *, submitted: bool, slot_denied: bool = False) -> None:
        """Called once per order evaluate() actually proposed (i.e. only
        when StrategyResult.order was not None), right after
        bot/session/execute_signal.py finished trying to act on it.
        submitted=True only when the executor confirms the order actually
        went through; False for every other reason it didn't -- a
        slippage guard blocking it, the shared trading slot being denied,
        or the executor itself rejecting it (see trading/execution.py::
        ExecutionResult.success). slot_denied is True only for the
        shared-trading-slot-denied case (trading/funds::TradingSlotArbiter
        .try_claim returning granted=False) -- always False when submitted
        is True. It can only ever fire for a decision that has never held
        the slot (once granted, the arbiter treats every later claim from
        the same bot_id as "already holding", never denied), so it's a
        reliable signal that this decision made zero progress, not a
        genuine in-flight retry.

        Default no-op -- most strategies (e.g. PolinaStrategy) place at
        most one trade per session with no cross-session memory of it, so
        a missed entry this session is simply not retried; there's
        nothing to distinguish "decided to bet" from "the bet actually
        happened."

        Only override this if the strategy must not treat "decided to
        bet" as "the bet happened" -- e.g. CandleStreakStrategy, which
        would otherwise start reading a future window's outcome as
        confirming or denying a bet that was never placed. It also uses
        plain submitted=False (slot_denied=False) to keep retrying the
        same decision on the very next heartbeat instead of waiting for
        the next session, since a missed real-money entry can't just be
        silently dropped -- but treats slot_denied=True differently (see
        CandleStreakStrategy.on_order_result), since indefinitely holding
        a decision hostage to another bot's cycle is a queue, not a retry.
        """
        return None
