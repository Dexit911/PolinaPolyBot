"""Circuit-breaker rules checked once before starting a new market session.

Different scope from trading/session_rules.py: session_rules gates
heartbeats *within* one already-running session and resets every window.
This gates whether bot/runner.py should start another session at all.

Two independent checks, kept as separate functions because they have
different scope in a multi-bot process (see trading/instances.py) sharing
one wallet:
    - check_wallet_rules(): reads the real, shared exchange balance
      (TradeExecutor.get_balance_usd()) -- global, checked once for every
      bot via trading/funds::BalanceService's cached balance, since it
      can't drift out of sync with reality the way a self-computed P&L
      tally could.
    - check_loss_limit(): a secondary signal computed from resolved market
      outcomes (trading/outcome_resolution.py) -- per-bot, since one bot's
      cold streak shouldn't stop every other bot in the roster. Uses that
      bot's own RiskState (persists across its own sessions only) and its
      own configured max_consecutive_losses.

update_risk_state_after_session() updates the consecutive-loss streak
after a session ends; it's what check_loss_limit() reads from next time.
"""

from dataclasses import dataclass
from decimal import Decimal

from bot.logging_setup import log_trade_event
from strategies.types import Outcome
from trading.risk_state import RiskState
from trading.session_state import SessionState


@dataclass(frozen=True, slots=True)
class RiskSettings:
    """Global wallet floor/ceiling, plus the default consecutive-loss
    limit newly added bots start with (each bot instance can then set its
    own -- see trading/instances.py::BotInstance.max_consecutive_losses).

    Set enabled=False to turn off the wallet-based checks. It does not
    affect any bot's own consecutive-loss limit -- that's controlled
    per-bot by max_consecutive_losses being None (off) or not. It also
    does not affect switch_to_paper_after_losses below, which has its own
    independent None-means-off switch.
    """

    enabled: bool

    # Stop starting new sessions once wallet balance drops to/below this.
    min_wallet_balance_usd: Decimal | None = None
    # Stop starting new sessions once wallet balance reaches/exceeds this.
    max_wallet_balance_usd: Decimal | None = None
    # Default for newly added bots -- see trading/instances.py::BotInstance.
    max_consecutive_losses: int | None = None
    # Optional, off by default. Once this many consecutive REAL-MONEY
    # trades lose in a row (across the whole process -- every bot shares
    # one wallet/executor), stop placing real orders and fall back to
    # paper trading for the rest of the run instead of continuing to risk
    # real money. Global rather than per-bot, since the switch it triggers
    # (trading/funds::LiveLossGuard, trading/execution.py::
    # SwitchableExecutor) swaps the one executor every bot shares -- unlike
    # max_consecutive_losses above, which only ever stops that one bot
    # from starting new sessions.
    switch_to_paper_after_losses: int | None = None

    def __post_init__(self) -> None:
        if self.min_wallet_balance_usd is not None and self.min_wallet_balance_usd < 0:
            raise ValueError("min_wallet_balance_usd must be 0 or greater")

        if self.max_wallet_balance_usd is not None and self.max_wallet_balance_usd < 0:
            raise ValueError("max_wallet_balance_usd must be 0 or greater")

        if (
            self.min_wallet_balance_usd is not None
            and self.max_wallet_balance_usd is not None
            and self.max_wallet_balance_usd <= self.min_wallet_balance_usd
        ):
            raise ValueError(
                "max_wallet_balance_usd must be greater than min_wallet_balance_usd"
            )

        if self.max_consecutive_losses is not None and self.max_consecutive_losses <= 0:
            raise ValueError("max_consecutive_losses must be greater than 0")

        if (
            self.switch_to_paper_after_losses is not None
            and self.switch_to_paper_after_losses <= 0
        ):
            raise ValueError("switch_to_paper_after_losses must be greater than 0")


@dataclass(frozen=True, slots=True)
class RiskRuleResult:
    allowed: bool
    reason: str


def check_wallet_rules(
    settings: RiskSettings,
    current_balance_usd: Decimal | None,
) -> RiskRuleResult:
    """Return whether the shared wallet's balance allows any bot to trade.

    current_balance_usd is the real wallet balance when available. A
    paper-trading executor has no real balance to check and returns None
    for it -- these rules simply don't apply in that mode.
    """
    if not settings.enabled:
        return RiskRuleResult(allowed=True, reason="Risk rules disabled")

    if current_balance_usd is None:
        return RiskRuleResult(allowed=True, reason="Risk rules allow trading")

    if (
        settings.min_wallet_balance_usd is not None
        and current_balance_usd <= settings.min_wallet_balance_usd
    ):
        return RiskRuleResult(
            allowed=False,
            reason=(
                f"Wallet balance ${current_balance_usd} reached the stop floor "
                f"${settings.min_wallet_balance_usd}"
            ),
        )

    if (
        settings.max_wallet_balance_usd is not None
        and current_balance_usd >= settings.max_wallet_balance_usd
    ):
        return RiskRuleResult(
            allowed=False,
            reason=(
                f"Wallet balance ${current_balance_usd} reached the profit target "
                f"${settings.max_wallet_balance_usd}"
            ),
        )

    return RiskRuleResult(allowed=True, reason="Risk rules allow trading")


def check_loss_limit(
    risk_state: RiskState,
    max_consecutive_losses: int | None,
) -> RiskRuleResult:
    """Return whether this bot's own consecutive-loss streak allows it to
    keep starting sessions. max_consecutive_losses=None turns this check
    off for the bot (RiskState still tracks the streak; nothing reads it).
    """
    if (
        max_consecutive_losses is not None
        and risk_state.consecutive_losses >= max_consecutive_losses
    ):
        return RiskRuleResult(
            allowed=False,
            reason=(
                f"{risk_state.consecutive_losses} consecutive losses reached the limit "
                f"{max_consecutive_losses}"
            ),
        )

    return RiskRuleResult(allowed=True, reason="Risk rules allow trading")


def update_risk_state_after_session(
    *,
    risk_state: RiskState,
    session_state: SessionState,
    resolved_outcome: Outcome | None,
) -> None:
    """Update the consecutive-loss streak from how a finished session resolved.

    resolved_outcome comes from trading/outcome_resolution.py, called once
    per session in bot/settlement.py::settle_session -- this is a no-op if
    no trade was placed this session, or the outcome couldn't be
    determined.
    """
    entry = session_state.any_entry
    if entry is None:
        return

    if resolved_outcome is None:
        return

    if resolved_outcome == entry.outcome:
        risk_state.record_win()
    else:
        risk_state.record_loss()

    log_trade_event(
        f"Session resolved {resolved_outcome.value.upper()} "
        f"(held {entry.outcome.value.upper()}); consecutive_losses={risk_state.consecutive_losses}",
        event="session_resolved",
        resolved_outcome=resolved_outcome.value,
        held_outcome=entry.outcome.value,
        consecutive_losses=risk_state.consecutive_losses,
    )
