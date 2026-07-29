"""Root Tk application: slot-status bar + roster + tabs.

Nothing here imports bot.runner/bot.session for running the bot -- only
ui.bot_process, which always shells out to main.py. See ui/bot_process.py
for why.

Layout: a thin always-visible bar at the very top (independent of the
Roster/Notebook below it and whichever tab is selected) shows the shared
TradingSlotArbiter's current holder/waiters, derived by ui/log_hub.py
from the log stream -- see _update_slot_status(). Below that, a Roster
(ui/tabs/roster.py) always visible on the left, listing
every configured bot instance plus a GLOBAL row and each bot's own P&L.
The Notebook on the right shows one of two tab sets, swapped (via
Notebook.forget()/add(), not destroyed -- see _show_global()/_show_bot())
whenever the roster selection changes:

    - GLOBAL selected (the default): things genuinely shared across every
      bot -- Risk (wallet floor/ceiling + trade limits), Schedule (a
      blacklist or whitelist of trading windows, ui/tabs/schedule_tab.py::
      ScheduleTab -- one shared schedule for every bot, not a per-bot
      setting), Timeframes, Credentials, the merged ([bot_id]-tagged) log +
      Start/Stop control (Run), and all-bots Stats. There is deliberately
      no global Strategy tab: that used to only serve as a one-time
      template for a newly created bot and never affected an existing
      one, which was confusing -- a new bot now just starts from that
      strategy's own fixed built-in default (see ui/tabs/roster.py::
      _AddBotDialog) and you edit it immediately after, in its own tab.
    - A bot selected: that bot's own Settings/Logs/Stats (ui/tabs/
      bot_tabs.py) -- "the same interface, scoped to one bot."

Both the merged Run-tab log and any bot's own filtered Logs sub-tab read
through one ui/log_hub.py::LogHub, which is the only thing that drains
the subprocess's output_queue (see its module docstring) -- this class
owns the one after()-loop that calls LogHub.poll().
"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from ui import instances_store
from ui.bot_process import BotProcess
from ui.i18n import t
from ui.log_hub import LogHub
from ui.tabs.bot_tabs import BotLogTab, BotSettingsTab
from ui.tabs.credentials_tab import CredentialsTab
from ui.tabs.risk_tab import RiskTab
from ui.tabs.roster import Roster
from ui.tabs.run_tab import RunTab
from ui.tabs.schedule_tab import ScheduleTab
from ui.tabs.stats_tab import StatsTab
from ui.tabs.timeframe_tab import TimeframeTab

_LOG_POLL_MS = 250
_ROSTER_POLL_MS = 2000


class App:
    def __init__(self) -> None:
        instances_store.migrate_if_needed()

        self.root = tk.Tk()
        self.root.title("PolinaPolyBot")
        self.root.geometry("980x720")

        self._bot_process = BotProcess()
        self._log_hub = LogHub(self._bot_process)

        # Always-visible strip above the Roster/Notebook, independent of
        # whichever tab is selected -- "who holds the shared trading slot
        # right now" (see trading/funds::TradingSlotArbiter) is process-
        # wide state, not any one bot's own. Derived purely from the log
        # stream by ui/log_hub.py, since the arbiter itself lives inside
        # the bot subprocess and never crosses that boundary.
        top_bar = ttk.Frame(self.root)
        top_bar.pack(side="top", fill="x", padx=6, pady=(6, 0))
        self._slot_status_var = tk.StringVar(value=t("No bot is currently trading yet"))
        ttk.Label(
            top_bar, textvariable=self._slot_status_var, font=("", 10, "bold")
        ).pack(side="left")

        body = ttk.Frame(self.root)
        body.pack(fill="both", expand=True)

        self._roster = Roster(body, on_selection_changed=self._on_roster_selection_changed)
        self._roster.pack(side="left", fill="y", padx=(6, 0), pady=6)

        self._notebook = ttk.Notebook(body)
        self._notebook.pack(side="left", fill="both", expand=True, padx=6, pady=6)
        self._notebook.bind("<<NotebookTabChanged>>", lambda _e: self._on_tab_changed())

        # GLOBAL tabs -- built once, re-added to the notebook by _show_global().
        self._risk_tab = RiskTab(self._notebook)
        self._schedule_tab = ScheduleTab(self._notebook)
        self._timeframe_tab = TimeframeTab(self._notebook)
        self._run_tab = RunTab(self._notebook, self._bot_process, self._log_hub)
        self._credentials_tab = CredentialsTab(self._notebook)
        self._all_bots_stats_tab = StatsTab(self._notebook, bot_id=None)

        self._global_tabs: list[tuple[tk.Widget, str, object]] = [
            (self._risk_tab, t("Risk (global)"), self._risk_tab.reload),
            (self._schedule_tab, t("Schedule"), self._schedule_tab.reload),
            (self._timeframe_tab, t("Timeframes"), self._timeframe_tab.reload),
            (self._run_tab, t("Run"), lambda: None),
            (self._credentials_tab, t("Credentials"), self._credentials_tab.refresh_status),
            (self._all_bots_stats_tab, t("Stats (all bots)"), self._all_bots_stats_tab.reload),
        ]

        # Per-bot tabs -- also built once; set_bot_id() repoints them
        # instead of recreating a widget set per bot.
        self._bot_settings_tab = BotSettingsTab(self._notebook)
        self._bot_log_tab = BotLogTab(self._notebook, log_hub=self._log_hub)
        self._bot_stats_tab = StatsTab(self._notebook, bot_id=None)

        self._bot_tabs: list[tuple[tk.Widget, str, object]] = [
            (self._bot_settings_tab, t("Settings"), self._bot_settings_tab.reload),
            (self._bot_log_tab, t("Logs"), lambda: None),
            (self._bot_stats_tab, t("Stats"), self._bot_stats_tab.reload),
        ]

        self._reload_by_widget: dict[tk.Widget, object] = {}
        self._current_selection: str | None = "__unset__"  # sentinel, never a real bot_id
        # Whichever notebook tab is actually on screen right now -- RunTab/
        # BotLogTab use this (via set_active(), duck-typed rather than
        # imported here) to skip translating/inserting every incoming log
        # line into a Text widget nobody can currently see (see their own
        # set_active() docstrings). Every other tab just doesn't define
        # set_active, so this is a no-op for them.
        self._active_widget: tk.Widget | None = None
        self._show_global()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(_LOG_POLL_MS, self._poll_log_hub)
        self.root.after(_ROSTER_POLL_MS, self._poll_roster)

    def _swap_notebook_tabs(self, tabs: list[tuple[tk.Widget, str, object]]) -> None:
        for tab_id in self._notebook.tabs():
            self._notebook.forget(tab_id)
        self._reload_by_widget = {}
        for widget, label, reload_fn in tabs:
            self._notebook.add(widget, text=label)
            self._reload_by_widget[widget] = reload_fn
        if tabs:
            self._set_active_widget(tabs[0][0])
            tabs[0][2]()

    def _set_active_widget(self, widget: tk.Widget | None) -> None:
        """Tell whichever widget just stopped/started being the one shown
        in the notebook -- see self._active_widget's own comment. Duck-
        typed (getattr rather than isinstance) so this file doesn't need
        to import RunTab/BotLogTab just to recognize them; any tab without
        set_active is simply not interested in this and nothing happens.
        """
        if widget is self._active_widget:
            return
        if self._active_widget is not None:
            deactivate = getattr(self._active_widget, "set_active", None)
            if deactivate is not None:
                deactivate(False)
        self._active_widget = widget
        if widget is not None:
            activate = getattr(widget, "set_active", None)
            if activate is not None:
                activate(True)

    def _show_global(self) -> None:
        self._current_selection = None
        self._swap_notebook_tabs(self._global_tabs)

    def _show_bot(self, bot_id: str) -> None:
        self._current_selection = bot_id
        self._bot_settings_tab.set_bot_id(bot_id)
        self._bot_log_tab.set_bot_id(bot_id)
        self._bot_stats_tab.set_bot_id(bot_id)
        self._swap_notebook_tabs(self._bot_tabs)

    def _on_roster_selection_changed(self, bot_id: str | None) -> None:
        # Defense in depth alongside ui/tabs/roster.py::Roster.reload()'s
        # own guard: never rebuild the notebook (which resets it to its
        # first tab) unless the roster selection actually changed --
        # otherwise a periodic roster refresh re-asserting the same
        # selection would silently kick the user back to tab 1 every
        # couple of seconds.
        if bot_id == self._current_selection:
            return
        if bot_id is None:
            self._show_global()
        else:
            self._show_bot(bot_id)

    def _on_tab_changed(self) -> None:
        selection = self._notebook.select()
        if not selection:
            return
        widget = self._notebook.nametowidget(selection)
        self._set_active_widget(widget)
        reload_fn = self._reload_by_widget.get(widget)
        if reload_fn is not None:
            reload_fn()

    def _poll_log_hub(self) -> None:
        self._log_hub.poll()
        self._update_slot_status()
        self.root.after(_LOG_POLL_MS, self._poll_log_hub)

    def _update_slot_status(self) -> None:
        holder, waiters = self._log_hub.slot_status()
        if holder is None:
            self._slot_status_var.set(t("No bot is currently trading yet"))
            return
        text = t("Active: {bot_id}", bot_id=holder)
        if waiters:
            text += "   |   " + t("Waiting: {bot_ids}", bot_ids=", ".join(waiters))
        self._slot_status_var.set(text)

    def _poll_roster(self) -> None:
        self._roster.reload()
        self.root.after(_ROSTER_POLL_MS, self._poll_roster)

    def _on_close(self) -> None:
        # Blocks closing rather than offering "leave it running" -- once
        # this window is gone, nothing supervises the subprocess anymore
        # (no way to reattach and Stop it later), so an abandoned live-
        # trading run with nobody watching the log panel is worse than a
        # dialog asking you to stop it first.
        if self._bot_process.is_running():
            messagebox.showwarning(
                t("Bot is running"),
                t("Stop the bot on the Run tab before closing this window."),
            )
            return
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()
