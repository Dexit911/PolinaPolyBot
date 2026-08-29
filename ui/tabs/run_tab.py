"""Run tab: start/stop the bot subprocess (which now runs every enabled
bot from configs/instances.py, not a single picked market/strategy --
see bot/supervisor.py), and watch the merged log stream across all of them.

Market/strategy/schedule/settings are no longer picked here -- each bot
in the roster (see ui/tabs/roster.py) owns its own, edited via its
Settings/Schedule sub-tabs. This tab is the process-wide control surface:
Live checkbox, advanced CLI overrides, Start/Stop, and the merged
(unfiltered, [bot_id]-tagged) log stream via ui/log_hub.py -- one bot's
own filtered view lives on its Logs sub-tab instead (ui/tabs/bot_tabs.py::
BotLogTab), both fed from the same LogHub so the subprocess's output_queue
is only ever drained once (see ui/log_hub.py's module docstring).
"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from auth.credentials import load_credentials
from trading.profiles import enabled_profiles
from ui import profiles_store
from ui.bot_process import BotProcess
from ui.i18n import t
from ui.log_hub import LogHub
from ui.log_translate import translate_log_line

_POLL_INTERVAL_MS = 250
_MAX_LOG_LINES = 2000


class RunTab(ttk.Frame):
    def __init__(self, parent: tk.Widget, bot_process: BotProcess, log_hub: LogHub) -> None:
        super().__init__(parent, padding=12)
        self._bot_process = bot_process
        self._log_hub = log_hub
        self._state = "idle"  # idle | running | stopping
        # Same idea as ui/tabs/bot_tabs.py::BotLogTab -- only translate/
        # insert into the Text widget while this tab is actually the one
        # selected in the notebook (see ui/app.py::_set_active_widget()).
        # Starts inactive: Run isn't the first GLOBAL sub-tab shown either.
        self._active = False
        self._needs_reload = True
        self._build()
        log_hub.subscribe(self._on_new_lines)
        self.after(_POLL_INTERVAL_MS, self._poll)

    def set_active(self, active: bool) -> None:
        self._active = active
        if active and self._needs_reload:
            self._reload_from_history()
            self._needs_reload = False

    def _reload_from_history(self) -> None:
        self._log_text.configure(state="normal")
        self._log_text.delete("1.0", "end")
        self._log_text.configure(state="disabled")
        self._append_lines(self._log_hub.history()[-_MAX_LOG_LINES:])

    def _build(self) -> None:
        top = ttk.Frame(self)
        top.grid(row=0, column=0, sticky="w")

        self._live_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text=t("Live trading (real orders)"), variable=self._live_var).grid(
            row=0, column=0, sticky="w", padx=6, pady=3
        )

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

        self._status_var = tk.StringVar(
            value=t("Idle. Start runs every enabled bot in the roster.")
        )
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
        ttk.Label(log_options, text=t("Merged log (all bots)")).pack(side="left")
        self._autoscroll_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(log_options, text=t("Autoscroll"), variable=self._autoscroll_var).pack(
            side="left", padx=(12, 0)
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
        """No --market/--strategy here -- omitting both means main.py
        runs every enabled bot in configs/instances.py (see bot/
        supervisor.py). Passing either from the CLI is still supported
        for advanced/debug single-bot use, just not from this button.
        """
        argv: list[str] = []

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
            wallets = enabled_profiles(profiles_store.load_profiles())
            missing: list[str] = []
            for wallet in wallets:
                try:
                    load_credentials(wallet.profile_id, ".env")
                except (FileNotFoundError, ValueError):
                    missing.append(wallet.display_name or wallet.profile_id)

            # Block only when NO enabled wallet can trade live -- one
            # wallet missing creds among several is not fatal, main.py
            # just skips that wallet and keeps running the rest (see
            # main.py::build_executor's per-wallet isolation).
            if not wallets or len(missing) == len(wallets):
                messagebox.showerror(
                    t("Missing credentials"),
                    t(
                        "Can't start live trading: no enabled wallet has valid credentials. "
                        "Set them up in the Wallets tab first.",
                    ),
                )
                return
            if missing:
                if not messagebox.askyesno(
                    t("Some wallets missing credentials"),
                    t(
                        "These enabled wallets have no valid credentials and will be skipped: "
                        "{names}. Continue with the rest?",
                        names=", ".join(missing),
                    ),
                ):
                    return

            if not messagebox.askyesno(
                t("Confirm live trading"),
                t("This will place real orders on Polymarket. Continue?"),
            ):
                return

        self._bot_process.start(argv)
        self._set_state("running")
        display_argv = argv or [t("(configured bots)")]
        self._status_var.set(t("Running: python main.py {argv}", argv=" ".join(display_argv)))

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
        if self._state == "running" and not self._bot_process.is_running():
            code = self._bot_process.returncode()
            self._set_state("idle")
            self._status_var.set(t("Bot exited unexpectedly (code {code}). See log above.", code=code))

        self.after(_POLL_INTERVAL_MS, self._poll)

    def _on_new_lines(self, lines: list[str]) -> None:
        if not self._active:
            self._needs_reload = True
            return
        self._append_lines(lines)

    def _append_lines(self, lines: list[str]) -> None:
        if not lines:
            return
        translate = self._translate_logs_var.get()
        shown_lines = [translate_log_line(line) if translate else line for line in lines]
        # One insert() call for the whole batch, not one per line -- see
        # ui/tabs/bot_tabs.py::BotLogTab._append_lines for why.
        text = "\n".join(shown_lines) + "\n"
        self._log_text.configure(state="normal")
        self._log_text.insert("end", text)

        total = int(self._log_text.index("end-1c").split(".")[0])
        if total > _MAX_LOG_LINES:
            self._log_text.delete("1.0", f"{total - _MAX_LOG_LINES + 1}.0")

        if self._autoscroll_var.get():
            self._log_text.see("end")
        self._log_text.configure(state="disabled")
