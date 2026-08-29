"""The wallet manifest: which wallets ("profiles") exist and their own
money/risk settings, independent of the bot manifest (trading/
instances.py).

Easy idea:
    A Profile is one wallet: its own credentials (see auth/credentials.py,
    keyed by profile_id), its own signature type, its own hard per-order
    ceiling, its own wallet floor/ceiling + switch-to-paper limit
    (RiskSettings), and its own simulated paper bankroll seed
    (PortfolioBankSettings).

    Profiles are completely independent of BotInstance -- a bot is just a
    market/strategy, never pinned to one wallet. Every enabled profile
    participates in every enabled bot's trades; see bot/session/
    execute_signal.py for the fan-out and CLAUDE.md's "Multi-wallet"
    section for the full reasoning (no shared trading slot, no
    arbitration -- each wallet independently decides whether it can take
    a given trade).

This module never imports configs/profiles.py (the generated manifest
file) -- same layering rule trading/instances.py follows for configs/
instances.py: configs/ imports trading/, never the reverse. Callers
(main.py) import the manifest themselves and pass it in.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from trading.execution import TradeExecutor
from trading.funds import BalanceService, LiveLossGuard, PortfolioBank, PortfolioBankSettings
from trading.risk_rules import RiskSettings

# Deliberately no "-" (unlike trading/instances.py::BotInstance.bot_id) --
# a profile_id doubles as an env-var-name segment (auth/credentials.py's
# PROFILE_<ID>_PRIVATE_KEY etc.), where a hyphen is asking for trouble.
_PROFILE_ID_PATTERN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")

# See auth/clob_client.py's own docstring for what each value means.
_VALID_SIGNATURE_TYPES = frozenset({0, 1, 2, 3})

# What today's single-wallet TradingSettings.max_live_trade_usd defaulted
# to before that field moved onto Profile.max_trade_usd (per-wallet) --
# used only by default_profile_from_legacy_configs() below, since a
# pre-migration install's configs/trading_config.py may still carry the
# old field name/value that this synthesis can't read back from the
# (now-trimmed) TradingSettings type itself.
_LEGACY_MAX_TRADE_USD_DEFAULT = Decimal("10")


@dataclass(frozen=True, slots=True)
class Profile:
    """One configured wallet.

    max_trade_usd is this wallet's own hard per-order ceiling -- was
    trading/settings.py::TradingSettings.max_live_trade_usd before every
    wallet shared one value; now each wallet enforces its own (see
    trading/execution.py::LiveExecutor, constructed with this value per
    profile in main.py::build_executor). risk_settings/
    portfolio_bank_settings reuse today's types unchanged, just no longer
    process-wide singletons -- one instance per profile instead.
    """

    profile_id: str
    display_name: str
    enabled: bool
    signature_type: int
    max_trade_usd: Decimal
    risk_settings: RiskSettings
    portfolio_bank_settings: PortfolioBankSettings


@dataclass(frozen=True, slots=True)
class ProfileRuntime:
    """One wallet's constructed runtime objects -- built once per enabled
    profile by bot/supervisor.py::run_all_bots, then shared read-only by
    every bot task (every wallet applies to every bot -- see this
    module's own docstring). Threaded down through bot/runner.py ->
    bot/session/run.py -> bot/session/execute_signal.py, which is where
    the per-wallet fan-out actually happens: each wallet independently
    checks balance_service.check_global_risk() and, if allowed, executes
    through its own `executor` (which enforces profile.max_trade_usd
    itself), crediting its own `bank`/`live_loss_guard`.

    Deliberately has no arbiter/trading-slot field -- there's no shared
    exclusivity between wallets or bots anymore (see CLAUDE.md's
    "Multi-wallet" section for why that's safe to drop).
    """

    profile: Profile
    executor: TradeExecutor
    balance_service: BalanceService
    bank: PortfolioBank
    live_loss_guard: LiveLossGuard


def validate_profiles(profiles: Sequence[Profile]) -> None:
    """Raise ValueError/TypeError on any manifest that isn't safe to run.

    Called both by configs/profiles.py at import time (so a hand-edited
    manifest fails loudly, in whichever process imports it first) and by
    tests exercising this directly.
    """
    profile_ids = [profile.profile_id for profile in profiles]
    _reject_duplicates(profile_ids)

    for profile in profiles:
        if not profile.profile_id or any(
            ch not in _PROFILE_ID_PATTERN_CHARS for ch in profile.profile_id
        ):
            raise ValueError(
                f"Invalid profile_id {profile.profile_id!r} -- must be non-empty and contain "
                "only lowercase letters, digits, or '_' (it's used as an env-var-name segment "
                "and in file/log tags)"
            )

        if profile.signature_type not in _VALID_SIGNATURE_TYPES:
            available = ", ".join(str(value) for value in sorted(_VALID_SIGNATURE_TYPES))
            raise ValueError(
                f"Profile {profile.profile_id!r}: invalid signature_type "
                f"{profile.signature_type!r}. Must be one of: {available}"
            )

        if profile.max_trade_usd <= 0:
            raise ValueError(
                f"Profile {profile.profile_id!r}: max_trade_usd must be greater than 0"
            )


def _reject_duplicates(values: Sequence[str]) -> None:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    if duplicates:
        raise ValueError(f"Duplicate profile_id: {', '.join(sorted(duplicates))}")


def enabled_profiles(profiles: Sequence[Profile]) -> list[Profile]:
    """Just the wallets currently switched on, in manifest order --
    disabling a wallet removes it from the fan-out bot/supervisor.py
    actually runs without touching its saved settings/credentials.
    """
    return [profile for profile in profiles if profile.enabled]


def get_profile(profiles: Sequence[Profile], profile_id: str) -> Profile:
    for profile in profiles:
        if profile.profile_id == profile_id:
            return profile
    raise ValueError(f"Unknown profile_id {profile_id!r}")


def default_profile_from_legacy_configs(*, profile_id: str = "main") -> Profile:
    """Synthesize a single Profile from today's single-wallet DEFAULT_*
    config singletons -- what main.py/ui/profiles_store.py fall back to
    when configs/profiles.py hasn't been created yet (a pre-migration
    install). Mirrors trading/instances.py::default_instance_from_legacy_
    configs so both the bot manifest and the wallet manifest degrade the
    same way for an install that predates either.
    """
    from auth.clob_client import DEFAULT_SIGNATURE_TYPE
    from configs.portfolio_bank_config import DEFAULT_PORTFOLIO_BANK_SETTINGS
    from configs.risk_config import DEFAULT_RISK_SETTINGS

    return Profile(
        profile_id=profile_id,
        display_name="Main",
        enabled=True,
        signature_type=DEFAULT_SIGNATURE_TYPE,
        max_trade_usd=_LEGACY_MAX_TRADE_USD_DEFAULT,
        risk_settings=DEFAULT_RISK_SETTINGS,
        portfolio_bank_settings=DEFAULT_PORTFOLIO_BANK_SETTINGS,
    )
