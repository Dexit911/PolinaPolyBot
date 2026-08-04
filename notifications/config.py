"""Telegram settings, loaded from .env -- same file/mechanism auth/
credentials.py uses for exchange API creds, but optional rather than
required: a missing/incomplete .env just means notifications stay off,
never a startup failure (unlike load_credentials(), which is only called
for --live and must fail fast on bad creds).
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class TelegramSettings:
    bot_token: str
    chat_id: str


def load_telegram_settings(env_path: str | Path = ".env") -> TelegramSettings | None:
    """None if .env is missing or doesn't set both TELEGRAM_BOT_TOKEN and
    TELEGRAM_CHAT_ID -- callers treat that as "feature off", not an error.

    Loads .env itself (like auth/credentials.py does) rather than assuming
    it's already loaded -- paper-mode runs never call load_credentials(),
    so .env may not have been read into the process yet.
    """
    path = Path(env_path)
    if path.exists():
        load_dotenv(dotenv_path=path, override=True)

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not bot_token or not chat_id:
        return None

    return TelegramSettings(bot_token=bot_token, chat_id=chat_id)
