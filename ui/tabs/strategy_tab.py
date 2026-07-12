"""Strategy tab: edit the Polina strategy's settings."""

from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass
from datetime import datetime
from decimal import InvalidOperation
from tkinter import ttk

import configs.polina_config as polina_config_module
from strategies.polina import PolinaSettings
from ui.config_writer import POLINA_CONFIG_PATH, render_polina_config, write_config_file
from ui.i18n import t
from ui.tabs._widgets import StatusLabel, decimal_to_entry_text, labeled_entry, parse_decimal


@dataclass(frozen=True)
class _FieldSpec:
    name: str
    label: str


_FIELDS: tuple[_FieldSpec, ...] = (
    _FieldSpec("threshold_up", t("Threshold up")),
    _FieldSpec("threshold_down", t("Threshold down")),
    _FieldSpec("min_stake_value", t("Min stake value")),
    _FieldSpec("max_stake_value", t("Max stake value")),
    _FieldSpec("trade_amount_usd", t("Trade amount (USD)")),
    _FieldSpec("buy_slippage", t("Buy slippage")),
    _FieldSpec("price_difference_slippage", t("Price difference slippage")),
)


class StrategyTab(ttk.Frame):
    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(parent, padding=12)
        self._entries: dict[str, ttk.Entry] = {}
        self._build()
        self.reload()

    def _build(self) -> None:
        self._fields_frame = ttk.Frame(self)
        self._fields_frame.grid(row=0, column=0, sticky="w")

        for row, spec in enumerate(_FIELDS):
            self._entries[spec.name] = labeled_entry(self._fields_frame, row, spec.label)

        button_row = ttk.Frame(self)
        button_row.grid(row=1, column=0, sticky="w", pady=(10, 3))
        ttk.Button(button_row, text=t("Save"), command=self._on_save).pack(side="left", padx=(0, 6))
        ttk.Button(button_row, text=t("Reload from file"), command=self.reload).pack(side="left")

        self._status = StatusLabel(self, row=2)

    def reload(self) -> None:
        """Re-read configs/polina_config.py from disk.

        Reloads every time (not just on first open) -- a hand edit made
        while the UI is running should never be silently clobbered by a
        stale form.
        """
        try:
            import importlib

            importlib.reload(polina_config_module)
            settings = polina_config_module.DEFAULT_POLINA_SETTINGS
        except Exception as exc:
            self._status.show_error(
                t("Could not load {path}: {exc}", path=str(POLINA_CONFIG_PATH), exc=exc)
            )
            return

        for spec in _FIELDS:
            value = getattr(settings, spec.name)
            self._entries[spec.name].delete(0, "end")
            self._entries[spec.name].insert(0, decimal_to_entry_text(value))
        self._status.clear()

    def _on_save(self) -> None:
        try:
            kwargs: dict[str, object] = {}
            for spec in _FIELDS:
                entry = self._entries[spec.name]
                kwargs[spec.name] = parse_decimal(entry.get(), spec.label)
            settings = PolinaSettings(**kwargs)
        except (InvalidOperation, ValueError, TypeError) as exc:
            self._status.show_error(str(exc))
            return

        try:
            write_config_file(POLINA_CONFIG_PATH, render_polina_config(settings))
        except OSError as exc:
            self._status.show_error(t("Could not write file: {exc}", exc=exc))
            return

        self._status.show_success(t("Saved {time}", time=f"{datetime.now():%H:%M:%S}"))
