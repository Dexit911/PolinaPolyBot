"""Run tab: pick a market, start/stop the bot subprocess, watch its logs.

Owns its own root.after(...) poll loop (scoped to this tab's widgets, but
driven by the one shared Tk mainloop) -- no other tab needs live updates,
so there's no need for App to centrally orchestrate this one tab's refresh.
"""

from __future__ import annotations

import queue
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk
from zoneinfo import ZoneInfo

from auth.credentials import load_credentials
from bot.heartbeat import strategy_requires_boundary_prep
from configs.market_config import DEFAULT_MARKET_KEY, MARKET_CONFIGS, get_market_config
from configs.strategy_config import DEFAULT_STRATEGY_KEY
from configs.timeframe_config import get_timeframe_config
from strategies.registry import STRATEGY_CLASSES
from strategies.types import Outcome
from trading.outcome_catalog.ui_snapshot import load_outcome_catalog_snapshot
from ui.bot_process import BotProcess
from ui.i18n import t
from ui.log_translate import translate_log_line

_POLL_INTERVAL_MS = 100
_MAX_LOG_LINES = 2000
_OUTCOME_STRIP_LIMIT = 10
_EASTERN = ZoneInfo("America/New_York")
_OUTCOME_COLORS = {
    Outcome.UP: "#1e8449",
    Outcome.DOWN: "#c0392b",
    Outcome.NONE: "#888888",
}
_OUTCOME_GLYPHS = {
    Outcome.UP: "▲",
    Outcome.DOWN: "▼",
    Outcome.NONE: "?",
}


class RunTab(ttk.Frame):
    def __init__(self, parent: tk.Widget, bot_process: BotProcess) -> None:
        super().__init__(parent, padding=12)
        self._bot_process = bot_process
        self._state = "idle"  # idle | running | stopping
        self._build()
        self.after(_POLL_INTERVAL_MS, self._poll)

    def _build(self) -> None:
        top = ttk.Frame(self)
        top.grid(row=0, column=0, sticky="w")

        ttk.Label(top, text=t("Market")).grid(row=0, column=0, sticky="w", padx=6, pady=3)
        self._market = ttk.Combobox(
            top, values=sorted(MARKET_CONFIGS), width=14, state="readonly"
        )
        self._market.set(DEFAULT_MARKET_KEY)
        self._market.grid(row=0, column=1, sticky="w", padx=6, pady=3)
        self._market.bind("<<ComboboxSelected>>", self._on_market_changed)

        ttk.Label(top, text=t("Strategy")).grid(row=0, column=2, sticky="w", padx=6, pady=3)
        self._strategy = ttk.Combobox(
            top, values=sorted(STRATEGY_CLASSES), width=14, state="readonly"
        )
        self._strategy.set(DEFAULT_STRATEGY_KEY)
        self._strategy.grid(row=0, column=3, sticky="w", padx=6, pady=3)
        self._strategy.bind("<<ComboboxSelected>>", self._on_market_changed)

        self._live_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text=t("Live trading (real orders)"), variable=self._live_var).grid(
            row=0, column=4, sticky="w", padx=12, pady=3
        )

        self._timeframe_info_var = tk.StringVar(value="")
        ttk.Label(top, textvariable=self._timeframe_info_var, foreground="#555555").grid(
            row=1, column=0, columnspan=5, sticky="w", padx=6, pady=(0, 6)
        )
        self._on_market_changed()

        self._outcome_strip = ttk.Frame(top)
        self._outcome_strip.grid(row=2, column=0, columnspan=5, sticky="w", padx=6, pady=(0, 6))
        self._outcome_cells: list[ttk.Frame] = []
        self._refresh_outcome_strip()

        advanced = ttk.LabelFrame(self, text=t("Advanced (blank = main.py default)"))
        advanced.grid(row=1, column=0, sticky="w", pady=(8, 4))
        self._evaluate_every = self._advanced_field(advanced, 0, t("Evaluate every (s)"))
        self._order_book_poll = self._advanced_field(advanced, 1, t("Order book poll (s)"))
        self._retry_seconds = self._advanced_field(advanced, 2, t("Retry (s)"))

        controls = ttk.Frame(self)
        controls.grid(row=2, column=0, sticky="w", pady=(8, 4))
        self._start_button = ttk.Button(controls, text=t("Start"), command=self._on_start)
        self._start_button.pack(side="left", padx=(6, 4))
        self._stop_button = ttk.Button(controls, text=t("Stop"), command=self._on_stop, state="disabled")
        self._stop_button.pack(side="left", padx=4)

        self._status_var = tk.StringVar(value=t("Idle."))
        ttk.Label(self, textvariable=self._status_var).grid(row=3, column=0, sticky="w", padx=6)

        self._live_warning = ttk.Label(
            self,
            text=t(
                "Stopping while live trading is active can hard-kill the process mid-order, "
                "with no local record of the outcome -- prefer letting the current session finish."
            ),
            foreground="#c0392b",
            wraplength=520,
        )
        self._live_warning.grid(row=4, column=0, sticky="w", padx=6, pady=(2, 6))
        self._live_warning.grid_remove()
        self._live_var.trace_add("write", lambda *_: self._sync_live_warning())

        log_frame = ttk.Frame(self)
        log_frame.grid(row=5, column=0, sticky="nsew", padx=6, pady=(4, 0))
        self.rowconfigure(5, weight=1)
        self.columnconfigure(0, weight=1)

        log_options = ttk.Frame(log_frame)
        log_options.pack(anchor="w", fill="x")
        self._autoscroll_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(log_options, text=t("Autoscroll"), variable=self._autoscroll_var).pack(
            side="left"
        )
        self._translate_logs_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(log_options, text=t("Translate logs"), variable=self._translate_logs_var).pack(
            side="left", padx=(12, 0)
        )

        text_container = ttk.Frame(log_frame)
        text_container.pack(fill="both", expand=True)
        self._log_text = tk.Text(text_container, state="disabled", wrap="none", height=20)
        scrollbar = ttk.Scrollbar(text_container, orient="vertical", command=self._log_text.yview)
        self._log_text.configure(yscrollcommand=scrollbar.set)
        self._log_text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

    @staticmethod
    def _advanced_field(parent: tk.Widget, row: int, label: str) -> ttk.Entry:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=6, pady=2)
        entry = ttk.Entry(parent, width=10)
        entry.grid(row=row, column=1, sticky="w", padx=6, pady=2)
        return entry

    def _on_market_changed(self, _event: object = None) -> None:
        """Show the picked market+strategy's resolved boundary behavior as
        read-only info.

        Read-only on purpose -- editing configs/timeframe_config.py isn't
        exposed in this UI, since a timeframe is shared across markets
        (btc-15m and eth-15m both use "15m"), so a GUI edit here would have
        cross-market blast radius. This just answers "what am I about to
        run with" before you hit Start. Bound to both the Market and
        Strategy comboboxes -- whether a session waits for a clean
        boundary is decided by (not timeframe.allow_join_active_session)
        OR the *selected* strategy's own declared feeds (see bot/
        heartbeat.py::strategy_requires_boundary_prep and bot/session.py::
        initialize_market_state()'s require_boundary_prep), so both
        pickers can change the answer.
        """
        market_key = self._market.get()
        try:
            market = get_market_config(market_key)
            timeframe = get_timeframe_config(market.timeframe_key)
        except ValueError as exc:
            self._timeframe_info_var.set(t("Could not resolve timeframe: {exc}", exc=exc))
            return

        windows_text = ", ".join(f"{w.start}-{w.end}" for w in timeframe.active_windows)
        strategy_class = STRATEGY_CLASSES[self._strategy.get() or DEFAULT_STRATEGY_KEY]
        must_prepare = (
            not timeframe.allow_join_active_session
            or strategy_requires_boundary_prep(strategy_class)
        )
        join_text = (
            t("waits for the next window boundary")
            if must_prepare
            else t("may join a session already in progress")
        )
        self._timeframe_info_var.set(
            t(
                "Timeframe {key}: {window_seconds}s window, trades during elapsed {windows_text} ({join_text})",
                key=timeframe.key, window_seconds=timeframe.window_seconds,
                windows_text=windows_text, join_text=join_text,
            )
        )

    def _sync_live_warning(self) -> None:
        if self._live_var.get():
            self._live_warning.grid()
        else:
            self._live_warning.grid_remove()

    def _set_state(self, state: str) -> None:
        self._state = state
        self._start_button.configure(state="normal" if state == "idle" else "disabled")
        self._stop_button.configure(state="normal" if state == "running" else "disabled")

    def _build_argv(self) -> list[str] | None:
        argv = [
            "--market", self._market.get() or DEFAULT_MARKET_KEY,
            "--strategy", self._strategy.get() or DEFAULT_STRATEGY_KEY,
        ]

        for flag, entry, name in (
            ("--evaluate-every-seconds", self._evaluate_every, t("Evaluate every")),
            ("--order-book-poll-seconds", self._order_book_poll, t("Order book poll")),
            ("--retry-seconds", self._retry_seconds, t("Retry")),
        ):
            text = entry.get().strip()
            if not text:
                continue
            try:
                value = float(text)
                if value <= 0:
                    raise ValueError
            except ValueError:
                self._status_var.set(t("{name} must be a positive number.", name=name))
                return None
            argv += [flag, text]

        if self._live_var.get():
            argv.append("--live")

        return argv

    def _on_start(self) -> None:
        if self._bot_process.is_running():
            return

        argv = self._build_argv()
        if argv is None:
            return

        if self._live_var.get():
            try:
                load_credentials(".env")
            except (FileNotFoundError, ValueError) as exc:
                messagebox.showerror(
                    t("Missing credentials"),
                    t(
                        "Can't start live trading: {exc}\n\nSet up credentials in the Credentials tab first.",
                        exc=exc,
                    ),
                )
                return

            if not messagebox.askyesno(
                t("Confirm live trading"),
                t("This will place real orders on Polymarket. Continue?"),
            ):
                return

        self._bot_process.start(argv)
        self._set_state("running")
        self._status_var.set(t("Running: python main.py {argv}", argv=" ".join(argv)))

    def _on_stop(self) -> None:
        if self._state != "running":
            return
        self._set_state("stopping")
        self._status_var.set(t("Stopping..."))
        self.update_idletasks()  # repaint the disabled buttons/status before the blocking stop() call below
        self._bot_process.stop()
        self._set_state("idle")
        self._status_var.set(t("Stopped."))

    def _poll(self) -> None:
        drained: list[str] = []
        try:
            while True:
                drained.append(self._bot_process.output_queue.get_nowait())
        except queue.Empty:
            pass
        if drained:
            self._append_log_lines(drained)

        if self._state == "running" and not self._bot_process.is_running():
            code = self._bot_process.returncode()
            self._set_state("idle")
            self._status_var.set(t("Bot exited unexpectedly (code {code}). See log above.", code=code))

        self.after(_POLL_INTERVAL_MS, self._poll)

    def _append_log_lines(self, lines: list[str]) -> None:
        translate = self._translate_logs_var.get()
        self._log_text.configure(state="normal")
        catalog_line_seen = False
        for line in lines:
            # Checked on the raw (untranslated) line on purpose -- the
            # "Translate logs" checkbox can replace this exact substring,
            # and the strip should refresh regardless of that toggle.
            if "Catalog:" in line or "Catalog going into" in line:
                catalog_line_seen = True
            shown = translate_log_line(line) if translate else line
            self._log_text.insert("end", shown + "\n")

        total = int(self._log_text.index("end-1c").split(".")[0])
        if total > _MAX_LOG_LINES:
            self._log_text.delete("1.0", f"{total - _MAX_LOG_LINES + 1}.0")

        if self._autoscroll_var.get():
            self._log_text.see("end")
        self._log_text.configure(state="disabled")

        if catalog_line_seen:
            self._refresh_outcome_strip()

    def _refresh_outcome_strip(self) -> None:
        """Compact visual strip: the last _OUTCOME_STRIP_LIMIT catalog
        entries as colored up/down glyphs with a short (time-only, ET)
        timestamp -- see trading/outcome_catalog/ui_snapshot.py for why
        this reads a small dedicated file instead of the log panel's
        own (possibly-translated) text.
        """
        for cell in self._outcome_cells:
            cell.destroy()
        self._outcome_cells = []

        entries = load_outcome_catalog_snapshot()
        for end_ts, outcome in entries:
            cell = ttk.Frame(self._outcome_strip)
            cell.pack(side="left", padx=4)
            glyph_label = tk.Label(
                cell,
                text=_OUTCOME_GLYPHS[outcome],
                fg=_OUTCOME_COLORS[outcome],
                font=("Segoe UI", 16, "bold"),
            )
            glyph_label.pack()
            time_text = datetime.fromtimestamp(end_ts, tz=_EASTERN).strftime("%H:%M")
            ttk.Label(cell, text=time_text, foreground="#555555").pack()
            self._outcome_cells.append(cell)
