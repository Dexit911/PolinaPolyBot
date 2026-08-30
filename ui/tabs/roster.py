"""Roster: the list of configured bot instances, always visible on the
left of the main window (see ui/app.py).

Shows every bot's market/strategy/enabled state and its own P&L (plus a
TOTAL row across everyone, including legacy pre-migration ledger rows
that have no bot_id at all), and lets you select one to see its own
Settings/Logs/Stats -- the "GLOBAL" row (always first,
unselectable/unremovable) switches back to the shared settings (which
now include the no-trade Schedule -- see ui/app.py).

Row order is cosmetic only (it just staggers each bot's startup, see
bot/supervisor.py::_STARTUP_STAGGER_SECONDS) -- there is no shared
trading slot to prioritize for; every enabled wallet (ui/tabs/
wallets_tab.py) independently applies to every bot here. Add/Remove/Move
edit configs/instances.py through ui/instances_store.py; nothing here
touches the running bot process directly (see ui/bot_process.py for why
the GUI never does that).
"""

from __future__ import annotations

import tkinter as tk
from decimal import Decimal
from tkinter import messagebox, ttk

from configs.candle_streak_config import DEFAULT_CANDLE_STREAK_SETTINGS
from configs.chess_config import DEFAULT_CHESS_SETTINGS
from configs.market_config import MARKET_CONFIGS
from configs.nastradamus_config import DEFAULT_NASTRADAMUS_SETTINGS
from configs.polina_config import DEFAULT_POLINA_SETTINGS
from strategies.registry import STRATEGY_FACTORIES
from trading.instances import BotInstance, chess_instances, validate_instances
from trading.trade_history import DEFAULT_TRADE_HISTORY_PATH, load_trade_history
from ui import instances_store
from ui.i18n import t

GLOBAL_ROW_ID = "__global__"

_SETTINGS_BY_STRATEGY_KEY = {
    "polina": DEFAULT_POLINA_SETTINGS,
    "candle_streak": DEFAULT_CANDLE_STREAK_SETTINGS,
    "nastradamus": DEFAULT_NASTRADAMUS_SETTINGS,
    "chess": DEFAULT_CHESS_SETTINGS,
}


class _AddBotDialog(tk.Toplevel):
    """Modal Add dialog: bot_id, strategy, market. Settings for a newly
    added bot always start from that strategy's own DEFAULT_* template
    (see configs/*_config.py) -- editable afterward from the bot's own
    Strategy sub-tab, same as any other bot. The no-trade schedule isn't
    set here -- it's global (configs/schedule_config.py, GLOBAL tab),
    shared by every bot including this new one.

    Chess is authored king-first, not per-pawn: pick a king market (watched,
    never traded) plus one or more pawn markets (traded), and this creates
    one BotInstance per pawn behind the scenes -- see trading/instances.py::
    chess_instances() for why runtime still needs N independent bots (each
    pawn keeps its own session/window/settlement) even though you configure
    it here as one king + a pawn list. Every other strategy still picks a
    single Market like before.
    """

    def __init__(
        self,
        parent: tk.Widget,
        *,
        existing_bot_ids: set[str],
        existing_market_keys: set[str],
    ) -> None:
        super().__init__(parent)
        self.title(t("Add bot"))
        self.results: list[BotInstance] = []
        self.transient(parent)
        self.grab_set()
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self._existing_bot_ids = existing_bot_ids
        self._existing_market_keys = existing_market_keys
        self._build()

    def _build(self) -> None:
        pad = {"padx": 6, "pady": 4}

        self._bot_id_label = ttk.Label(self, text=t("Bot id"))
        self._bot_id_label.grid(row=0, column=0, sticky="w", **pad)
        self._bot_id_entry = ttk.Entry(self, width=24)
        self._bot_id_entry.grid(row=0, column=1, sticky="w", **pad)

        ttk.Label(self, text=t("Strategy")).grid(row=1, column=0, sticky="w", **pad)
        self._strategy = ttk.Combobox(
            self, values=sorted(STRATEGY_FACTORIES), width=16, state="readonly"
        )
        self._strategy.set(sorted(STRATEGY_FACTORIES)[0])
        self._strategy.bind("<<ComboboxSelected>>", lambda _e: self._on_strategy_changed())
        self._strategy.grid(row=1, column=1, sticky="w", **pad)

        # Single-market widgets (every strategy except chess).
        self._market_label = ttk.Label(self, text=t("Market"))
        self._market = ttk.Combobox(
            self, values=sorted(MARKET_CONFIGS), width=16, state="readonly"
        )
        self._market.set(sorted(MARKET_CONFIGS)[0])

        # King + pawns widgets (chess only).
        self._king_label = ttk.Label(self, text=t("King market (watched, never traded)"))
        self._king_market = ttk.Combobox(
            self, values=sorted(MARKET_CONFIGS), width=16, state="readonly"
        )
        self._king_market.set(sorted(MARKET_CONFIGS)[0])
        self._pawns_label = ttk.Label(self, text=t("Pawns (traded -- ctrl/shift-click to pick several)"))
        self._pawns_listbox = tk.Listbox(
            self, selectmode="extended", height=6, exportselection=False
        )
        for key in sorted(MARKET_CONFIGS):
            self._pawns_listbox.insert("end", key)

        self._error = ttk.Label(self, foreground="#c0392b", text="", wraplength=340)
        self._button_row = ttk.Frame(self)
        ttk.Button(self._button_row, text=t("Cancel"), command=self.destroy).pack(
            side="right", padx=4
        )
        ttk.Button(self._button_row, text=t("Add"), command=self._on_add).pack(
            side="right", padx=4
        )

        self._on_strategy_changed()

    def _on_strategy_changed(self) -> None:
        """Chess swaps the single Market picker for a king picker + a
        multi-select pawn list; every other strategy keeps the plain single
        Market picker. Re-grids the error/button rows underneath whichever
        set is showing, since they occupy a different number of rows.
        """
        pad = {"padx": 6, "pady": 4}
        is_chess = self._strategy.get() == "chess"

        self._market_label.grid_remove()
        self._market.grid_remove()
        self._king_label.grid_remove()
        self._king_market.grid_remove()
        self._pawns_label.grid_remove()
        self._pawns_listbox.grid_remove()

        if is_chess:
            self._bot_id_label.configure(text=t("Bot id prefix (default: chess)"))
            self._king_label.grid(row=2, column=0, sticky="w", **pad)
            self._king_market.grid(row=2, column=1, sticky="w", **pad)
            self._pawns_label.grid(row=3, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 0))
            self._pawns_listbox.grid(row=4, column=0, columnspan=2, sticky="w", padx=6, pady=(0, 4))
            next_row = 5
        else:
            self._bot_id_label.configure(text=t("Bot id"))
            self._market_label.grid(row=2, column=0, sticky="w", **pad)
            self._market.grid(row=2, column=1, sticky="w", **pad)
            next_row = 3

        self._error.grid(row=next_row, column=0, columnspan=2, sticky="w", **pad)
        self._button_row.grid(row=next_row + 1, column=0, columnspan=2, sticky="e", **pad)

    def _on_add(self) -> None:
        if self._strategy.get() == "chess":
            self._on_add_chess()
        else:
            self._on_add_single()

    def _on_add_single(self) -> None:
        bot_id = self._bot_id_entry.get().strip()
        if not bot_id:
            self._error.configure(text=t("Bot id is required."))
            return
        if bot_id in self._existing_bot_ids:
            self._error.configure(text=t("Bot id {bot_id!r} is already in use.", bot_id=bot_id))
            return

        strategy_key = self._strategy.get()
        instance = BotInstance(
            bot_id=bot_id,
            enabled=True,
            market_key=self._market.get(),
            strategy_key=strategy_key,
            max_consecutive_losses=None,
            strategy_settings=_SETTINGS_BY_STRATEGY_KEY[strategy_key],
        )
        try:
            validate_instances([instance])
        except (ValueError, TypeError) as exc:
            self._error.configure(text=str(exc))
            return

        self.results = [instance]
        self.destroy()

    def _on_add_chess(self) -> None:
        king_market_key = self._king_market.get()
        pawns = [self._pawns_listbox.get(i) for i in self._pawns_listbox.curselection()]

        if not pawns:
            self._error.configure(text=t("Pick at least one pawn market."))
            return
        if king_market_key in pawns:
            self._error.configure(text=t("The king market can't also be one of its own pawns."))
            return

        prefix = self._bot_id_entry.get().strip() or "chess"
        instances = chess_instances(
            king_market_key=king_market_key,
            pawns=pawns,
            settings=DEFAULT_CHESS_SETTINGS,
            bot_id_prefix=prefix,
        )

        duplicate_bot_ids = {i.bot_id for i in instances} & self._existing_bot_ids
        if duplicate_bot_ids:
            self._error.configure(
                text=t(
                    "Bot id(s) already in use: {ids}",
                    ids=", ".join(sorted(duplicate_bot_ids)),
                )
            )
            return
        duplicate_markets = set(pawns) & self._existing_market_keys
        if duplicate_markets:
            self._error.configure(
                text=t(
                    "Market(s) already traded by another bot: {markets}",
                    markets=", ".join(sorted(duplicate_markets)),
                )
            )
            return

        try:
            validate_instances(instances)
        except (ValueError, TypeError) as exc:
            self._error.configure(text=str(exc))
            return

        self.results = list(instances)
        self.destroy()


class Roster(ttk.Frame):
    def __init__(self, parent: tk.Widget, *, on_selection_changed) -> None:
        """on_selection_changed(bot_id: str | None) is called whenever the
        selected row changes -- None means the GLOBAL row (or nothing
        selected).
        """
        super().__init__(parent, padding=(6, 6))
        self._on_selection_changed = on_selection_changed
        self._instances: list[BotInstance] = []
        self._build()
        self.reload()

    def _build(self) -> None:
        self._tree = ttk.Treeview(
            self, columns=("market", "strategy", "enabled", "pnl"), show="tree headings", height=16,
        )
        self._tree.heading("#0", text=t("Bot"))
        self._tree.heading("market", text=t("Market"))
        self._tree.heading("strategy", text=t("Strategy"))
        self._tree.heading("enabled", text=t("On"))
        self._tree.heading("pnl", text=t("P&L (USD)"))
        self._tree.column("#0", width=140)
        self._tree.column("market", width=80)
        self._tree.column("strategy", width=90)
        self._tree.column("enabled", width=36, anchor="center")
        self._tree.column("pnl", width=80, anchor="e")
        self._tree.pack(fill="both", expand=True)
        self._tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self._tree.bind("<Double-1>", self._on_double_click)

        button_row = ttk.Frame(self)
        button_row.pack(fill="x", pady=(6, 0))
        ttk.Button(button_row, text=t("Add..."), command=self._on_add).pack(side="left")
        ttk.Button(button_row, text=t("Remove"), command=self._on_remove).pack(side="left", padx=4)
        ttk.Button(button_row, text=t("Up"), command=lambda: self._move(-1)).pack(side="left", padx=4)
        ttk.Button(button_row, text=t("Down"), command=lambda: self._move(1)).pack(side="left")

        ttk.Label(
            self,
            text=t("Double-click a bot to toggle it on/off (takes effect on next Start)."),
            foreground="#555555",
            wraplength=220,
        ).pack(anchor="w", pady=(6, 0))

    def reload(self) -> None:
        """Re-read the manifest and the ledger's per-bot P&L. Called on
        focus (see ui/app.py) and after any Add/Remove/Move/toggle.
        """
        selected = self.selected_bot_id()
        self._instances = instances_store.load_instances()
        pnl_by_bot, untagged_total, total = _compute_pnl_by_bot(self._instances)

        self._tree.delete(*self._tree.get_children())
        self._tree.insert(
            "", "end", iid=GLOBAL_ROW_ID, text=t("GLOBAL"),
            values=("", "", "", f"{total:+.2f}"),
        )
        for instance in self._instances:
            self._tree.insert(
                "", "end", iid=instance.bot_id, text=instance.bot_id,
                values=(
                    instance.market_key,
                    instance.strategy_key,
                    "✓" if instance.enabled else "—",
                    f"{pnl_by_bot.get(instance.bot_id, Decimal('0')):+.2f}",
                ),
            )
        if untagged_total != 0:
            self._tree.insert(
                "", "end", iid="__untagged__", text=t("(untagged legacy)"),
                values=("", "", "", f"{untagged_total:+.2f}"),
            )

        target = selected or GLOBAL_ROW_ID
        if not self._tree.exists(target):
            target = GLOBAL_ROW_ID
        # selection_set() always fires <<TreeviewSelect>>, even when the
        # selection doesn't actually change -- this reload() runs on a
        # periodic timer (see ui/app.py::_poll_roster), so re-asserting
        # the same selection every tick would re-fire the event and
        # re-trigger App's notebook rebuild (_swap_notebook_tabs), which
        # resets the Notebook to its first tab -- exactly what silently
        # kicked the user back to the first tab every couple of seconds.
        # Only touch the selection when it actually needs to change.
        current = self._tree.selection()
        if not current or current[0] != target:
            self._tree.selection_set(target)

    def selected_bot_id(self) -> str | None:
        selection = self._tree.selection()
        if not selection or selection[0] in (GLOBAL_ROW_ID, "__untagged__"):
            return None
        return selection[0]

    def _on_tree_select(self, _event: object = None) -> None:
        self._on_selection_changed(self.selected_bot_id())

    def _on_double_click(self, _event: object = None) -> None:
        selection = self._tree.selection()
        if not selection or selection[0] in (GLOBAL_ROW_ID, "__untagged__"):
            return
        bot_id = selection[0]
        instance = next((i for i in self._instances if i.bot_id == bot_id), None)
        if instance is None:
            return
        instances_store.set_enabled(bot_id, not instance.enabled)
        self.reload()

    def _on_add(self) -> None:
        dialog = _AddBotDialog(
            self,
            existing_bot_ids={i.bot_id for i in self._instances},
            existing_market_keys={i.market_key for i in self._instances},
        )
        self.wait_window(dialog)
        if not dialog.results:
            return
        for instance in dialog.results:
            instances_store.upsert_instance(instance)
        self.reload()
        self._tree.selection_set(dialog.results[0].bot_id)

    def _on_remove(self) -> None:
        bot_id = self.selected_bot_id()
        if bot_id is None:
            return
        if not messagebox.askyesno(
            t("Remove bot"),
            t(
                "Remove {bot_id} from the manifest? Its own ledger history and log lines "
                "are kept, just no longer tagged to a configured bot.",
                bot_id=bot_id,
            ),
        ):
            return
        instances_store.remove_instance(bot_id)
        self.reload()

    def _move(self, delta: int) -> None:
        bot_id = self.selected_bot_id()
        if bot_id is None:
            return
        instances_store.move_instance(bot_id, delta=delta)
        self.reload()
        self._tree.selection_set(bot_id)


def _compute_pnl_by_bot(
    instances: list[BotInstance],
) -> tuple[dict[str, Decimal], Decimal, Decimal]:
    history = load_trade_history(DEFAULT_TRADE_HISTORY_PATH)
    known_bot_ids = {i.bot_id for i in instances}
    pnl_by_bot: dict[str, Decimal] = {bot_id: Decimal("0") for bot_id in known_bot_ids}
    untagged_total = Decimal("0")

    for record in history.records:
        if record.pnl_usd is None:
            continue
        if record.bot_id in known_bot_ids:
            pnl_by_bot[record.bot_id] += record.pnl_usd
        else:
            untagged_total += record.pnl_usd

    total = sum(pnl_by_bot.values(), Decimal("0")) + untagged_total
    return pnl_by_bot, untagged_total, total
