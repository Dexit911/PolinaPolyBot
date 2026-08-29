"""Wallets tab: the flat wallet manifest (trading/profiles.py), each with
its own credentials and risk limits.

Same shape as ui/tabs/roster.py's bot list -- a Treeview on the left
(Add/Remove, double-click to toggle enabled) plus an edit panel on the
right for whichever wallet is selected. Unlike bots, wallets are not
nested under anything and don't belong to any one bot -- every enabled
wallet here applies to every bot's trades (see bot/session/
execute_signal.py's fan-out), so this tab is fully independent of
ui/tabs/roster.py.

The edit panel combines a wallet's risk fields (what used to live on the
GLOBAL Risk tab: wallet floor/ceiling, max trade size, starting paper
balance, switch-to-paper-after-losses) with its credentials (ui/tabs/
credentials_tab.py::CredentialsTab, reused as an embedded widget
parameterized by profile_id) -- one wallet's money limits and its wallet
key are the same concern, edited together.
"""

from __future__ import annotations

import tkinter as tk
from decimal import InvalidOperation
from tkinter import messagebox, ttk

from auth.clob_client import DEFAULT_SIGNATURE_TYPE
from trading.funds import PortfolioBankSettings
from trading.profiles import Profile, validate_profiles
from trading.risk_rules import RiskSettings
from ui import profiles_store
from ui.i18n import t
from ui.tabs._widgets import (
    StatusLabel,
    decimal_to_entry_text,
    labeled_entry,
    parse_decimal,
    parse_optional_decimal,
    parse_optional_int,
)
from ui.tabs.credentials_tab import CredentialsTab

_DEFAULT_MAX_TRADE_USD = "10"
_DEFAULT_STARTING_BALANCE_USD = "50"


class _AddWalletDialog(tk.Toplevel):
    def __init__(self, parent: tk.Widget, *, existing_profile_ids: set[str]) -> None:
        super().__init__(parent)
        self.title(t("Add wallet"))
        self.result: Profile | None = None
        self.transient(parent)
        self.grab_set()
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self._existing_profile_ids = existing_profile_ids
        self._build()

    def _build(self) -> None:
        pad = {"padx": 6, "pady": 4}

        ttk.Label(self, text=t("Wallet id (a-z, 0-9, _)")).grid(row=0, column=0, sticky="w", **pad)
        self._profile_id_entry = ttk.Entry(self, width=24)
        self._profile_id_entry.grid(row=0, column=1, sticky="w", **pad)

        ttk.Label(self, text=t("Display name")).grid(row=1, column=0, sticky="w", **pad)
        self._display_name_entry = ttk.Entry(self, width=24)
        self._display_name_entry.grid(row=1, column=1, sticky="w", **pad)

        self._error = ttk.Label(self, foreground="#c0392b", text="")
        self._error.grid(row=2, column=0, columnspan=2, sticky="w", **pad)

        button_row = ttk.Frame(self)
        button_row.grid(row=3, column=0, columnspan=2, sticky="e", **pad)
        ttk.Button(button_row, text=t("Cancel"), command=self.destroy).pack(side="right", padx=4)
        ttk.Button(button_row, text=t("Add"), command=self._on_add).pack(side="right", padx=4)

    def _on_add(self) -> None:
        profile_id = self._profile_id_entry.get().strip().lower()
        display_name = self._display_name_entry.get().strip() or profile_id
        if not profile_id:
            self._error.configure(text=t("Wallet id is required."))
            return
        if profile_id in self._existing_profile_ids:
            self._error.configure(text=t("Wallet id {id!r} is already in use.", id=profile_id))
            return

        profile = Profile(
            profile_id=profile_id,
            display_name=display_name,
            enabled=True,
            signature_type=DEFAULT_SIGNATURE_TYPE,
            max_trade_usd=parse_decimal(_DEFAULT_MAX_TRADE_USD, "max_trade_usd"),
            risk_settings=RiskSettings(
                enabled=True,
                min_wallet_balance_usd=None,
                max_wallet_balance_usd=None,
                max_consecutive_losses=None,
                switch_to_paper_after_losses=None,
            ),
            portfolio_bank_settings=PortfolioBankSettings(
                starting_balance_usd=parse_decimal(
                    _DEFAULT_STARTING_BALANCE_USD, "starting_balance_usd"
                )
            ),
        )
        try:
            validate_profiles([profile])
        except (ValueError, TypeError) as exc:
            self._error.configure(text=str(exc))
            return

        self.result = profile
        self.destroy()


class WalletsTab(ttk.Frame):
    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(parent, padding=12)
        self._profiles: list[Profile] = []
        self._build()
        self.reload()

    def _build(self) -> None:
        self._tree = ttk.Treeview(
            self, columns=("enabled",), show="tree headings", height=12,
        )
        self._tree.heading("#0", text=t("Wallet"))
        self._tree.heading("enabled", text=t("On"))
        self._tree.column("#0", width=140)
        self._tree.column("enabled", width=36, anchor="center")
        self._tree.grid(row=0, column=0, rowspan=12, sticky="ns", padx=(0, 12))
        self._tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self._tree.bind("<Double-1>", self._on_double_click)

        button_row = ttk.Frame(self)
        button_row.grid(row=12, column=0, sticky="w", pady=(6, 0))
        ttk.Button(button_row, text=t("Add..."), command=self._on_add).pack(side="left")
        ttk.Button(button_row, text=t("Remove"), command=self._on_remove).pack(side="left", padx=4)

        form = ttk.Frame(self)
        form.grid(row=0, column=1, sticky="nw")

        self._display_name = labeled_entry(form, 0, t("Display name"))
        self._enabled_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(form, text=t("Enabled"), variable=self._enabled_var).grid(
            row=1, column=0, columnspan=2, sticky="w", padx=6, pady=3
        )
        self._signature_type = labeled_entry(form, 2, t("Signature type (0-3)"))
        self._max_trade_usd = labeled_entry(form, 3, t("Max trade (USD)"))

        risk_frame = ttk.LabelFrame(form, text=t("Risk"))
        risk_frame.grid(row=4, column=0, columnspan=2, sticky="w", pady=(10, 4))
        self._min_balance = labeled_entry(risk_frame, 0, t("Min wallet balance (USD, blank = off)"))
        self._max_balance = labeled_entry(risk_frame, 1, t("Max wallet balance (USD, blank = off)"))
        self._switch_to_paper_after_losses = labeled_entry(
            risk_frame, 2, t("Switch to paper after N real-money losses in a row (blank = off)")
        )
        self._starting_balance = labeled_entry(risk_frame, 3, t("Starting paper balance (USD)"))

        credentials_frame = ttk.LabelFrame(form, text=t("Credentials"))
        credentials_frame.grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 4))
        self._credentials_tab = CredentialsTab(credentials_frame)
        self._credentials_tab.pack()

        ttk.Button(form, text=t("Save"), command=self._on_save).grid(
            row=6, column=0, sticky="w", padx=6, pady=(10, 3)
        )
        self._status = StatusLabel(form, row=7)

    def reload(self) -> None:
        selected = self._selected_profile_id()
        self._profiles = profiles_store.load_profiles()

        self._tree.delete(*self._tree.get_children())
        for profile in self._profiles:
            self._tree.insert(
                "", "end", iid=profile.profile_id, text=profile.display_name,
                values=("✓" if profile.enabled else "—",),
            )

        target = selected if selected and self._tree.exists(selected) else (
            self._profiles[0].profile_id if self._profiles else None
        )
        if target is not None:
            self._tree.selection_set(target)
            self._load_into_form(target)
        else:
            self._credentials_tab.refresh_status()

    def _selected_profile_id(self) -> str | None:
        selection = self._tree.selection()
        return selection[0] if selection else None

    def _on_tree_select(self, _event: object = None) -> None:
        profile_id = self._selected_profile_id()
        if profile_id is not None:
            self._load_into_form(profile_id)

    def _on_double_click(self, _event: object = None) -> None:
        profile_id = self._selected_profile_id()
        if profile_id is None:
            return
        profile = next((p for p in self._profiles if p.profile_id == profile_id), None)
        if profile is None:
            return
        profiles_store.set_enabled(profile_id, not profile.enabled)
        self.reload()

    def _load_into_form(self, profile_id: str) -> None:
        profile = next((p for p in self._profiles if p.profile_id == profile_id), None)
        if profile is None:
            return

        self._display_name.delete(0, "end")
        self._display_name.insert(0, profile.display_name)
        self._enabled_var.set(profile.enabled)
        self._signature_type.delete(0, "end")
        self._signature_type.insert(0, str(profile.signature_type))
        self._max_trade_usd.delete(0, "end")
        self._max_trade_usd.insert(0, decimal_to_entry_text(profile.max_trade_usd))

        self._min_balance.delete(0, "end")
        self._min_balance.insert(
            0, decimal_to_entry_text(profile.risk_settings.min_wallet_balance_usd)
        )
        self._max_balance.delete(0, "end")
        self._max_balance.insert(
            0, decimal_to_entry_text(profile.risk_settings.max_wallet_balance_usd)
        )
        self._switch_to_paper_after_losses.delete(0, "end")
        if profile.risk_settings.switch_to_paper_after_losses is not None:
            self._switch_to_paper_after_losses.insert(
                0, str(profile.risk_settings.switch_to_paper_after_losses)
            )
        self._starting_balance.delete(0, "end")
        self._starting_balance.insert(
            0, decimal_to_entry_text(profile.portfolio_bank_settings.starting_balance_usd)
        )

        self._credentials_tab.set_profile_id(profile_id)
        self._status.clear()

    def _on_add(self) -> None:
        dialog = _AddWalletDialog(self, existing_profile_ids={p.profile_id for p in self._profiles})
        self.wait_window(dialog)
        if dialog.result is None:
            return
        profiles_store.upsert_profile(dialog.result)
        self.reload()
        self._tree.selection_set(dialog.result.profile_id)

    def _on_remove(self) -> None:
        profile_id = self._selected_profile_id()
        if profile_id is None:
            return
        if not messagebox.askyesno(
            t("Remove wallet"),
            t(
                "Remove {id} from the wallet manifest? Its saved credentials in .env are "
                "left in place, just no longer used by any bot.",
                id=profile_id,
            ),
        ):
            return
        profiles_store.remove_profile(profile_id)
        self.reload()

    def _on_save(self) -> None:
        profile_id = self._selected_profile_id()
        if profile_id is None:
            return

        try:
            profile = Profile(
                profile_id=profile_id,
                display_name=self._display_name.get().strip() or profile_id,
                enabled=self._enabled_var.get(),
                signature_type=int(self._signature_type.get().strip()),
                max_trade_usd=parse_decimal(self._max_trade_usd.get(), t("Max trade (USD)")),
                risk_settings=RiskSettings(
                    enabled=True,
                    min_wallet_balance_usd=parse_optional_decimal(
                        self._min_balance.get(), t("Min wallet balance")
                    ),
                    max_wallet_balance_usd=parse_optional_decimal(
                        self._max_balance.get(), t("Max wallet balance")
                    ),
                    max_consecutive_losses=None,
                    switch_to_paper_after_losses=parse_optional_int(
                        self._switch_to_paper_after_losses.get(),
                        t("Switch to paper after N losses"),
                    ),
                ),
                portfolio_bank_settings=PortfolioBankSettings(
                    starting_balance_usd=parse_decimal(
                        self._starting_balance.get(), t("Starting paper balance (USD)")
                    )
                ),
            )
            validate_profiles([profile])
        except (InvalidOperation, ValueError, TypeError) as exc:
            self._status.show_error(str(exc))
            return

        profiles_store.upsert_profile(profile)
        self.reload()
        self._status.show_success(t("Saved"))
