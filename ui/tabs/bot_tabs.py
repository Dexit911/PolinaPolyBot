"""Per-bot tab set: Settings, Logs, Stats -- shown in place of the
GLOBAL tabs when a bot is selected in the roster (see ui/app.py). The
no-trade schedule is no longer per-bot -- it's global (ui/tabs/
schedule_tab.py::ScheduleTab), shared by every bot in the manifest.

Same shape as the GLOBAL config tabs (build widgets once, reload()
re-reads from disk, Save writes back), except the "disk" here is one
BotInstance inside configs/instances.py (via ui/instances_store.py)
rather than a whole configs/*.py singleton -- and every widget has a
set_bot_id() to repoint itself at a different bot when the roster
selection changes, instead of being recreated per bot.

Stats reuses ui/tabs/stats_tab.py::StatsTab directly (it already supports
a bot_id filter) -- no separate class needed here.
"""

from __future__ import annotations

import tkinter as tk
from dataclasses import replace
from datetime import datetime
from decimal import InvalidOperation
from tkinter import ttk
from zoneinfo import ZoneInfo

from bot.heartbeat import strategy_requires_boundary_prep
from configs.candle_streak_config import DEFAULT_CANDLE_STREAK_SETTINGS
from configs.chess_config import DEFAULT_CHESS_SETTINGS
from configs.market_config import MARKET_CONFIGS, get_market_config
from configs.nastradamus_config import DEFAULT_NASTRADAMUS_SETTINGS
from configs.polina_config import DEFAULT_POLINA_SETTINGS
from configs.timeframe_config import get_timeframe_config
from strategies.candle_streak import CandleStreakSettings
from strategies.chess import ChessSettings
from strategies.nastradamus import NastradamusSettings
from strategies.polina import PolinaSettings
from strategies.registry import STRATEGY_CLASSES, STRATEGY_FACTORIES
from strategies.types import BetSizingMode, Outcome
from trading.instances import validate_instances
from trading.outcome_catalog.ui_snapshot import load_outcome_catalog_snapshot, snapshot_path_for_bot
from ui import instances_store
from ui.i18n import BET_SIZING_MODE_EN, BET_SIZING_MODE_RU, t
from ui.log_hub import LogHub, extract_bot_id
from ui.log_translate import translate_log_line
from ui.tabs._widgets import (
    StatusLabel,
    decimal_to_entry_text,
    labeled_entry,
    parse_decimal,
    parse_int,
    parse_optional_decimal,
    parse_optional_int,
)

_SETTINGS_BY_STRATEGY_KEY = {
    "polina": DEFAULT_POLINA_SETTINGS,
    "candle_streak": DEFAULT_CANDLE_STREAK_SETTINGS,
    "nastradamus": DEFAULT_NASTRADAMUS_SETTINGS,
    "chess": DEFAULT_CHESS_SETTINGS,
}

_POLINA_FIELDS = (
    ("threshold_up", "Threshold up", False),
    ("threshold_down", "Threshold down", False),
    ("min_stake_value", "Min stake value", False),
    ("max_stake_value", "Max stake value", False),
    ("trade_amount_usd", "Trade amount (USD)", False),
    ("buy_slippage", "Buy slippage", False),
    ("price_difference_slippage", "Price difference slippage", False),
)
_CANDLE_STREAK_FIELDS = (
    ("streak_length", "Streak length", True),
    ("bet_percent", "Bet percent (0-1)", False),
    ("max_doublings", "Max doublings", True),
    ("buy_slippage", "Buy slippage", False),
    ("doubling_multiplier", "Doubling multiplier", False),
)
# window_start/window_end are plain MM:SS strings, not Decimal/int -- kept
# out of this generic (name, label, is_int) shape and handled as their
# own dedicated widgets, same special-casing bet_sizing_mode/
# fixed_bet_amount already get below for candle_streak.
_NASTRADAMUS_FIELDS = (
    ("entry_threshold", "Entry threshold", False),
    ("take_profit_offset", "Take profit offset", False),
    ("stop_loss_offset", "Stop loss offset", False),
    ("amount_usd", "Trade amount (USD)", False),
)
# king_market_key/window_start/window_end are handled as their own
# dedicated widgets below (a market picker and two MM:SS entries), same
# reason nastradamus's window_start/window_end are kept out of this
# generic (name, label, is_int) shape. take_profit_offset/stop_loss_offset
# are *also* kept out -- unlike every other field here, either one can be
# blank (None = that exit leg is never placed), so they need parse_
# optional_decimal/decimal_to_entry_text instead of the generic parse_
# decimal this shape always uses.
_CHESS_FIELDS = (
    ("x", "King trigger threshold x (0-1)", False),
    ("diff", "Required pawn lag diff", False),
    ("amount_usd", "Trade amount (USD)", False),
    ("max_entries_per_session", "Max entries per session", True),
)


def _fields_for(strategy_key: str):
    if strategy_key == "polina":
        return _POLINA_FIELDS
    if strategy_key == "nastradamus":
        return _NASTRADAMUS_FIELDS
    if strategy_key == "chess":
        return _CHESS_FIELDS
    return _CANDLE_STREAK_FIELDS


class BotSettingsTab(ttk.Frame):
    """market/strategy/enabled + that strategy's own settings fields +
    this bot's own consecutive-loss limit.
    """

    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(parent, padding=12)
        self._bot_id: str | None = None
        self._entries: dict[str, ttk.Entry] = {}
        # CandleStreak-only widgets, absent from the generic _entries dict
        # since a mode picker isn't a plain decimal/int text field -- built
        # (and destroyed) alongside the rest in _rebuild_fields_frame(),
        # None whenever the selected strategy isn't candle_streak.
        self._bet_sizing_mode: ttk.Combobox | None = None
        self._fixed_bet_amount: ttk.Entry | None = None
        # Nastradamus-only: its peek window is a pair of plain MM:SS
        # strings, same reason as above -- kept out of _entries.
        self._nastradamus_window_start: ttk.Entry | None = None
        self._nastradamus_window_end: ttk.Entry | None = None
        # Chess-only: king_market_key is a market picker (not a plain
        # decimal/int field), window_start/window_end are the same MM:SS
        # pair nastradamus already has, take_profit_offset/stop_loss_offset
        # are each independently optional (blank = that leg is never
        # placed) -- all kept out of _entries.
        self._chess_king_market: ttk.Combobox | None = None
        self._chess_window_start: ttk.Entry | None = None
        self._chess_window_end: ttk.Entry | None = None
        self._chess_take_profit_offset: ttk.Entry | None = None
        self._chess_stop_loss_offset: ttk.Entry | None = None
        self._build()

    def set_bot_id(self, bot_id: str) -> None:
        self._bot_id = bot_id
        self.reload()

    def _build(self) -> None:
        top = ttk.Frame(self)
        top.grid(row=0, column=0, sticky="w", pady=(0, 8))

        ttk.Label(top, text=t("Market")).grid(row=0, column=0, sticky="w", padx=6)
        self._market = ttk.Combobox(top, values=sorted(MARKET_CONFIGS), width=14, state="readonly")
        self._market.grid(row=0, column=1, sticky="w", padx=6)

        ttk.Label(top, text=t("Strategy")).grid(row=0, column=2, sticky="w", padx=6)
        self._strategy = ttk.Combobox(
            top, values=sorted(STRATEGY_FACTORIES), width=14, state="readonly"
        )
        self._strategy.bind("<<ComboboxSelected>>", lambda _e: self._on_strategy_changed())
        self._strategy.grid(row=0, column=3, sticky="w", padx=6)

        self._enabled_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(top, text=t("Enabled"), variable=self._enabled_var).grid(
            row=0, column=4, sticky="w", padx=(12, 6)
        )

        # Read-only -- this bot's timeframe/active-window is entirely
        # implied by its Market choice above (each market key has a fixed
        # timeframe, see configs/market_config.py), not something picked
        # independently. Editing what a timeframe key itself *means*
        # (window length, active windows) is a GLOBAL Timeframes-tab
        # concern, since it applies to every bot sharing that key at once.
        self._timeframe_info_var = tk.StringVar(value="")
        ttk.Label(
            self, textvariable=self._timeframe_info_var, foreground="#555555", wraplength=560
        ).grid(row=1, column=0, sticky="w", padx=6, pady=(0, 6))

        self._max_losses = labeled_entry(self, 2, t("Max consecutive losses (blank = off)"))

        ttk.Label(self, text=t("Strategy settings"), font=("", 10, "bold")).grid(
            row=3, column=0, sticky="w", padx=6, pady=(10, 2)
        )
        self._fields_frame = ttk.Frame(self)
        self._fields_frame.grid(row=4, column=0, sticky="w")

        button_row = ttk.Frame(self)
        button_row.grid(row=5, column=0, sticky="w", pady=(10, 3))
        ttk.Button(button_row, text=t("Save"), command=self._on_save).pack(side="left", padx=(0, 6))
        ttk.Button(button_row, text=t("Reload from file"), command=self.reload).pack(side="left")
        self._status = StatusLabel(self, row=6)

        self._market.bind("<<ComboboxSelected>>", lambda _e: self._refresh_timeframe_info())

    def _rebuild_fields_frame(self) -> None:
        for child in self._fields_frame.winfo_children():
            child.destroy()
        self._entries.clear()
        self._bet_sizing_mode = None
        self._fixed_bet_amount = None
        self._nastradamus_window_start = None
        self._nastradamus_window_end = None
        self._chess_king_market = None
        self._chess_window_start = None
        self._chess_window_end = None
        self._chess_take_profit_offset = None
        self._chess_stop_loss_offset = None

        strategy_key = self._strategy.get()
        fields = _fields_for(strategy_key)
        for row, (name, label, _is_int) in enumerate(fields):
            self._entries[name] = labeled_entry(self._fields_frame, row, t(label))

        if strategy_key == "candle_streak":
            next_row = len(fields)
            ttk.Label(self._fields_frame, text=t("Bet sizing mode")).grid(
                row=next_row, column=0, sticky="w", padx=6, pady=3
            )
            self._bet_sizing_mode = ttk.Combobox(
                self._fields_frame,
                values=[BET_SIZING_MODE_RU[mode.value] for mode in BetSizingMode],
                width=21,
                state="readonly",
            )
            self._bet_sizing_mode.grid(row=next_row, column=1, sticky="w", padx=6, pady=3)
            self._fixed_bet_amount = labeled_entry(
                self._fields_frame,
                next_row + 1,
                t("Fixed bet amount (USD, if mode=fixed)"),
            )

        if strategy_key == "nastradamus":
            next_row = len(fields)
            self._nastradamus_window_start = labeled_entry(
                self._fields_frame, next_row, t("Peek window start (MM:SS, elapsed)")
            )
            self._nastradamus_window_end = labeled_entry(
                self._fields_frame, next_row + 1, t("Peek window end (MM:SS, elapsed)")
            )

        if strategy_key == "chess":
            next_row = len(fields)
            ttk.Label(self._fields_frame, text=t("King market (watched, never traded)")).grid(
                row=next_row, column=0, sticky="w", padx=6, pady=3
            )
            self._chess_king_market = ttk.Combobox(
                self._fields_frame, values=sorted(MARKET_CONFIGS), width=21, state="readonly"
            )
            self._chess_king_market.grid(row=next_row, column=1, sticky="w", padx=6, pady=3)
            self._chess_window_start = labeled_entry(
                self._fields_frame, next_row + 1, t("Peek window start (MM:SS, elapsed)")
            )
            self._chess_window_end = labeled_entry(
                self._fields_frame, next_row + 2, t("Peek window end (MM:SS, elapsed)")
            )
            self._chess_take_profit_offset = labeled_entry(
                self._fields_frame, next_row + 3, t("Take profit offset (blank = none)")
            )
            self._chess_stop_loss_offset = labeled_entry(
                self._fields_frame, next_row + 4, t("Stop loss offset (blank = none)")
            )

    def _on_strategy_changed(self) -> None:
        """Changing the picker (without Save) swaps the fields frame to
        that strategy's own defaults -- Save is what actually commits a
        strategy change for this bot.
        """
        self._rebuild_fields_frame()
        settings = _SETTINGS_BY_STRATEGY_KEY[self._strategy.get()]
        for name, _label, is_int in _fields_for(self._strategy.get()):
            value = getattr(settings, name)
            text = str(value) if is_int else decimal_to_entry_text(value)
            self._entries[name].delete(0, "end")
            self._entries[name].insert(0, text)
        if isinstance(settings, CandleStreakSettings):
            self._set_candle_streak_sizing_widgets(settings)
        if isinstance(settings, NastradamusSettings):
            self._set_nastradamus_window_widgets(settings)
        if isinstance(settings, ChessSettings):
            self._set_chess_widgets(settings)
        self._refresh_timeframe_info()

    def _set_candle_streak_sizing_widgets(self, settings: CandleStreakSettings) -> None:
        assert self._bet_sizing_mode is not None
        assert self._fixed_bet_amount is not None
        self._bet_sizing_mode.set(BET_SIZING_MODE_RU[settings.bet_sizing_mode.value])
        self._fixed_bet_amount.delete(0, "end")
        self._fixed_bet_amount.insert(0, decimal_to_entry_text(settings.fixed_bet_amount))

    def _set_nastradamus_window_widgets(self, settings: NastradamusSettings) -> None:
        assert self._nastradamus_window_start is not None
        assert self._nastradamus_window_end is not None
        self._nastradamus_window_start.delete(0, "end")
        self._nastradamus_window_start.insert(0, settings.window_start)
        self._nastradamus_window_end.delete(0, "end")
        self._nastradamus_window_end.insert(0, settings.window_end)

    def _set_chess_widgets(self, settings: ChessSettings) -> None:
        assert self._chess_king_market is not None
        assert self._chess_window_start is not None
        assert self._chess_window_end is not None
        assert self._chess_take_profit_offset is not None
        assert self._chess_stop_loss_offset is not None
        self._chess_king_market.set(settings.king_market_key)
        self._chess_window_start.delete(0, "end")
        self._chess_window_start.insert(0, settings.window_start)
        self._chess_window_end.delete(0, "end")
        self._chess_window_end.insert(0, settings.window_end)
        self._chess_take_profit_offset.delete(0, "end")
        self._chess_take_profit_offset.insert(0, decimal_to_entry_text(settings.take_profit_offset))
        self._chess_stop_loss_offset.delete(0, "end")
        self._chess_stop_loss_offset.insert(0, decimal_to_entry_text(settings.stop_loss_offset))

    def _refresh_timeframe_info(self) -> None:
        """Read-only summary of what this bot's current Market/Strategy
        picks actually resolve to -- same computation the old single-bot
        Run tab used to show (see git history), moved here since a
        timeframe is a property of the market a bot trades, not a
        process-wide setting.
        """
        market_key = self._market.get()
        if not market_key:
            self._timeframe_info_var.set("")
            return
        try:
            market = get_market_config(market_key)
            timeframe = get_timeframe_config(market.timeframe_key)
        except ValueError as exc:
            self._timeframe_info_var.set(t("Could not resolve timeframe: {exc}", exc=exc))
            return

        windows_text = ", ".join(f"{w.start}-{w.end}" for w in timeframe.active_windows)
        strategy_class = STRATEGY_CLASSES.get(self._strategy.get())
        must_prepare = not timeframe.allow_join_active_session or (
            strategy_class is not None and strategy_requires_boundary_prep(strategy_class)
        )
        join_text = (
            t("waits for the next window boundary")
            if must_prepare
            else t("may join a session already in progress")
        )
        self._timeframe_info_var.set(
            t(
                "Timeframe {key}: {window_seconds}s window, trades during elapsed "
                "{windows_text} ({join_text})",
                key=timeframe.key, window_seconds=timeframe.window_seconds,
                windows_text=windows_text, join_text=join_text,
            )
        )

    def reload(self) -> None:
        if self._bot_id is None:
            return
        instances = instances_store.load_instances()
        instance = next((i for i in instances if i.bot_id == self._bot_id), None)
        if instance is None:
            self._status.show_error(t("Bot {bot_id!r} no longer exists.", bot_id=self._bot_id))
            return

        self._market.set(instance.market_key)
        self._strategy.set(instance.strategy_key)
        self._enabled_var.set(instance.enabled)
        self._max_losses.delete(0, "end")
        if instance.max_consecutive_losses is not None:
            self._max_losses.insert(0, str(instance.max_consecutive_losses))
        self._refresh_timeframe_info()

        self._rebuild_fields_frame()
        for name, _label, is_int in _fields_for(instance.strategy_key):
            value = getattr(instance.strategy_settings, name)
            text = str(value) if is_int else decimal_to_entry_text(value)
            self._entries[name].delete(0, "end")
            self._entries[name].insert(0, text)
        if isinstance(instance.strategy_settings, CandleStreakSettings):
            self._set_candle_streak_sizing_widgets(instance.strategy_settings)
        if isinstance(instance.strategy_settings, NastradamusSettings):
            self._set_nastradamus_window_widgets(instance.strategy_settings)
        if isinstance(instance.strategy_settings, ChessSettings):
            self._set_chess_widgets(instance.strategy_settings)
        self._status.clear()

    def _on_save(self) -> None:
        if self._bot_id is None:
            return
        instances = instances_store.load_instances()
        instance = next((i for i in instances if i.bot_id == self._bot_id), None)
        if instance is None:
            self._status.show_error(t("Bot {bot_id!r} no longer exists.", bot_id=self._bot_id))
            return

        strategy_key = self._strategy.get()
        try:
            kwargs: dict[str, object] = {}
            for name, label, is_int in _fields_for(strategy_key):
                entry = self._entries[name]
                kwargs[name] = (
                    parse_int(entry.get(), t(label))
                    if is_int
                    else parse_decimal(entry.get(), t(label))
                )
            if strategy_key == "candle_streak":
                assert self._bet_sizing_mode is not None
                assert self._fixed_bet_amount is not None
                kwargs["bet_sizing_mode"] = BetSizingMode(
                    BET_SIZING_MODE_EN[self._bet_sizing_mode.get()]
                )
                kwargs["fixed_bet_amount"] = parse_optional_decimal(
                    self._fixed_bet_amount.get(), t("Fixed bet amount")
                )
            if strategy_key == "nastradamus":
                assert self._nastradamus_window_start is not None
                assert self._nastradamus_window_end is not None
                kwargs["window_start"] = self._nastradamus_window_start.get().strip()
                kwargs["window_end"] = self._nastradamus_window_end.get().strip()
            if strategy_key == "chess":
                assert self._chess_king_market is not None
                assert self._chess_window_start is not None
                assert self._chess_window_end is not None
                assert self._chess_take_profit_offset is not None
                assert self._chess_stop_loss_offset is not None
                kwargs["king_market_key"] = self._chess_king_market.get()
                kwargs["window_start"] = self._chess_window_start.get().strip()
                kwargs["window_end"] = self._chess_window_end.get().strip()
                kwargs["take_profit_offset"] = parse_optional_decimal(
                    self._chess_take_profit_offset.get(), t("Take profit offset")
                )
                kwargs["stop_loss_offset"] = parse_optional_decimal(
                    self._chess_stop_loss_offset.get(), t("Stop loss offset")
                )
            if strategy_key == "polina":
                settings = PolinaSettings(**kwargs)
            elif strategy_key == "nastradamus":
                settings = NastradamusSettings(**kwargs)
            elif strategy_key == "chess":
                settings = ChessSettings(**kwargs)
            else:
                settings = CandleStreakSettings(**kwargs)
            max_losses = parse_optional_int(self._max_losses.get(), t("Max consecutive losses"))
        except (InvalidOperation, ValueError, TypeError) as exc:
            self._status.show_error(str(exc))
            return

        updated = replace(
            instance,
            enabled=self._enabled_var.get(),
            market_key=self._market.get(),
            strategy_key=strategy_key,
            max_consecutive_losses=max_losses,
            strategy_settings=settings,
        )
        try:
            validate_instances([updated if i.bot_id == updated.bot_id else i for i in instances])
        except (ValueError, TypeError) as exc:
            self._status.show_error(str(exc))
            return

        try:
            instances_store.upsert_instance(updated)
        except OSError as exc:
            self._status.show_error(t("Could not write file: {exc}", exc=exc))
            return

        self._status.show_success(t("Saved {time}", time=f"{datetime.now():%H:%M:%S}"))


_MAX_LOG_LINES = 2000
_OUTCOME_STRIP_LIMIT = 10
_EASTERN = ZoneInfo("America/New_York")
_OUTCOME_COLORS = {Outcome.UP: "#1e8449", Outcome.DOWN: "#c0392b", Outcome.NONE: "#888888"}
_OUTCOME_GLYPHS = {Outcome.UP: "▲", Outcome.DOWN: "▼", Outcome.NONE: "?"}


class BotLogTab(ttk.Frame):
    """This bot's own log lines (filtered from the shared subprocess
    stream by its [bot_id] tag -- see ui/log_hub.py) plus its own recent-
    outcomes strip (trading/outcome_catalog/ui_snapshot.py::
    snapshot_path_for_bot).
    """

    def __init__(self, parent: tk.Widget, *, log_hub: LogHub) -> None:
        super().__init__(parent, padding=12)
        self._log_hub = log_hub
        self._bot_id: str | None = None
        # Only the currently selected notebook tab is worth spending
        # translate_log_line()/Text-widget-insert work on -- see set_active()
        # below. Starts inactive: ui/app.py only ever marks this active once
        # the Logs sub-tab is actually the one selected, and this tab isn't
        # even attached to the notebook by default (Settings is shown
        # first when a bot is selected).
        self._active = False
        self._needs_reload = True
        self._build()
        log_hub.subscribe(self._on_new_lines)

    def set_active(self, active: bool) -> None:
        """Called by ui/app.py whenever this tab becomes the one actually
        shown (active=True) or stops being shown (active=False, whether
        because another sub-tab was picked or the roster moved to a
        different bot/GLOBAL entirely). While inactive, _on_new_lines()
        below skips translating/inserting every incoming line -- there is
        nothing on screen for that work to be visible on -- and instead
        just remembers that a catch-up reload is owed, done here in one
        batched shot instead of continuously in the background.
        """
        self._active = active
        if active and self._needs_reload:
            self._reload_from_history()
            self._refresh_outcome_strip()
            self._needs_reload = False

    def set_bot_id(self, bot_id: str) -> None:
        self._bot_id = bot_id
        if self._active:
            self._reload_from_history()
            self._refresh_outcome_strip()
        else:
            self._needs_reload = True

    def _build(self) -> None:
        self._outcome_strip = ttk.Frame(self)
        self._outcome_strip.grid(row=0, column=0, sticky="w", pady=(0, 6))
        self._outcome_cells: list[ttk.Frame] = []

        options = ttk.Frame(self)
        options.grid(row=1, column=0, sticky="w")
        self._autoscroll_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(options, text=t("Autoscroll"), variable=self._autoscroll_var).pack(side="left")
        self._translate_logs_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(options, text=t("Translate logs"), variable=self._translate_logs_var).pack(
            side="left", padx=(12, 0)
        )

        text_container = ttk.Frame(self)
        text_container.grid(row=2, column=0, sticky="nsew", pady=(4, 0))
        self.rowconfigure(2, weight=1)
        self.columnconfigure(0, weight=1)
        self._log_text = tk.Text(text_container, state="disabled", wrap="none", height=20)
        scrollbar = ttk.Scrollbar(text_container, orient="vertical", command=self._log_text.yview)
        self._log_text.configure(yscrollcommand=scrollbar.set)
        self._log_text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

    def _reload_from_history(self) -> None:
        self._log_text.configure(state="normal")
        self._log_text.delete("1.0", "end")
        self._log_text.configure(state="disabled")
        matching = [
            line for line in self._log_hub.history() if extract_bot_id(line) == self._bot_id
        ]
        self._append_lines(matching[-_MAX_LOG_LINES:])

    def _on_new_lines(self, lines: list[str]) -> None:
        if self._bot_id is None:
            return
        if not self._active:
            # Nothing on screen to update -- remember to catch up (a full
            # reload from LogHub's own bounded history) once this tab is
            # actually shown again instead of translating/inserting every
            # line as it arrives for a Text widget nobody can see.
            self._needs_reload = True
            return
        matching = [line for line in lines if extract_bot_id(line) == self._bot_id]
        if not matching:
            return
        self._append_lines(matching)
        if any("Catalog:" in line or "Catalog going into" in line for line in matching):
            self._refresh_outcome_strip()

    def _append_lines(self, lines: list[str]) -> None:
        if not lines:
            return
        translate = self._translate_logs_var.get()
        shown_lines = [translate_log_line(line) if translate else line for line in lines]
        # One insert() call for the whole batch, not one per line -- each
        # Tk widget call has fixed overhead, which dominates for a several-
        # thousand-line reload.
        text = "\n".join(shown_lines) + "\n"
        self._log_text.configure(state="normal")
        self._log_text.insert("end", text)
        total = int(self._log_text.index("end-1c").split(".")[0])
        if total > _MAX_LOG_LINES:
            self._log_text.delete("1.0", f"{total - _MAX_LOG_LINES + 1}.0")
        if self._autoscroll_var.get():
            self._log_text.see("end")
        self._log_text.configure(state="disabled")

    def _refresh_outcome_strip(self) -> None:
        for cell in self._outcome_cells:
            cell.destroy()
        self._outcome_cells = []
        if self._bot_id is None:
            return

        entries = load_outcome_catalog_snapshot(snapshot_path_for_bot(self._bot_id))
        for end_ts, outcome in entries:
            cell = ttk.Frame(self._outcome_strip)
            cell.pack(side="left", padx=4)
            tk.Label(
                cell, text=_OUTCOME_GLYPHS[outcome], fg=_OUTCOME_COLORS[outcome],
                font=("Segoe UI", 16, "bold"),
            ).pack()
            time_text = datetime.fromtimestamp(end_ts, tz=_EASTERN).strftime("%H:%M")
            ttk.Label(cell, text=time_text, foreground="#555555").pack()
            self._outcome_cells.append(cell)
