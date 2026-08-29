"""Risk tab: edits configs/trading_config.py::DEFAULT_TRADING_SETTINGS and
configs/telegram_config.py::DEFAULT_TELEGRAM_SETTINGS.

What used to live here -- the wallet-balance floor/ceiling, the hard
per-order ceiling, the switch-to-paper-after-losses limit, and the
starting paper balance -- is now per-wallet (see trading/profiles.py::
Profile, edited from the Wallets tab, ui/tabs/wallets_tab.py) instead of
one process-wide setting. What's left here is genuinely global:
max_trades_per_session (a per-session trade-count cap, not wallet/money
related) and the Telegram notifications toggle.

Deliberately does NOT expose TelegramSettings.bot_token/chat_id -- only
`enabled` is a checkbox here; the token/chat id are edited by hand in
configs/telegram_config.py (see that file's own docstring for why).
Preserved unchanged on Save.
"""

from __future__ import annotations

import importlib
import tkinter as tk
from datetime import datetime
from decimal import InvalidOperation
from tkinter import ttk

import configs.telegram_config as telegram_config_module
import configs.trading_config as trading_config_module
from notifications.config import TelegramSettings
from trading.settings import TradingSettings
from ui.config_writer import (
    TELEGRAM_CONFIG_PATH,
    TRADING_CONFIG_PATH,
    render_telegram_config,
    render_trading_config,
    write_config_file,
)
from ui.i18n import t
from ui.tabs._widgets import StatusLabel, labeled_entry, parse_int


class RiskTab(ttk.Frame):
    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(parent, padding=12)
        self._telegram_enabled_var = tk.BooleanVar(value=True)
        # bot_token/chat_id are not editable here (see ui/config_writer.py::
        # render_telegram_config's own docstring) -- loaded on reload(),
        # preserved unchanged on save.
        self._current_telegram_bot_token = ""
        self._current_telegram_chat_id = ""
        self._build()
        self.reload()

    def _build(self) -> None:
        trading_limits = ttk.LabelFrame(self, text=t("Trading limits"))
        trading_limits.grid(row=0, column=0, columnspan=2, sticky="w", pady=(3, 4))
        self._max_trades_per_session = labeled_entry(
            trading_limits, 0, t("Max trades per session")
        )

        telegram = ttk.LabelFrame(self, text=t("Telegram notifications"))
        telegram.grid(row=1, column=0, columnspan=2, sticky="w", pady=(10, 4))
        ttk.Checkbutton(
            telegram, text=t("Send Telegram notifications"), variable=self._telegram_enabled_var
        ).grid(row=0, column=0, sticky="w", padx=6, pady=3)

        ttk.Button(self, text=t("Save"), command=self._on_save).grid(
            row=2, column=0, sticky="w", padx=6, pady=(10, 3)
        )
        ttk.Button(self, text=t("Reload from file"), command=self.reload).grid(
            row=2, column=1, sticky="w", padx=6, pady=(10, 3)
        )
        self._status = StatusLabel(self, row=3)

    def reload(self) -> None:
        try:
            importlib.reload(trading_config_module)
            trading_settings = trading_config_module.DEFAULT_TRADING_SETTINGS
        except Exception as exc:
            self._status.show_error(
                t("Could not load configs/trading_config.py: {exc}", exc=exc)
            )
            return

        self._max_trades_per_session.delete(0, "end")
        self._max_trades_per_session.insert(0, str(trading_settings.max_trades_per_session))

        try:
            importlib.reload(telegram_config_module)
            telegram_settings = telegram_config_module.DEFAULT_TELEGRAM_SETTINGS
        except Exception as exc:
            self._status.show_error(
                t("Could not load configs/telegram_config.py: {exc}", exc=exc)
            )
            return

        self._telegram_enabled_var.set(telegram_settings.enabled)
        self._current_telegram_bot_token = telegram_settings.bot_token
        self._current_telegram_chat_id = telegram_settings.chat_id

        self._status.clear()

    def _on_save(self) -> None:
        try:
            trading_settings = TradingSettings(
                max_trades_per_session=parse_int(
                    self._max_trades_per_session.get(), t("Max trades per session")
                ),
            )
            telegram_settings = TelegramSettings(
                enabled=self._telegram_enabled_var.get(),
                bot_token=self._current_telegram_bot_token,
                chat_id=self._current_telegram_chat_id,
            )
        except (InvalidOperation, ValueError, TypeError) as exc:
            self._status.show_error(str(exc))
            return

        try:
            write_config_file(TRADING_CONFIG_PATH, render_trading_config(trading_settings))
            write_config_file(TELEGRAM_CONFIG_PATH, render_telegram_config(telegram_settings))
        except OSError as exc:
            self._status.show_error(t("Could not write file: {exc}", exc=exc))
            return

        self._status.show_success(t("Saved {time}", time=f"{datetime.now():%H:%M:%S}"))
