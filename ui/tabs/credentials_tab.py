"""Credentials widget: derives Polymarket API creds and saves them to
.env for one wallet profile.

auth.clob_client.create_api_credentials() blocks on real network I/O (it
calls the Polymarket CLOB to derive/create the API key), so it always runs
in a background thread here -- never on the Tk thread. The worker thread
touches no widgets; it only puts a result onto a plain queue.Queue, and a
root.after() poll reads it back on the Tk thread to actually update
anything.

Embedded inside a selected wallet's own edit panel (ui/tabs/wallets_tab.py)
rather than a standalone GLOBAL tab -- credentials are per-wallet now, so
set_profile_id() repoints this widget at a different wallet the same way
ui/tabs/bot_tabs.py's widgets repoint via set_bot_id().
"""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import ttk

from auth.clob_client import create_api_credentials
from auth.credentials import ClientCredentials, load_credentials, save_credentials
from ui.i18n import t

_POLL_INTERVAL_MS = 150


class CredentialsTab(ttk.Frame):
    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(parent, padding=12)
        self._profile_id: str | None = None
        self._build()

    def set_profile_id(self, profile_id: str) -> None:
        self._profile_id = profile_id
        self.refresh_status()

    def _build(self) -> None:
        ttk.Label(self, text=t("Funder address")).grid(row=0, column=0, sticky="w", padx=6, pady=3)
        self._funder_entry = ttk.Entry(self, width=44)
        self._funder_entry.grid(row=0, column=1, sticky="w", padx=6, pady=3)

        ttk.Label(self, text=t("Private key")).grid(row=1, column=0, sticky="w", padx=6, pady=3)
        self._private_key_entry = ttk.Entry(self, width=44, show="*")
        self._private_key_entry.grid(row=1, column=1, sticky="w", padx=6, pady=3)

        button_row = ttk.Frame(self)
        button_row.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 4))
        self._derive_button = ttk.Button(button_row, text=t("Derive & Save"), command=self._on_derive_click)
        self._derive_button.pack(side="left", padx=6)
        ttk.Button(button_row, text=t("Refresh status"), command=self.refresh_status).pack(
            side="left", padx=6
        )

        self._status_var = tk.StringVar(value="")
        ttk.Label(self, textvariable=self._status_var, wraplength=480).grid(
            row=3, column=0, columnspan=2, sticky="w", padx=6, pady=(6, 3)
        )

    def refresh_status(self) -> None:
        if self._profile_id is None:
            self._status_var.set("")
            return
        try:
            creds = load_credentials(self._profile_id, ".env")
        except FileNotFoundError:
            self._status_var.set(t("No credentials saved yet."))
            return
        except ValueError as exc:
            self._status_var.set(t(".env is present but incomplete: {exc}", exc=exc))
            return

        funder = creds.funder_address
        masked = f"{funder[:6]}…{funder[-4:]}" if len(funder) > 10 else funder
        self._status_var.set(t("Credentials found (funder {masked}).", masked=masked))

    def _on_derive_click(self) -> None:
        if self._profile_id is None:
            return
        funder = self._funder_entry.get().strip()
        private_key = self._private_key_entry.get().strip()

        if not funder or not private_key:
            self._status_var.set(t("Both funder address and private key are required."))
            return

        self._derive_button.configure(state="disabled")
        self._status_var.set(
            t("Deriving API credentials via Polymarket CLOB... this can take a few seconds.")
        )

        result_queue: queue.Queue[tuple[str, object]] = queue.Queue()

        def worker() -> None:
            try:
                api_creds = create_api_credentials(private_key)
                result_queue.put(("ok", api_creds))
            except Exception as exc:  # surfaced to the UI regardless of cause
                result_queue.put(("error", exc))

        threading.Thread(target=worker, daemon=True).start()
        profile_id = self._profile_id
        self.after(
            _POLL_INTERVAL_MS,
            lambda: self._poll_derive(result_queue, profile_id, funder, private_key),
        )

    def _poll_derive(
        self,
        result_queue: "queue.Queue[tuple[str, object]]",
        profile_id: str,
        funder: str,
        private_key: str,
    ) -> None:
        try:
            kind, payload = result_queue.get_nowait()
        except queue.Empty:
            self.after(
                _POLL_INTERVAL_MS,
                lambda: self._poll_derive(result_queue, profile_id, funder, private_key),
            )
            return

        self._derive_button.configure(state="normal")

        if kind == "error":
            self._status_var.set(t("Could not derive credentials: {payload}", payload=payload))
            return

        api_creds = payload
        credentials = ClientCredentials(
            private_key=private_key,
            funder_address=funder,
            api_key=api_creds.api_key,
            api_secret=api_creds.api_secret,
            api_passphrase=api_creds.api_passphrase,
        )
        save_credentials(credentials, profile_id, ".env")
        self._private_key_entry.delete(0, "end")
        self._status_var.set(t("Credentials saved to .env."))
        self.refresh_status()
