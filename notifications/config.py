"""Telegram settings.

The actual values live in configs/telegram_config.py::
DEFAULT_TELEGRAM_SETTINGS -- same shape as trading/risk_rules.py::
RiskSettings vs configs/risk_config.py::DEFAULT_RISK_SETTINGS: the
dataclass lives with the feature it configures, the UI-editable instance
lives in configs/. `enabled` is the only field ui/tabs/risk_tab.py exposes
a checkbox for -- bot_token/chat_id are edited by hand directly in
configs/telegram_config.py, not through the UI (see that file's own
docstring for why: a Telegram bot token isn't the kind of thing worth a
text-entry round-trip through a Tk form).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TelegramSettings:
    enabled: bool
    bot_token: str
    chat_id: str


def resolve_telegram_settings(settings: TelegramSettings) -> TelegramSettings | None:
    """None (feature off, never an error) if disabled or incompletely
    configured -- callers (main.py) treat that as "don't start the
    notifier," the same "optional, off by default" contract this always
    had back when the values came from .env.
    """
    if not settings.enabled or not settings.bot_token or not settings.chat_id:
        return None
    return settings
