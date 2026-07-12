"""Strategy tab: edit either Polina's or Candle Streak's settings.

The dropdown at the top is purely a view toggle -- which settings form
you're looking at right now -- it has no bearing on which strategy
actually launches (see ui/tabs/run_tab.py's own Strategy dropdown for
that, which is what actually gets passed to main.py as --strategy).
"""

from __future__ import annotations

import importlib
import tkinter as tk
from dataclasses import dataclass
from datetime import datetime
from decimal import InvalidOperation
from tkinter import ttk

import configs.candle_streak_config as candle_streak_config_module
import configs.polina_config as polina_config_module
from strategies.candle_streak import CandleStreakSettings
from strategies.polina import PolinaSettings
from ui.config_writer import (
    CANDLE_STREAK_CONFIG_PATH,
    POLINA_CONFIG_PATH,
    render_candle_streak_config,
    render_polina_config,
    write_config_file,
)
from ui.i18n import t
from ui.tabs._widgets import StatusLabel, decimal_to_entry_text, labeled_entry, parse_decimal, parse_int


@dataclass(frozen=True)
class _FieldSpec:
    name: str
    label: str
    is_int: bool = False


_POLINA_FIELDS: tuple[_FieldSpec, ...] = (
    _FieldSpec("threshold_up", t("Threshold up")),
    _FieldSpec("threshold_down", t("Threshold down")),
    _FieldSpec("min_stake_value", t("Min stake value")),
    _FieldSpec("max_stake_value", t("Max stake value")),
    _FieldSpec("trade_amount_usd", t("Trade amount (USD)")),
    _FieldSpec("buy_slippage", t("Buy slippage")),
    _FieldSpec("price_difference_slippage", t("Price difference slippage")),
)

_CANDLE_STREAK_FIELDS: tuple[_FieldSpec, ...] = (
    _FieldSpec("streak_length", t("Streak length"), is_int=True),
    _FieldSpec("start_trade_amount_usd", t("Start trade amount (USD)")),
    _FieldSpec("bet_percent", t("Bet percent (0-1)")),
    _FieldSpec("max_doublings", t("Max doublings"), is_int=True),
    _FieldSpec("buy_slippage", t("Buy slippage")),
)

_STRATEGY_KEYS = ("polina", "candle_streak")


class StrategyTab(ttk.Frame):
    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(parent, padding=12)
        self._entries: dict[str, ttk.Entry] = {}
        self._build()
        self.reload()

    def _build(self) -> None:
        picker_row = ttk.Frame(self)
        picker_row.grid(row=0, column=0, sticky="w", pady=(0, 8))
        ttk.Label(picker_row, text=t("Editing")).pack(side="left", padx=(0, 6))
        self._picker = ttk.Combobox(
            picker_row, values=list(_STRATEGY_KEYS), state="readonly", width=16
        )
        self._picker.set(_STRATEGY_KEYS[0])
        self._picker.pack(side="left")
        self._picker.bind("<<ComboboxSelected>>", lambda _event: self.reload())

        self._fields_frame = ttk.Frame(self)
        self._fields_frame.grid(row=1, column=0, sticky="w")

        button_row = ttk.Frame(self)
        button_row.grid(row=2, column=0, sticky="w", pady=(10, 3))
        ttk.Button(button_row, text=t("Save"), command=self._on_save).pack(side="left", padx=(0, 6))
        ttk.Button(button_row, text=t("Reload from file"), command=self.reload).pack(side="left")

        self._status = StatusLabel(self, row=3)

    def _current_fields(self) -> tuple[_FieldSpec, ...]:
        return _POLINA_FIELDS if self._picker.get() == "polina" else _CANDLE_STREAK_FIELDS

    def _rebuild_fields_frame(self) -> None:
        for child in self._fields_frame.winfo_children():
            child.destroy()
        self._entries.clear()
        for row, spec in enumerate(self._current_fields()):
            self._entries[spec.name] = labeled_entry(self._fields_frame, row, spec.label)

    def reload(self) -> None:
        """Re-read the relevant configs/*.py file from disk, for whichever
        strategy the picker is currently showing.

        Reloads every time (not just on first open) -- a hand edit made
        while the UI is running should never be silently clobbered by a
        stale form.
        """
        self._rebuild_fields_frame()
        which = self._picker.get()
        try:
            if which == "polina":
                importlib.reload(polina_config_module)
                settings = polina_config_module.DEFAULT_POLINA_SETTINGS
            else:
                importlib.reload(candle_streak_config_module)
                settings = candle_streak_config_module.DEFAULT_CANDLE_STREAK_SETTINGS
        except Exception as exc:
            path = POLINA_CONFIG_PATH if which == "polina" else CANDLE_STREAK_CONFIG_PATH
            self._status.show_error(
                t("Could not load {path}: {exc}", path=str(path), exc=exc)
            )
            return

        for spec in self._current_fields():
            value = getattr(settings, spec.name)
            text = str(value) if spec.is_int else decimal_to_entry_text(value)
            self._entries[spec.name].delete(0, "end")
            self._entries[spec.name].insert(0, text)
        self._status.clear()

    def _on_save(self) -> None:
        which = self._picker.get()
        try:
            kwargs: dict[str, object] = {}
            for spec in self._current_fields():
                entry = self._entries[spec.name]
                if spec.is_int:
                    kwargs[spec.name] = parse_int(entry.get(), spec.label)
                else:
                    kwargs[spec.name] = parse_decimal(entry.get(), spec.label)

            if which == "polina":
                settings = PolinaSettings(**kwargs)
            else:
                settings = CandleStreakSettings(**kwargs)
        except (InvalidOperation, ValueError, TypeError) as exc:
            self._status.show_error(str(exc))
            return

        try:
            if which == "polina":
                write_config_file(POLINA_CONFIG_PATH, render_polina_config(settings))
            else:
                write_config_file(CANDLE_STREAK_CONFIG_PATH, render_candle_streak_config(settings))
        except OSError as exc:
            self._status.show_error(t("Could not write file: {exc}", exc=exc))
            return

        self._status.show_success(t("Saved {time}", time=f"{datetime.now():%H:%M:%S}"))
