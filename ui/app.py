"""Root Tk application: ties the five tabs together.

Nothing here imports bot.loop/bot.session/trading/market/strategies for
running the bot -- only ui.bot_process, which always shells out to
main.py. See ui/bot_process.py for why.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from ui.bot_process import BotProcess
from ui.i18n import t
from ui.tabs.credentials_tab import CredentialsTab
from ui.tabs.risk_tab import RiskTab
from ui.tabs.run_tab import RunTab
from ui.tabs.schedule_tab import ScheduleTab
from ui.tabs.stats_tab import StatsTab
from ui.tabs.strategy_tab import StrategyTab
from ui.tabs.timeframe_tab import TimeframeTab


class App:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("PolinaPolyBot")
        self.root.geometry("760x680")

        self._bot_process = BotProcess()

        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True)

        self._strategy_tab = StrategyTab(notebook)
        self._risk_tab = RiskTab(notebook)
        self._schedule_tab = ScheduleTab(notebook)
        self._timeframe_tab = TimeframeTab(notebook)
        self._run_tab = RunTab(notebook, self._bot_process)
        self._credentials_tab = CredentialsTab(notebook)
        self._stats_tab = StatsTab(notebook)

        notebook.add(self._strategy_tab, text=t("Strategy"))
        notebook.add(self._risk_tab, text=t("Risk"))
        notebook.add(self._schedule_tab, text=t("Schedule"))
        notebook.add(self._timeframe_tab, text=t("Timeframes"))
        notebook.add(self._run_tab, text=t("Run"))
        notebook.add(self._credentials_tab, text=t("Credentials"))
        notebook.add(self._stats_tab, text=t("Stats"))

        # Reload each config tab's fields from disk whenever it gains focus,
        # so a hand edit made to a config file while the UI is open doesn't
        # get silently clobbered by a stale in-memory form on the next Save.
        self._reloadable_tabs = {
            self._strategy_tab: self._strategy_tab.reload,
            self._risk_tab: self._risk_tab.reload,
            self._schedule_tab: self._schedule_tab.reload,
            self._timeframe_tab: self._timeframe_tab.reload,
            self._credentials_tab: self._credentials_tab.refresh_status,
            # Not a config-editing tab, but its timeframe info display can
            # go stale after a Timeframes-tab save -- refresh here too.
            self._run_tab: self._run_tab._on_market_changed,
            # Also not config-editing -- reload so newly-finished sessions
            # from a running bot subprocess show up as soon as you look.
            self._stats_tab: self._stats_tab.reload,
        }
        notebook.bind("<<NotebookTabChanged>>", lambda _event: self._on_tab_changed(notebook))

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_tab_changed(self, notebook: ttk.Notebook) -> None:
        selected = notebook.nametowidget(notebook.select())
        reload_fn = self._reloadable_tabs.get(selected)
        if reload_fn is not None:
            reload_fn()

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
