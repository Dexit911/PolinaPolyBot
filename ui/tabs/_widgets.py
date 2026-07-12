"""Small Tk form helpers shared by strategy_tab.py, risk_tab.py, and schedule_tab.py.

Not a framework -- just the handful of things every config-editing tab
repeats: a labeled entry row, string->Decimal/int parsing that turns a
blank field into None for optional dataclass fields, and a status label
for showing save success/failure.
"""

from __future__ import annotations

import tkinter as tk
from decimal import Decimal, InvalidOperation
from tkinter import ttk

from ui.i18n import t


def labeled_entry(parent: tk.Widget, row: int, label: str, initial: str = "") -> ttk.Entry:
    ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=6, pady=3)
    entry = ttk.Entry(parent, width=24)
    entry.insert(0, initial)
    entry.grid(row=row, column=1, sticky="w", padx=6, pady=3)
    return entry


def parse_decimal(text: str, field_name: str) -> Decimal:
    stripped = text.strip()
    try:
        return Decimal(stripped)
    except InvalidOperation:
        raise ValueError(
            t("{field}: {value!r} is not a valid number", field=field_name, value=stripped)
        ) from None


def parse_optional_decimal(text: str, field_name: str) -> Decimal | None:
    stripped = text.strip()
    return None if stripped == "" else parse_decimal(stripped, field_name)


def parse_optional_int(text: str, field_name: str) -> int | None:
    stripped = text.strip()
    if stripped == "":
        return None
    try:
        return int(stripped)
    except ValueError:
        raise ValueError(
            t("{field}: {value!r} is not a whole number", field=field_name, value=stripped)
        ) from None


def parse_int(text: str, field_name: str) -> int:
    stripped = text.strip()
    try:
        return int(stripped)
    except ValueError:
        raise ValueError(
            t("{field}: {value!r} is not a whole number", field=field_name, value=stripped)
        ) from None


def decimal_to_entry_text(value: Decimal | None) -> str:
    return "" if value is None else format(value, "f")


class StatusLabel:
    """A label that shows a transient error (red) or success (green) message."""

    def __init__(self, parent: tk.Widget, row: int, columnspan: int = 2) -> None:
        self._var = tk.StringVar(value="")
        self._label = ttk.Label(parent, textvariable=self._var)
        self._label.grid(row=row, column=0, columnspan=columnspan, sticky="w", padx=6, pady=(6, 3))

    def show_error(self, message: str) -> None:
        self._label.configure(foreground="#c0392b")
        self._var.set(message)

    def show_success(self, message: str) -> None:
        self._label.configure(foreground="#1e8449")
        self._var.set(message)

    def clear(self) -> None:
        self._var.set("")
