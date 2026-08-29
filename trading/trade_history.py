"""Cross-session trade history: one record per finished session, persisted
to disk, with win/loss/profit-factor stats derived from it on demand.

Separate from RiskState (trading/risk_state.py) on purpose -- that object
exists to gate whether the loop may start another session (consecutive-
loss circuit breaker) and never needs to remember individual trades. This
module has a different job: give a durable, readable history a person (or
the Tk UI, running in a separate process -- see ui/bot_process.py) can look
back over and total up. Neither module reads from or writes to the other.

Persisted as one JSON object per line in a .jsonl file so it survives bot
restarts and can be read by another process without any shared in-memory
state -- the same reason bot/logging_setup.py's trade log is a plain file.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path

from strategies.types import Outcome

DEFAULT_TRADE_HISTORY_PATH = Path("logs") / "trade_history.jsonl"

# How many times to retry the final rename in _rewrite_ledger() below on a
# transient PermissionError before giving up.
_REPLACE_RETRY_ATTEMPTS = 5
_REPLACE_RETRY_DELAY_SECONDS = 0.2


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """One finished market session -- traded or not.

    traded=False sessions carry no entry/outcome fields; they only count
    toward sessions_seen (e.g. the strategy saw no signal, or session
    rules blocked it). This is what lets "how many sessions ran" and "how
    many actually traded" be two different, both-derivable numbers.

    bot_id/strategy_key/market_key/record_id identify which bot instance
    (see trading/instances.py) produced this record, for a multi-bot
    process sharing one ledger -- e.g. the Stats tab filtering to one
    bot, or trading/pending_resolution.py only retrying its own bot's
    pending records. All default to None so a JSONL line written before
    bot identity existed still loads (see from_json_dict) -- shown as
    "(untagged)" by the UI, matched only by legacy fallback paths.
    record_id is a per-record unique id (a bot always fills it in for new
    records); it's what update_resolved_outcome() matches on so that two
    bots trading the same-templated slug (impossible today, since markets
    are unique per bot, but not a given forever) can never resolve each
    other's rows.
    """

    market_slug: str
    resolved_at_ms: int
    traded: bool
    outcome_held: Outcome | None = None
    resolved_outcome: Outcome | None = None
    won: bool | None = None
    entry_price: Decimal | None = None
    amount_usd: Decimal | None = None
    pnl_usd: Decimal | None = None
    bot_id: str | None = None
    strategy_key: str | None = None
    market_key: str | None = None
    record_id: str | None = None
    # Which wallet this record's fill belongs to (see trading/profiles.py)
    # -- None for a traded=False row (nobody filled) and for any record
    # written before per-wallet execution existed, same optional/backward-
    # compatible pattern as bot_id. A signal that fills on N wallets
    # produces N records sharing the same market_slug/resolved_outcome but
    # each with its own profile_id/entry_price/amount_usd/pnl_usd.
    profile_id: str | None = None
    # When the trade actually fired (EntryContext.entered_at_ms), as opposed
    # to resolved_at_ms above (when this session's outcome was settled --
    # up to a full window later). None for traded=False rows and any record
    # written before this field existed. This is the timestamp to bucket by
    # hour/day-of-week when analyzing when trading is most active --
    # resolved_at_ms is systematically late for that by however long the
    # session window ran after entry.
    entered_at_ms: int | None = None
    # The price a resting sell (take-profit/stop-loss, see trading/orders/
    # bracket.py) actually closed this position at -- None for every
    # record that closes the ordinary way, by market resolution. Set
    # together with close_reason by bot/settlement.py::settle_bracket_fill;
    # both stay None for every record written before this existed.
    exit_price: Decimal | None = None
    # "take_profit" / "stop_loss" for a record closed by
    # settle_bracket_fill(); None for a record closed by market
    # resolution (the ordinary path, bot/settlement.py::settle_session) or
    # a traded=False row. This is what pending_records() below checks
    # instead of resolved_outcome -- a bracket-closed record's
    # resolved_outcome stays None forever (it never needs Gamma), so
    # without this it would look pending forever to trading/pending_
    # resolution.py.
    close_reason: str | None = None

    def to_json_dict(self) -> dict[str, object]:
        return {
            "market_slug": self.market_slug,
            "resolved_at_ms": self.resolved_at_ms,
            "traded": self.traded,
            "outcome_held": self.outcome_held.value if self.outcome_held else None,
            "resolved_outcome": (
                self.resolved_outcome.value if self.resolved_outcome else None
            ),
            "won": self.won,
            "entry_price": str(self.entry_price) if self.entry_price is not None else None,
            "amount_usd": str(self.amount_usd) if self.amount_usd is not None else None,
            "pnl_usd": str(self.pnl_usd) if self.pnl_usd is not None else None,
            "bot_id": self.bot_id,
            "strategy_key": self.strategy_key,
            "market_key": self.market_key,
            "record_id": self.record_id,
            "profile_id": self.profile_id,
            "entered_at_ms": self.entered_at_ms,
            "exit_price": str(self.exit_price) if self.exit_price is not None else None,
            "close_reason": self.close_reason,
        }

    @staticmethod
    def from_json_dict(data: dict[str, object]) -> "SessionRecord":
        def _decimal(key: str) -> Decimal | None:
            value = data.get(key)
            return None if value is None else Decimal(str(value))

        def _optional_str(key: str) -> str | None:
            value = data.get(key)
            return None if value is None else str(value)

        outcome_held = data.get("outcome_held")
        resolved_outcome = data.get("resolved_outcome")
        entered_at_ms = data.get("entered_at_ms")
        return SessionRecord(
            market_slug=str(data["market_slug"]),
            resolved_at_ms=int(data["resolved_at_ms"]),
            traded=bool(data["traded"]),
            outcome_held=Outcome(outcome_held) if outcome_held else None,
            resolved_outcome=Outcome(resolved_outcome) if resolved_outcome else None,
            won=data.get("won"),
            entry_price=_decimal("entry_price"),
            amount_usd=_decimal("amount_usd"),
            pnl_usd=_decimal("pnl_usd"),
            bot_id=_optional_str("bot_id"),
            strategy_key=_optional_str("strategy_key"),
            market_key=_optional_str("market_key"),
            record_id=_optional_str("record_id"),
            profile_id=_optional_str("profile_id"),
            entered_at_ms=None if entered_at_ms is None else int(entered_at_ms),
            exit_price=_decimal("exit_price"),
            close_reason=_optional_str("close_reason"),
        )


def compute_pnl_usd(*, entry_price: Decimal, amount_usd: Decimal, won: bool) -> Decimal:
    """Estimate P&L for one binary-outcome share purchase.

    A winning share redeems for $1; a losing share redeems for $0. Buying
    amount_usd worth of shares at entry_price gets amount_usd/entry_price
    shares, so a win nets amount_usd * (1/entry_price - 1); a loss forfeits
    the whole stake. Exact for a live trade, since entry_price there is the
    real fill price Polymarket reported back (see trading/session_state.py::
    EntryContext); still an estimate for paper trades, which have no real
    fill to read.
    """
    if not won:
        return -amount_usd
    if entry_price <= 0:
        return -amount_usd
    return amount_usd * (Decimal(1) / entry_price - Decimal(1))


def compute_pnl_usd_from_exit(
    *, entry_price: Decimal, exit_price: Decimal, amount_usd: Decimal
) -> Decimal:
    """P&L for a position closed by selling back on the open market
    (trading/orders/bracket.py's take-profit/stop-loss legs) instead of
    holding to resolution -- unlike compute_pnl_usd's binary $1/$0
    redemption, the payoff here is just the raw price move: amount_usd
    worth of shares bought at entry_price is amount_usd/entry_price
    shares, sold at exit_price for amount_usd/entry_price * exit_price,
    net amount_usd * (exit_price/entry_price - 1).
    """
    if entry_price <= 0:
        return -amount_usd
    return amount_usd * (exit_price / entry_price - Decimal(1))


@dataclass(slots=True)
class TradeHistory:
    """All finished sessions seen so far, plus stats derived from them.

    Stats are computed fresh from `records` every time they're read --
    nothing is cached or kept in sync separately, so there's only ever one
    source of truth (the list itself).
    """

    records: list[SessionRecord] = field(default_factory=list)

    @property
    def sessions_seen(self) -> int:
        return len(self.records)

    @property
    def trades_placed(self) -> int:
        return sum(1 for r in self.records if r.traded)

    @property
    def win_count(self) -> int:
        return sum(1 for r in self.records if r.won is True)

    @property
    def loss_count(self) -> int:
        return sum(1 for r in self.records if r.won is False)

    @property
    def win_rate(self) -> Decimal | None:
        """Wins / (wins + losses) -- deliberately not wins / trades_placed:
        a trade still awaiting Gamma confirmation (won is None, see
        trading/pending_resolution.py) is neither a win nor a loss yet,
        and counting it in the denominator would silently dilute the
        rate with something that hasn't resolved at all.
        """
        resolved = self.win_count + self.loss_count
        return None if resolved == 0 else Decimal(self.win_count) / Decimal(resolved)

    @property
    def total_pnl_usd(self) -> Decimal:
        return sum(
            (r.pnl_usd for r in self.records if r.pnl_usd is not None), Decimal(0)
        )

    @property
    def profit_factor(self) -> Decimal | None:
        """Gross profit / gross loss across all resolved trades.

        None when there are no losses yet (undefined ratio) -- callers
        should display that as "n/a", not infinity or zero.
        """
        gross_profit = sum(
            (r.pnl_usd for r in self.records if r.pnl_usd is not None and r.pnl_usd > 0),
            Decimal(0),
        )
        gross_loss = sum(
            (-r.pnl_usd for r in self.records if r.pnl_usd is not None and r.pnl_usd < 0),
            Decimal(0),
        )
        return None if gross_loss == 0 else gross_profit / gross_loss

    def add(self, record: SessionRecord, *, path: Path = DEFAULT_TRADE_HISTORY_PATH) -> None:
        self.records.append(record)
        append_session_record(record, path=path)


def load_trade_history(path: Path = DEFAULT_TRADE_HISTORY_PATH) -> TradeHistory:
    """Load all previously recorded sessions from disk, if any.

    Corrupt or unreadable lines are skipped rather than failing the whole
    load -- one bad line (e.g. a truncated write from a hard-killed
    process) shouldn't erase the rest of the history.
    """
    if not path.exists():
        return TradeHistory()

    records: list[SessionRecord] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            records.append(SessionRecord.from_json_dict(json.loads(stripped)))
        except (json.JSONDecodeError, KeyError, ValueError, TypeError):
            continue
    return TradeHistory(records=records)


def append_session_record(
    record: SessionRecord, *, path: Path = DEFAULT_TRADE_HISTORY_PATH
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record.to_json_dict()) + "\n")


def clear_trade_history(path: Path = DEFAULT_TRADE_HISTORY_PATH) -> None:
    """Delete all recorded history (the Stats tab's Clear button)."""
    if path.exists():
        path.unlink()


def _rewrite_ledger(records: list[SessionRecord], path: Path) -> None:
    """Atomically replace the whole ledger file with `records`.

    Used by update_resolved_outcome() below -- there's no way to edit one
    line of a JSONL file in place, so this is the atomic temp-file-then-
    replace sequence (same one ui/config_writer.py::write_config_file
    uses). Only ever called from a once-per-loop-iteration path, never a
    hot one.

    The final replace() is retried a few times on PermissionError -- on
    Windows, antivirus or cloud-sync (e.g. OneDrive, which silently syncs
    the Desktop folder by default) can briefly hold the just-closed tmp
    file for scanning/upload, surfacing as WinError 5 even though nothing
    in this process is holding it. That one-off OS hiccup used to bubble
    all the way up to bot/supervisor.py's bare except Exception and
    permanently kill the bot for the rest of the process's life; a short
    retry absorbs it instead.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record.to_json_dict()) + "\n")

    for attempt in range(_REPLACE_RETRY_ATTEMPTS):
        try:
            tmp_path.replace(path)
            return
        except PermissionError:
            if attempt == _REPLACE_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_RETRY_DELAY_SECONDS)


def pending_records(history: TradeHistory) -> list[SessionRecord]:
    """Sessions recorded without a confirmed outcome yet -- Gamma hadn't
    settled the market at the time (see trading/outcome_resolution.py).
    For trading/pending_resolution.py to retry, not a guess. Returns the
    full record (not just the slug) since a multi-bot process needs
    record.bot_id to decide which bot should retry it, and update_
    resolved_outcome() below needs the whole record to match on.

    Excludes a record with close_reason set -- that's a position closed by
    our own resting sell (bot/settlement.py::settle_bracket_fill), which
    resolved_outcome stays None for forever since it never needs Gamma;
    without this check it would look pending here forever too.
    """
    return [r for r in history.records if r.resolved_outcome is None and r.close_reason is None]


def update_resolved_outcome(
    history: TradeHistory,
    record: SessionRecord,
    resolved_outcome: Outcome,
    *,
    path: Path = DEFAULT_TRADE_HISTORY_PATH,
) -> None:
    """Fill in a previously-pending session's now-confirmed real outcome
    (see trading/pending_resolution.py), recomputing won/pnl_usd if a trade
    was placed that session. No-op if `record` isn't pending in `history`
    (already resolved, or not in the ledger at all).

    Matches by record.record_id when it has one -- the only thing that
    can't collide between two bots trading a same-templated market_slug.
    A legacy record (from before bot identity existed, record_id is None)
    is matched by market_slug instead, since that's the only identifier
    it has; this is a fallback path, not the general case.
    """
    def _matches(candidate: SessionRecord) -> bool:
        if candidate.resolved_outcome is not None:
            return False
        if record.record_id is not None:
            return candidate.record_id == record.record_id
        return candidate.record_id is None and candidate.market_slug == record.market_slug

    updated_records: list[SessionRecord] = []
    changed = False

    for candidate in history.records:
        if not _matches(candidate):
            updated_records.append(candidate)
            continue

        won = (
            None
            if candidate.outcome_held is None
            else resolved_outcome == candidate.outcome_held
        )
        pnl_usd = None
        if won is not None and candidate.entry_price is not None and candidate.amount_usd is not None:
            pnl_usd = compute_pnl_usd(
                entry_price=candidate.entry_price, amount_usd=candidate.amount_usd, won=won
            )

        updated_records.append(
            replace(candidate, resolved_outcome=resolved_outcome, won=won, pnl_usd=pnl_usd)
        )
        changed = True

    if not changed:
        return

    history.records = updated_records
    _rewrite_ledger(history.records, path)
