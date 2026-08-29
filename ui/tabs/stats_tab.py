"""Stats tab: win/loss/profit-factor history, read straight from disk.

Reads trading/trade_history.py's JSONL file directly -- it never imports
bot.runner/bot.session (see ui/bot_process.py for why), and doesn't need to:
the bot subprocess is the only writer, this tab is only ever a reader (plus
the Clear button, which just deletes the file). Reload happens whenever
this tab gains focus (see App._on_tab_changed in ui/app.py), same pattern
as the config tabs picking up hand-edited files.

Per-bot filtering:
    With several bots sharing one ledger (see trading/instances.py), an
    optional bot_id restricts the summary/table to just that bot's own
    records (SessionRecord.bot_id) -- used by ui/tabs/bot_tabs.py for the
    per-bot Stats view. None (the default, and what the GLOBAL Stats tab
    always uses) shows every record from every bot, same as before
    bot identity existed. Clear history is disabled while filtered --
    trading/trade_history.py has no "delete just this bot's rows"
    operation, and wiping everyone's history to clear one bot's would be
    a bad surprise.
"""

from __future__ import annotations

import tkinter as tk
from datetime import datetime
from decimal import Decimal
from tkinter import messagebox, ttk

from trading.trade_history import (
    DEFAULT_TRADE_HISTORY_PATH,
    TradeHistory,
    clear_trade_history,
    load_trade_history,
)
from ui.i18n import t

_COLUMNS = ("time", "market", "side", "entry_price", "amount", "result", "closed_via", "pnl")


class StatsTab(ttk.Frame):
    def __init__(self, parent: tk.Widget, *, bot_id: str | None = None) -> None:
        super().__init__(parent, padding=12)
        self._bot_id = bot_id
        self._build()
        self.reload()

    def set_bot_id(self, bot_id: str | None) -> None:
        """Switch which bot this view is scoped to (None = every bot) --
        used when ui/tabs/bot_tabs.py's roster selection changes to a
        different bot, reusing the same widget instance.
        """
        self._bot_id = bot_id
        self._clear_button.configure(state="disabled" if bot_id is not None else "normal")

    def _build(self) -> None:
        summary = ttk.LabelFrame(self, text=t("Summary"))
        summary.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.columnconfigure(0, weight=1)

        self._summary_var = tk.StringVar(value="")
        ttk.Label(summary, textvariable=self._summary_var, justify="left").grid(
            row=0, column=0, sticky="w", padx=8, pady=8
        )

        controls = ttk.Frame(self)
        controls.grid(row=1, column=0, sticky="w", pady=(0, 8))
        ttk.Button(controls, text=t("Refresh"), command=self.reload).pack(side="left", padx=(0, 6))
        self._clear_button = ttk.Button(controls, text=t("Clear history"), command=self._on_clear)
        self._clear_button.pack(side="left")
        if self._bot_id is not None:
            self._clear_button.configure(state="disabled")

        table_frame = ttk.Frame(self)
        table_frame.grid(row=2, column=0, sticky="nsew")
        self.rowconfigure(2, weight=1)

        self._tree = ttk.Treeview(table_frame, columns=_COLUMNS, show="headings", height=14)
        headings = {
            "time": t("Time"),
            "market": t("Market"),
            "side": t("Side"),
            "entry_price": t("Entry price"),
            "amount": t("Amount (USD)"),
            "result": t("Result"),
            "closed_via": t("Closed via"),
            "pnl": t("P&L (USD)"),
        }
        widths = {
            "time": 125,
            "market": 190,
            "side": 50,
            "entry_price": 75,
            "amount": 85,
            "result": 70,
            "closed_via": 95,
            "pnl": 75,
        }
        for column in _COLUMNS:
            self._tree.heading(column, text=headings[column])
            self._tree.column(column, width=widths[column], anchor="w")

        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=scrollbar.set)
        self._tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

    def reload(self) -> None:
        history = load_trade_history(DEFAULT_TRADE_HISTORY_PATH)
        if self._bot_id is not None:
            history = TradeHistory(
                records=[r for r in history.records if r.bot_id == self._bot_id]
            )

        win_rate = history.win_rate
        win_rate_text = t("n/a") if win_rate is None else f"{win_rate * 100:.1f}%"
        profit_factor = history.profit_factor
        profit_factor_text = t("n/a") if profit_factor is None else f"{profit_factor:.2f}"

        self._summary_var.set(
            t(
                "Sessions seen: {sessions}    Trades placed: {trades}\n"
                "Wins: {wins}    Losses: {losses}    Win rate: {win_rate}\n"
                "Profit factor: {profit_factor}    Total P&L: ${total_pnl}",
                sessions=history.sessions_seen,
                trades=history.trades_placed,
                wins=history.win_count,
                losses=history.loss_count,
                win_rate=win_rate_text,
                profit_factor=profit_factor_text,
                total_pnl=f"{history.total_pnl_usd:.2f}",
            )
        )

        self._tree.delete(*self._tree.get_children())
        # Newest first -- what just happened is what you came to check.
        for record in reversed(history.records):
            if not record.traded:
                continue
            time_text = datetime.fromtimestamp(record.resolved_at_ms / 1000).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            # record.won is None while Gamma hasn't confirmed the real
            # outcome yet (see trading/pending_resolution.py) -- that's
            # neither a win nor a loss, and treating it as falsy here
            # used to show "LOSS" for a trade that hadn't resolved at
            # all, with a blank P&L column right next to it.
            if record.won is None:
                result_text = t("PENDING")
            else:
                result_text = t("WIN") if record.won else t("LOSS")
            # close_reason is only ever set for a position closed early by
            # its own resting sell (bot/settlement.py::settle_bracket_fill)
            # -- None means the ordinary path, held to market resolution
            # (bot/settlement.py::settle_session), including a still-
            # PENDING row that hasn't resolved yet.
            closed_via_text = {
                "take_profit": t("Take profit"),
                "stop_loss": t("Stop loss"),
            }.get(record.close_reason, t("Resolution"))
            self._tree.insert(
                "",
                "end",
                values=(
                    time_text,
                    record.market_slug,
                    record.outcome_held.value.upper() if record.outcome_held else "",
                    _format_decimal(record.entry_price),
                    _format_decimal(record.amount_usd),
                    result_text,
                    closed_via_text,
                    _format_decimal(record.pnl_usd, signed=True),
                ),
            )

    def _on_clear(self) -> None:
        if self._bot_id is not None:
            return
        if not messagebox.askyesno(
            t("Clear history"),
            t("This permanently deletes all recorded session/trade history. Continue?"),
        ):
            return
        clear_trade_history(DEFAULT_TRADE_HISTORY_PATH)
        self.reload()


def _format_decimal(value: Decimal | None, *, signed: bool = False) -> str:
    if value is None:
        return ""
    return f"{value:+.2f}" if signed else f"{value:.2f}"
