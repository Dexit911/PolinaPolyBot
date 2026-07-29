"""GLOBAL Schedule tab: edits configs/schedule_config.py::
DEFAULT_SCHEDULE_CONFIG, the single trading schedule shared by every bot
in the manifest (trading/schedule.py::ScheduleConfig).

Used to be edited per-bot (each BotInstance carried its own
ScheduleConfig); collapsed to one shared GLOBAL setting since running
several bots with different schedules on the same wallet had no real use
case and only made "is trading paused right now" harder to answer at a
glance. Same shape as ui/tabs/risk_tab.py::RiskTab (build once, reload()
re-reads from disk, Save writes back).

mode picks how the configured windows are interpreted -- BLACKLIST (block
trading while inside a window) or WHITELIST (only allow trading while
inside a window); see trading/schedule.py::check_schedule.
"""

from __future__ import annotations

import importlib
import tkinter as tk
from datetime import datetime
from datetime import time as dt_time
from tkinter import ttk

import configs.schedule_config as schedule_config_module
from trading.schedule import ScheduleConfig, ScheduleMode, TimeWindow, Weekday
from ui.config_writer import SCHEDULE_CONFIG_PATH, render_schedule_config, write_config_file
from ui.i18n import WEEKDAY_EN, WEEKDAY_RU, t
from ui.tabs._widgets import StatusLabel


def _window_type(window: TimeWindow) -> str:
    return t("Weekly") if window.start_day is not None else t("Daily")


def _window_start_text(window: TimeWindow) -> str:
    prefix = f"{WEEKDAY_RU[window.start_day.name.title()]} " if window.start_day is not None else ""
    return f"{prefix}{window.start_time.strftime('%H:%M')}"


def _window_end_text(window: TimeWindow) -> str:
    prefix = f"{WEEKDAY_RU[window.end_day.name.title()]} " if window.end_day is not None else ""
    return f"{prefix}{window.end_time.strftime('%H:%M')}"


class TimeWindowDialog(tk.Toplevel):
    """Modal Add/Edit dialog for one TimeWindow. Sets self.result on OK."""

    def __init__(self, parent: tk.Widget, initial: TimeWindow | None = None) -> None:
        super().__init__(parent)
        self.title(t("Trading window"))
        self.result: TimeWindow | None = None
        self.transient(parent)
        self.grab_set()
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self._build(initial)

    def _build(self, initial: TimeWindow | None) -> None:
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
            window = TimeWindow(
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


class ScheduleTab(ttk.Frame):
    """The GLOBAL trading schedule, shared by every bot in the manifest."""

    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(parent, padding=12)
        self._enabled_var = tk.BooleanVar(value=False)
        self._mode_var = tk.StringVar(value=ScheduleMode.BLACKLIST.value)
        self._windows: list[TimeWindow] = []
        self._build()
        self.reload()

    def _build(self) -> None:
        ttk.Checkbutton(self, text=t("Enabled"), variable=self._enabled_var).grid(
            row=0, column=0, columnspan=3, sticky="w", padx=6, pady=(3, 8)
        )

        mode_row = ttk.Frame(self)
        mode_row.grid(row=1, column=0, columnspan=3, sticky="w", padx=6, pady=(0, 8))
        ttk.Radiobutton(
            mode_row,
            text=t("Blacklist (block trading during these windows)"),
            variable=self._mode_var,
            value=ScheduleMode.BLACKLIST.value,
        ).pack(side="left", padx=(0, 12))
        ttk.Radiobutton(
            mode_row,
            text=t("Whitelist (only trade during these windows)"),
            variable=self._mode_var,
            value=ScheduleMode.WHITELIST.value,
        ).pack(side="left")

        self._tree = ttk.Treeview(
            self, columns=("type", "start", "end"), show="tree headings", height=8,
        )
        self._tree.heading("#0", text=t("Label"))
        self._tree.heading("type", text=t("Type"))
        self._tree.heading("start", text=t("Start (UTC)"))
        self._tree.heading("end", text=t("End (UTC)"))
        self._tree.column("#0", width=140)
        self._tree.column("type", width=80)
        self._tree.column("start", width=140)
        self._tree.column("end", width=140)
        self._tree.grid(row=2, column=0, columnspan=3, sticky="nsew", padx=6, pady=3)

        button_row = ttk.Frame(self)
        button_row.grid(row=3, column=0, columnspan=3, sticky="w", padx=6, pady=3)
        ttk.Button(button_row, text=t("Add window..."), command=self._on_add).pack(side="left", padx=(0, 4))
        ttk.Button(button_row, text=t("Edit selected..."), command=self._on_edit).pack(side="left", padx=4)
        ttk.Button(button_row, text=t("Remove selected"), command=self._on_remove).pack(side="left", padx=4)

        ttk.Button(self, text=t("Save"), command=self._on_save).grid(
            row=4, column=0, sticky="w", padx=6, pady=(10, 3)
        )
        ttk.Button(self, text=t("Reload from file"), command=self.reload).grid(
            row=4, column=1, sticky="w", padx=6, pady=(10, 3)
        )
        self._status = StatusLabel(self, row=5, columnspan=3)

    def reload(self) -> None:
        try:
            importlib.reload(schedule_config_module)
            config = schedule_config_module.DEFAULT_SCHEDULE_CONFIG
        except Exception as exc:
            self._status.show_error(
                t("Could not load configs/schedule_config.py: {exc}", exc=exc)
            )
            return

        self._enabled_var.set(config.enabled)
        self._mode_var.set(config.mode.value)
        self._windows = list(config.windows)
        self._refresh_tree()
        self._status.clear()

    def _refresh_tree(self) -> None:
        self._tree.delete(*self._tree.get_children())
        for index, window in enumerate(self._windows):
            self._tree.insert(
                "", "end", iid=str(index), text=window.label or t("(no label)"),
                values=(_window_type(window), _window_start_text(window), _window_end_text(window)),
            )

    def _selected_index(self) -> int | None:
        selection = self._tree.selection()
        return None if not selection else int(selection[0])

    def _on_add(self) -> None:
        dialog = TimeWindowDialog(self)
        self.wait_window(dialog)
        if dialog.result is not None:
            self._windows.append(dialog.result)
            self._refresh_tree()

    def _on_edit(self) -> None:
        index = self._selected_index()
        if index is None:
            return
        dialog = TimeWindowDialog(self, initial=self._windows[index])
        self.wait_window(dialog)
        if dialog.result is not None:
            self._windows[index] = dialog.result
            self._refresh_tree()

    def _on_remove(self) -> None:
        index = self._selected_index()
        if index is None:
            return
        del self._windows[index]
        self._refresh_tree()

    def _on_save(self) -> None:
        try:
            config = ScheduleConfig(
                enabled=self._enabled_var.get(),
                mode=ScheduleMode(self._mode_var.get()),
                windows=tuple(self._windows),
            )
        except (ValueError, TypeError) as exc:
            self._status.show_error(str(exc))
            return

        try:
            write_config_file(SCHEDULE_CONFIG_PATH, render_schedule_config(config))
        except OSError as exc:
            self._status.show_error(t("Could not write file: {exc}", exc=exc))
            return

        self._status.show_success(t("Saved {time}", time=f"{datetime.now():%H:%M:%S}"))
