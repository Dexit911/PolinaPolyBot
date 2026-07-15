"""Timeframe tab: edits configs/timeframe_config.py::TIMEFRAME_CONFIGS.

TimeframeConfig/ActiveWindow (trading/timeframes.py) have no __post_init__
validation, unlike PolinaSettings/RiskSettings/ScheduleConfig -- so unlike
the other tabs, this one does its own sanity checks (positive seconds,
start < end, MM:SS parses) rather than just reusing a dataclass's own
checks.

Timeframes are shared across markets (btc-15m and eth-15m both use "15m"),
which is exactly why editing them wasn't originally exposed here. Two
guardrails make it safe to expose now: every row shows which markets
currently use that timeframe, and removing a timeframe still in use is
blocked outright rather than silently breaking those markets. Renaming an
existing key is not supported for the same reason (configs/market_config.py
references timeframe_key by string and this tab never touches that file) --
the key field is locked once a timeframe exists; only new timeframes get to
choose one.
"""

from __future__ import annotations

import importlib
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk

import configs.timeframe_config as timeframe_config_module
from configs.market_config import MARKET_CONFIGS
from trading.timeframes import ActiveWindow, TimeframeConfig, parse_offset
from ui.config_writer import TIMEFRAME_CONFIG_PATH, render_timeframe_config, write_config_file
from ui.i18n import t
from ui.tabs._widgets import StatusLabel


def _markets_using(timeframe_key: str) -> list[str]:
    return sorted(
        market_key
        for market_key, market in MARKET_CONFIGS.items()
        if market.timeframe_key == timeframe_key
    )


def _parse_active_windows(text: str, window_seconds: int) -> tuple[ActiveWindow, ...]:
    windows: list[ActiveWindow] = []
    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue

        try:
            start, end = chunk.split("-")
        except ValueError:
            raise ValueError(t("Active window {chunk!r} must look like MM:SS-MM:SS", chunk=chunk)) from None
        start, end = start.strip(), end.strip()

        try:
            start_seconds = parse_offset(start)
            end_seconds = parse_offset(end)
        except (ValueError, IndexError):
            raise ValueError(t("Active window {chunk!r}: times must be MM:SS", chunk=chunk)) from None

        if start_seconds < 0 or end_seconds < 0:
            raise ValueError(t("Active window {chunk!r}: times must not be negative", chunk=chunk))
        if start_seconds >= end_seconds:
            raise ValueError(t("Active window {chunk!r}: start must be before end", chunk=chunk))
        if end_seconds > window_seconds:
            raise ValueError(
                t(
                    "Active window {chunk!r}: end exceeds the {window_seconds}s window",
                    chunk=chunk, window_seconds=window_seconds,
                )
            )

        windows.append(ActiveWindow(start, end))

    if not windows:
        raise ValueError(t("At least one active window is required (e.g. 04:30-05:00)"))

    return tuple(windows)


class TimeframeDialog(tk.Toplevel):
    """Modal Add/Edit dialog for one TimeframeConfig. Sets self.result on OK."""

    def __init__(
        self,
        parent: tk.Widget,
        existing_keys: set[str],
        initial: TimeframeConfig | None = None,
    ) -> None:
        super().__init__(parent)
        self.title(t("Timeframe"))
        self.result: TimeframeConfig | None = None
        self._existing_keys = existing_keys
        self._locked_key = initial.key if initial is not None else None
        # No longer an editable choice here -- see market/live_feeds.py::
        # FEEDS_REQUIRING_BOUNDARY_PREP and bot/session/prepare.py::
        # initialize_market_state()'s require_boundary_prep: whether a
        # session waits for a clean boundary is now also decided by the
        # active strategy's own declared feeds, not just this per-
        # timeframe flag. Preserve whatever an existing timeframe (e.g.
        # 5m) already has -- it still encodes that timeframe's own REST-
        # reliability constraint -- and default a brand new one to True,
        # the same default this checkbox used before it existed.
        self._allow_join_active_session = (
            initial.allow_join_active_session if initial is not None else True
        )
        self.transient(parent)
        self.grab_set()
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self._build(initial)

    def _build(self, initial: TimeframeConfig | None) -> None:
        pad = {"padx": 6, "pady": 4}

        ttk.Label(self, text=t("Key (e.g. 30m)")).grid(row=0, column=0, sticky="w", **pad)
        self._key_entry = ttk.Entry(self, width=20)
        self._key_entry.insert(0, initial.key if initial else "")
        if initial is not None:
            self._key_entry.configure(state="disabled")
        self._key_entry.grid(row=0, column=1, sticky="w", **pad)

        ttk.Label(self, text=t("Window (seconds)")).grid(row=1, column=0, sticky="w", **pad)
        self._window_seconds_entry = ttk.Entry(self, width=20)
        self._window_seconds_entry.insert(0, str(initial.window_seconds) if initial else "")
        self._window_seconds_entry.grid(row=1, column=1, sticky="w", **pad)

        ttk.Label(self, text=t("Prepare before start (seconds)")).grid(row=2, column=0, sticky="w", **pad)
        self._prepare_entry = ttk.Entry(self, width=20)
        self._prepare_entry.insert(0, str(initial.prepare_seconds_before_start) if initial else "10")
        self._prepare_entry.grid(row=2, column=1, sticky="w", **pad)

        ttk.Label(self, text=t("Active windows (elapsed MM:SS-MM:SS, comma-separated)")).grid(
            row=3, column=0, columnspan=2, sticky="w", padx=6, pady=(8, 0)
        )
        self._windows_entry = ttk.Entry(self, width=44)
        initial_windows = (
            ", ".join(f"{w.start}-{w.end}" for w in initial.active_windows) if initial else ""
        )
        self._windows_entry.insert(0, initial_windows)
        self._windows_entry.grid(row=4, column=0, columnspan=2, sticky="w", **pad)

        self._error = ttk.Label(self, foreground="#c0392b", text="", wraplength=380)
        self._error.grid(row=5, column=0, columnspan=2, sticky="w", **pad)

        button_row = ttk.Frame(self)
        button_row.grid(row=6, column=0, columnspan=2, sticky="e", **pad)
        ttk.Button(button_row, text=t("Cancel"), command=self.destroy).pack(side="right", padx=4)
        ttk.Button(button_row, text=t("OK"), command=self._on_ok).pack(side="right", padx=4)

    def _on_ok(self) -> None:
        key = self._locked_key or self._key_entry.get().strip()
        if not key:
            self._error.configure(text=t("Key is required."))
            return
        if self._locked_key is None and key in self._existing_keys:
            self._error.configure(text=t("Timeframe {key!r} already exists.", key=key))
            return

        try:
            window_seconds = int(self._window_seconds_entry.get().strip())
            if window_seconds <= 0:
                raise ValueError
        except ValueError:
            self._error.configure(text=t("Window (seconds) must be a positive whole number."))
            return

        try:
            prepare_seconds = int(self._prepare_entry.get().strip())
            if prepare_seconds < 0:
                raise ValueError
        except ValueError:
            self._error.configure(text=t("Prepare before start must be 0 or a positive whole number."))
            return

        try:
            active_windows = _parse_active_windows(self._windows_entry.get(), window_seconds)
        except ValueError as exc:
            self._error.configure(text=str(exc))
            return

        self.result = TimeframeConfig(
            key=key,
            window_seconds=window_seconds,
            active_windows=active_windows,
            prepare_seconds_before_start=prepare_seconds,
            allow_join_active_session=self._allow_join_active_session,
        )
        self.destroy()


class TimeframeTab(ttk.Frame):
    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(parent, padding=12)
        self._timeframes: dict[str, TimeframeConfig] = {}
        self._build()
        self.reload()

    def _build(self) -> None:
        note = ttk.Label(
            self,
            text=t(
                "Adding a timeframe here doesn't create a market that uses it -- "
                "that still needs an entry in configs/market_config.py."
            ),
            foreground="#555555",
            wraplength=560,
        )
        note.grid(row=0, column=0, columnspan=3, sticky="w", padx=6, pady=(0, 6))

        self._tree = ttk.Treeview(
            self, columns=("window", "windows", "used_by"), show="tree headings", height=8
        )
        self._tree.heading("#0", text=t("Key"))
        self._tree.heading("window", text=t("Window"))
        self._tree.heading("windows", text=t("Active windows (elapsed)"))
        self._tree.heading("used_by", text=t("Used by markets"))
        self._tree.column("#0", width=60)
        self._tree.column("window", width=70)
        self._tree.column("windows", width=130)
        # Wide enough for every timeframe's current worst case (15m: 7
        # markets, "bnb-15m, btc-15m, doge-15m, eth-15m, hype-15m,
        # sol-15m, xrp-15m" -- 63 characters) without truncating.
        self._tree.column("used_by", width=420)
        self._tree.grid(row=1, column=0, columnspan=3, sticky="nsew", padx=6, pady=3)

        button_row = ttk.Frame(self)
        button_row.grid(row=2, column=0, columnspan=3, sticky="w", padx=6, pady=3)
        ttk.Button(button_row, text=t("Add timeframe..."), command=self._on_add).pack(side="left", padx=(0, 4))
        ttk.Button(button_row, text=t("Edit selected..."), command=self._on_edit).pack(side="left", padx=4)
        ttk.Button(button_row, text=t("Remove selected"), command=self._on_remove).pack(side="left", padx=4)

        ttk.Button(self, text=t("Save"), command=self._on_save).grid(
            row=3, column=0, sticky="w", padx=6, pady=(10, 3)
        )
        ttk.Button(self, text=t("Reload from file"), command=self.reload).grid(
            row=3, column=1, sticky="w", padx=6, pady=(10, 3)
        )
        self._status = StatusLabel(self, row=4, columnspan=3)

    def _selected_key(self) -> str | None:
        selection = self._tree.selection()
        return selection[0] if selection else None

    def reload(self) -> None:
        try:
            importlib.reload(timeframe_config_module)
            self._timeframes = dict(timeframe_config_module.TIMEFRAME_CONFIGS)
        except Exception as exc:
            self._status.show_error(t("Could not load configs/timeframe_config.py: {exc}", exc=exc))
            return

        self._refresh_tree()
        self._status.clear()

    def _refresh_tree(self) -> None:
        self._tree.delete(*self._tree.get_children())
        for key in sorted(self._timeframes):
            config = self._timeframes[key]
            windows_text = ", ".join(f"{w.start}-{w.end}" for w in config.active_windows)
            used_by = ", ".join(_markets_using(key)) or t("(none)")
            self._tree.insert(
                "", "end", iid=key, text=key,
                values=(
                    f"{config.window_seconds}s",
                    windows_text,
                    used_by,
                ),
            )

    def _on_add(self) -> None:
        dialog = TimeframeDialog(self, existing_keys=set(self._timeframes))
        self.wait_window(dialog)
        if dialog.result is not None:
            self._timeframes[dialog.result.key] = dialog.result
            self._refresh_tree()

    def _on_edit(self) -> None:
        key = self._selected_key()
        if key is None:
            return
        dialog = TimeframeDialog(self, existing_keys=set(self._timeframes), initial=self._timeframes[key])
        self.wait_window(dialog)
        if dialog.result is not None:
            self._timeframes[key] = dialog.result
            self._refresh_tree()

    def _on_remove(self) -> None:
        key = self._selected_key()
        if key is None:
            return

        used_by = _markets_using(key)
        if used_by:
            messagebox.showerror(
                t("Cannot remove"),
                t(
                    "Timeframe {key!r} is used by market(s) {markets}. "
                    "Change or remove those markets in configs/market_config.py first.",
                    key=key, markets=", ".join(used_by),
                ),
            )
            return

        del self._timeframes[key]
        self._refresh_tree()

    def _on_save(self) -> None:
        if not self._timeframes:
            self._status.show_error(t("At least one timeframe is required."))
            return

        try:
            write_config_file(TIMEFRAME_CONFIG_PATH, render_timeframe_config(self._timeframes))
        except OSError as exc:
            self._status.show_error(t("Could not write file: {exc}", exc=exc))
            return

        self._status.show_success(t("Saved {time}", time=f"{datetime.now():%H:%M:%S}"))
