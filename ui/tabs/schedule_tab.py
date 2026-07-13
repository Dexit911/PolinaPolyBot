"""Shared schedule-editing pieces: the blackout-window dialog and its
small text-formatting helpers, reused by ui/tabs/bot_tabs.py::
BotScheduleTab (each bot's own schedule is edited there now -- there's no
more GLOBAL "default schedule" tab, since it never affected an existing
bot anyway; a newly added bot just starts from a fixed built-in default,
see trading/instances.py::default_instance_from_legacy_configs and ui/
tabs/roster.py::_AddBotDialog).
"""

from __future__ import annotations

import tkinter as tk
from datetime import time as dt_time
from tkinter import ttk

from trading.schedule import BlackoutWindow, Weekday
from ui.i18n import WEEKDAY_EN, WEEKDAY_RU, t


def _window_type(window: BlackoutWindow) -> str:
    return t("Weekly") if window.start_day is not None else t("Daily")


def _window_start_text(window: BlackoutWindow) -> str:
    prefix = f"{WEEKDAY_RU[window.start_day.name.title()]} " if window.start_day is not None else ""
    return f"{prefix}{window.start_time.strftime('%H:%M')}"


def _window_end_text(window: BlackoutWindow) -> str:
    prefix = f"{WEEKDAY_RU[window.end_day.name.title()]} " if window.end_day is not None else ""
    return f"{prefix}{window.end_time.strftime('%H:%M')}"


class BlackoutWindowDialog(tk.Toplevel):
    """Modal Add/Edit dialog for one BlackoutWindow. Sets self.result on OK."""

    def __init__(self, parent: tk.Widget, initial: BlackoutWindow | None = None) -> None:
        super().__init__(parent)
        self.title(t("Blackout window"))
        self.result: BlackoutWindow | None = None
        self.transient(parent)
        self.grab_set()
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self._build(initial)

    def _build(self, initial: BlackoutWindow | None) -> None:
        pad = {"padx": 6, "pady": 4}

        ttk.Label(self, text=t("Label")).grid(row=0, column=0, sticky="w", **pad)
        self._label_entry = ttk.Entry(self, width=24)
        self._label_entry.insert(0, initial.label if initial else "")
        self._label_entry.grid(row=0, column=1, columnspan=3, sticky="w", **pad)

        self._is_weekly = tk.BooleanVar(value=initial is not None and initial.start_day is not None)
        ttk.Radiobutton(
            self, text=t("Daily (every day)"), variable=self._is_weekly, value=False,
            command=self._sync_day_state,
        ).grid(row=1, column=0, columnspan=2, sticky="w", **pad)
        ttk.Radiobutton(
            self, text=t("Weekly (specific days)"), variable=self._is_weekly, value=True,
            command=self._sync_day_state,
        ).grid(row=1, column=2, columnspan=2, sticky="w", **pad)

        day_names = [WEEKDAY_RU[day.name.title()] for day in Weekday]

        ttk.Label(self, text=t("Start day")).grid(row=2, column=0, sticky="w", **pad)
        self._start_day = ttk.Combobox(self, values=day_names, width=12, state="readonly")
        self._start_day.grid(row=2, column=1, sticky="w", **pad)

        ttk.Label(self, text=t("End day")).grid(row=2, column=2, sticky="w", **pad)
        self._end_day = ttk.Combobox(self, values=day_names, width=12, state="readonly")
        self._end_day.grid(row=2, column=3, sticky="w", **pad)

        if initial is not None and initial.start_day is not None:
            self._start_day.set(WEEKDAY_RU[initial.start_day.name.title()])
            self._end_day.set(WEEKDAY_RU[initial.end_day.name.title()])
        else:
            self._start_day.set(day_names[0])
            self._end_day.set(day_names[0])

        ttk.Label(self, text=t("Start time (UTC)")).grid(row=3, column=0, sticky="w", **pad)
        self._start_hour = ttk.Spinbox(self, from_=0, to=23, width=4)
        self._start_hour.grid(row=3, column=1, sticky="w", **pad)
        self._start_minute = ttk.Spinbox(self, from_=0, to=59, width=4)
        self._start_minute.grid(row=3, column=2, sticky="w", **pad)
        self._start_hour.set(initial.start_time.hour if initial else 0)
        self._start_minute.set(initial.start_time.minute if initial else 0)

        ttk.Label(self, text=t("End time (UTC)")).grid(row=4, column=0, sticky="w", **pad)
        self._end_hour = ttk.Spinbox(self, from_=0, to=23, width=4)
        self._end_hour.grid(row=4, column=1, sticky="w", **pad)
        self._end_minute = ttk.Spinbox(self, from_=0, to=59, width=4)
        self._end_minute.grid(row=4, column=2, sticky="w", **pad)
        self._end_hour.set(initial.end_time.hour if initial else 1)
        self._end_minute.set(initial.end_time.minute if initial else 0)

        self._error = ttk.Label(self, foreground="#c0392b", text="")
        self._error.grid(row=5, column=0, columnspan=4, sticky="w", **pad)

        button_row = ttk.Frame(self)
        button_row.grid(row=6, column=0, columnspan=4, sticky="e", **pad)
        ttk.Button(button_row, text=t("Cancel"), command=self.destroy).pack(side="right", padx=4)
        ttk.Button(button_row, text=t("OK"), command=self._on_ok).pack(side="right", padx=4)

        self._sync_day_state()

    def _sync_day_state(self) -> None:
        state = "readonly" if self._is_weekly.get() else "disabled"
        self._start_day.configure(state=state)
        self._end_day.configure(state=state)

    def _on_ok(self) -> None:
        label = self._label_entry.get().strip()
        try:
            start_time = dt_time(int(self._start_hour.get()), int(self._start_minute.get()))
            end_time = dt_time(int(self._end_hour.get()), int(self._end_minute.get()))
        except ValueError as exc:
            self._error.configure(text=t("Invalid time: {exc}", exc=exc))
            return

        start_day = end_day = None
        if self._is_weekly.get():
            start_day = Weekday[WEEKDAY_EN[self._start_day.get()].upper()]
            end_day = Weekday[WEEKDAY_EN[self._end_day.get()].upper()]

        try:
            window = BlackoutWindow(
                label=label,
                start_time=start_time,
                end_time=end_time,
                start_day=start_day,
                end_day=end_day,
            )
        except ValueError as exc:
            self._error.configure(text=str(exc))
            return

        self.result = window
        self.destroy()
