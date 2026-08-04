"""Risk tab: edits configs/risk_config.py::DEFAULT_RISK_SETTINGS,
configs/trading_config.py::DEFAULT_TRADING_SETTINGS, configs/
portfolio_bank_config.py::DEFAULT_PORTFOLIO_BANK_SETTINGS, and configs/
telegram_config.py::DEFAULT_TELEGRAM_SETTINGS.

Four separate settings objects on one tab, on purpose -- RiskSettings
(the wallet-balance circuit breaker), TradingSettings (per-trade/per-
session caps), PortfolioBankSettings (the shared bankroll bet sizing
draws from, trading/funds::PortfolioBank), and TelegramSettings
(notifications/, fittingly here since its two events -- a trade's
win/loss and the paper-mode trip -- are both risk-adjacent) are different
concerns with different backend homes; grouping them here is just a UI
convenience, not a merge of the types. Save writes all four files; each
has its own independent Save-writer call.

Deliberately does NOT expose RiskSettings.max_consecutive_losses -- that
field only ever fed trading/instances.py::default_instance_from_legacy_
configs() as a fallback default for a single-bot CLI/pre-migration run,
which made it look like a real, global "consecutive losses" control when
every bot actually sets its own in its own Settings tab (ui/tabs/
bot_tabs.py::BotSettingsTab) and this field never affected any of them.
Whatever value is already on disk (fine, since this only exists for the
legacy fallback) is preserved unchanged on Save rather than exposed here.

Likewise does NOT expose TelegramSettings.bot_token/chat_id -- only
`enabled` is a checkbox here; the token/chat id are edited by hand in
configs/telegram_config.py (see that file's own docstring for why).
Preserved unchanged on Save the same way max_consecutive_losses is.
"""

from __future__ import annotations

import importlib
import tkinter as tk
from datetime import datetime
from decimal import InvalidOperation
from tkinter import ttk

import configs.portfolio_bank_config as portfolio_bank_config_module
import configs.risk_config as risk_config_module
import configs.telegram_config as telegram_config_module
import configs.trading_config as trading_config_module
from notifications.config import TelegramSettings
from trading.funds import PortfolioBankSettings
from trading.risk_rules import RiskSettings
from trading.settings import TradingSettings
from ui.config_writer import (
    PORTFOLIO_BANK_CONFIG_PATH,
    RISK_CONFIG_PATH,
    TELEGRAM_CONFIG_PATH,
    TRADING_CONFIG_PATH,
    render_portfolio_bank_config,
    render_risk_config,
    render_telegram_config,
    render_trading_config,
    write_config_file,
)
from ui.i18n import t
from ui.tabs._widgets import (
    StatusLabel,
    decimal_to_entry_text,
    labeled_entry,
    parse_decimal,
    parse_int,
    parse_optional_decimal,
    parse_optional_int,
)


class RiskTab(ttk.Frame):
    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(parent, padding=12)
        self._enabled_var = tk.BooleanVar(value=True)
        self._current_max_consecutive_losses: int | None = None
        self._telegram_enabled_var = tk.BooleanVar(value=True)
        # bot_token/chat_id are not editable here (see ui/config_writer.py::
        # render_telegram_config's own docstring) -- loaded on reload(),
        # preserved unchanged on save, same pattern as
        # _current_max_consecutive_losses above.
        self._current_telegram_bot_token = ""
        self._current_telegram_chat_id = ""
        self._build()
        self.reload()

    def _build(self) -> None:
        ttk.Checkbutton(self, text=t("Enabled"), variable=self._enabled_var).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=6, pady=(3, 8)
        )

        self._min_balance = labeled_entry(self, 1, t("Min wallet balance (USD, blank = off)"))
        self._max_balance = labeled_entry(self, 2, t("Max wallet balance (USD, blank = off)"))
        self._switch_to_paper_after_losses = labeled_entry(
            self,
            3,
            t("Switch to paper after N real-money losses in a row (blank = off)"),
        )

        trading_limits = ttk.LabelFrame(self, text=t("Trading limits"))
        trading_limits.grid(row=4, column=0, columnspan=2, sticky="w", pady=(10, 4))
        self._max_trades_per_session = labeled_entry(
            trading_limits, 0, t("Max trades per session")
        )
        self._max_live_trade_usd = labeled_entry(trading_limits, 1, t("Max live trade (USD)"))

        portfolio_bank = ttk.LabelFrame(self, text=t("Portfolio bank"))
        portfolio_bank.grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 4))
        self._bank_starting_balance = labeled_entry(
            portfolio_bank, 0, t("Starting balance (USD)")
        )

        telegram = ttk.LabelFrame(self, text=t("Telegram notifications"))
        telegram.grid(row=6, column=0, columnspan=2, sticky="w", pady=(10, 4))
        ttk.Checkbutton(
            telegram, text=t("Send Telegram notifications"), variable=self._telegram_enabled_var
        ).grid(row=0, column=0, sticky="w", padx=6, pady=3)

        ttk.Button(self, text=t("Save"), command=self._on_save).grid(
            row=7, column=0, sticky="w", padx=6, pady=(10, 3)
        )
        ttk.Button(self, text=t("Reload from file"), command=self.reload).grid(
            row=7, column=1, sticky="w", padx=6, pady=(10, 3)
        )
        self._status = StatusLabel(self, row=8)

    def reload(self) -> None:
        try:
            importlib.reload(risk_config_module)
            settings = risk_config_module.DEFAULT_RISK_SETTINGS
        except Exception as exc:
            self._status.show_error(t("Could not load configs/risk_config.py: {exc}", exc=exc))
            return

        self._enabled_var.set(settings.enabled)
        self._min_balance.delete(0, "end")
        self._min_balance.insert(0, decimal_to_entry_text(settings.min_wallet_balance_usd))
        self._max_balance.delete(0, "end")
        self._max_balance.insert(0, decimal_to_entry_text(settings.max_wallet_balance_usd))
        self._switch_to_paper_after_losses.delete(0, "end")
        if settings.switch_to_paper_after_losses is not None:
            self._switch_to_paper_after_losses.insert(
                0, str(settings.switch_to_paper_after_losses)
            )
        self._current_max_consecutive_losses = settings.max_consecutive_losses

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
        self._max_live_trade_usd.delete(0, "end")
        self._max_live_trade_usd.insert(
            0, decimal_to_entry_text(trading_settings.max_live_trade_usd)
        )

        try:
            importlib.reload(portfolio_bank_config_module)
            bank_settings = portfolio_bank_config_module.DEFAULT_PORTFOLIO_BANK_SETTINGS
        except Exception as exc:
            self._status.show_error(
                t("Could not load configs/portfolio_bank_config.py: {exc}", exc=exc)
            )
            return

        self._bank_starting_balance.delete(0, "end")
        self._bank_starting_balance.insert(
            0, decimal_to_entry_text(bank_settings.starting_balance_usd)
        )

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
            settings = RiskSettings(
                enabled=self._enabled_var.get(),
                min_wallet_balance_usd=parse_optional_decimal(
                    self._min_balance.get(), t("Min wallet balance")
                ),
                max_wallet_balance_usd=parse_optional_decimal(
                    self._max_balance.get(), t("Max wallet balance")
                ),
                max_consecutive_losses=self._current_max_consecutive_losses,
                switch_to_paper_after_losses=parse_optional_int(
                    self._switch_to_paper_after_losses.get(),
                    t("Switch to paper after N losses"),
                ),
            )
            trading_settings = TradingSettings(
                max_trades_per_session=parse_int(
                    self._max_trades_per_session.get(), t("Max trades per session")
                ),
                max_live_trade_usd=parse_decimal(
                    self._max_live_trade_usd.get(), t("Max live trade (USD)")
                ),
            )
            bank_settings = PortfolioBankSettings(
                starting_balance_usd=parse_decimal(
                    self._bank_starting_balance.get(), t("Starting balance (USD)")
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
            write_config_file(RISK_CONFIG_PATH, render_risk_config(settings))
            write_config_file(TRADING_CONFIG_PATH, render_trading_config(trading_settings))
            write_config_file(
                PORTFOLIO_BANK_CONFIG_PATH, render_portfolio_bank_config(bank_settings)
            )
            write_config_file(TELEGRAM_CONFIG_PATH, render_telegram_config(telegram_settings))
        except OSError as exc:
            self._status.show_error(t("Could not write file: {exc}", exc=exc))
            return

        self._status.show_success(t("Saved {time}", time=f"{datetime.now():%H:%M:%S}"))
