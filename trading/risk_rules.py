"""Circuit-breaker rules checked once before starting a new market session.

Different scope from trading/session_rules.py: session_rules gates
heartbeats *within* one already-running session and resets every window.
This gates whether bot/loop.py should start another session at all, using
RiskState, which persists across the whole run.

Two things happen here:
    - check_risk_rules(): the actual gate, checked once per loop iteration.
    - update_risk_state_after_session(): after a session ends, use the
      already-resolved outcome (trading/outcome_resolution.py -- the one
      place that decides who actually won, shared with trade_history) to
      update the consecutive-loss streak. The wallet-balance side of check_risk_rules
      is independent of this: it reads the real balance directly, which is
      why it's the overriding rule.
"""

from dataclasses import dataclass
from decimal import Decimal

from bot.logging_setup import log_trade_event
from strategies.types import Outcome
from trading.risk_state import RiskState
from trading.session_state import SessionState


@dataclass(frozen=True, slots=True)
class RiskSettings:
    """Two independent stop conditions.

    - Wallet balance floor/ceiling -- the overriding rule. Reads the real
      exchange balance (TradeExecutor.get_balance_usd()), so it can't drift
      out of sync with reality the way a self-computed P&L tally could.
    - Consecutive losses -- a secondary signal computed from resolved
      market outcomes (trading/outcome_resolution.py), updated at session
      end.

    Set enabled=False to turn the whole risk-rule layer off, same pattern
    as ScheduleConfig.
    """

    enabled: bool

    # Stop starting new sessions once wallet balance drops to/below this.
    min_wallet_balance_usd: Decimal | None = None
    # Stop starting new sessions once wallet balance reaches/exceeds this.
    max_wallet_balance_usd: Decimal | None = None
    # Stop starting new sessions after this many resolved losses in a row.
    max_consecutive_losses: int | None = None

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


@dataclass(frozen=True, slots=True)
class RiskRuleResult:
    allowed: bool
    reason: str


def check_risk_rules(
    *,
    risk_state: RiskState,
    settings: RiskSettings,
    current_balance_usd: Decimal | None,
) -> RiskRuleResult:
    """Return whether the loop may start another session right now.

    current_balance_usd is the real wallet balance when available. A
    paper-trading executor has no real balance to check and returns None
    for it -- the wallet-based rules simply don't apply in that mode.
    """
    if not settings.enabled:
        return RiskRuleResult(allowed=True, reason="Risk rules disabled")

    if current_balance_usd is not None:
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

    if (
        settings.max_consecutive_losses is not None
        and risk_state.consecutive_losses >= settings.max_consecutive_losses
    ):
        return RiskRuleResult(
            allowed=False,
            reason=(
                f"{risk_state.consecutive_losses} consecutive losses reached the limit "
                f"{settings.max_consecutive_losses}"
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
    per session in bot/loop.py -- this is a no-op if no trade was placed
    this session, or the outcome couldn't be determined.
    """
    entry = session_state.entry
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
