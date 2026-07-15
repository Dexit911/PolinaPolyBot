"""In-memory catalog of resolved outcomes for the one market a running bot
process is trading -- fed from two independent sources, kept clearly
tagged so neither is ever confused for the other (see OutcomeSource):

    - Our own boundary-synced anchor-price captures (record_anchor_price()):
      no Gamma dependency, no wait on Polymarket's own (slow, variable)
      settlement. See below for how.
    - A one-time Gamma backfill at process startup (seed_gamma_backfill(),
      written by trading/outcome_catalog/backfill.py), since RTDS can't
      answer for an instant nobody was listening at -- there's no live
      anchor capture for windows before this process existed. Real ground
      truth, but a static snapshot: never updated again after startup.

Easy idea:
    Every "up or down" market here resolves on one rule: the price at the
    end of the window compared to the price at the beginning. One
    window's end is the exact same instant as the next window's start,
    and we already capture that instant precisely via RTDS for our own
    price_to_beat (see market/price_to_beat.py::get_price_to_beat_from_
    rtds) -- so two consecutive anchor captures fully determine the
    outcome of the window between them, using the same Chainlink oracle
    stream Polymarket itself resolves against.

Why this is a different (and faster) thing from Gamma resolution:
    trading/outcome_resolution.py::resolve_session_outcome() stays the
    *only* source of truth for whether a bet this bot actually placed
    won or lost -- real money, must match Polymarket's own settlement
    exactly, never guessed at. This catalog answers a different question
    -- "what happened in recent windows" -- feeding a strategy's own
    decision of whether to bet at all, where a fast, same-oracle
    approximation is a reasonable trade for not waiting on Gamma's lag.

Each computed outcome keeps the start_ts of the window it belongs to, not
just the newest one -- not read by any strategy today, but it's what
would let a future one-off tool walk back through recent entries and
cross-check each one against trading/outcome_resolution.py's Gamma
answer for that same window, to build real evidence on how often (if
ever) the two disagree, rather than just assuming.

A window whose real outcome can't be determined (this process missed
its anchor capture, or the one before it -- see record_anchor_price())
still gets an entry, Outcome.NONE, rather than being left out. A
strategy reading recent(N, ...) always gets N answers for the N windows
immediately before it, never a shorter or shifted list because of a gap
it doesn't know happened.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Sequence

from strategies.types import Outcome


class OutcomeSource(StrEnum):
    """Which mechanism produced a catalog entry -- see module docstring."""

    RTDS = "rtds"
    GAMMA = "gamma"


@dataclass(slots=True)
class OutcomeCatalog:
    market_key: str
    window_seconds: int
    # (start_ts, outcome, source) tuples, oldest first.
    _entries: list[tuple[int, Outcome, OutcomeSource]] = field(default_factory=list)
    # start_ts of the most recent window whose outcome has actually been
    # appended to `_entries` -- one window_seconds *behind*
    # _pending_anchor_start_ts, since a window's outcome only becomes
    # knowable once the *next* window's anchor price arrives.
    _last_resolved_start_ts: int | None = field(default=None, repr=False)
    # The most recent anchor price seen, waiting for the next one to
    # arrive so the window between them can be resolved. Only ever set by
    # record_anchor_price() -- seed_gamma_backfill() never touches this,
    # since it has outcomes, not raw anchor prices, to work with.
    _pending_anchor_start_ts: int | None = field(default=None, repr=False)
    _pending_anchor_price: Decimal | None = field(default=None, repr=False)

    @property
    def outcomes(self) -> list[Outcome]:
        """Just the outcomes, oldest first -- for callers that don't care
        which window each one belongs to or where it came from (see
        recent_with_start_ts() / all_with_start_ts() for the ones that do).
        """
        return [outcome for _, outcome, _ in self._entries]

    def seed_gamma_backfill(
        self, entries: Sequence[tuple[int, Outcome]]
    ) -> None:
        """One-time startup seed from Polymarket's own settlement (see
        trading/outcome_catalog/backfill.py::backfill_outcome_catalog) --
        entries are (start_ts, outcome) pairs, oldest first, for the
        windows immediately before whatever session is about to run.

        Must be called before this catalog has resolved anything itself
        (raises RuntimeError otherwise) -- this is a one-time seed, not a
        merge. Deliberately does not check _pending_anchor_start_ts: for a
        timeframe with a live RTDS anchor-capture path (currently 5m),
        that may already be set by the current session's own anchor
        capture, which happens moments earlier in the same
        initialize_market_state() call -- unrelated to what this seeds.
        Tags every entry OutcomeSource.GAMMA and leaves
        _pending_anchor_start_ts untouched, so record_anchor_price()'s own
        live chain (if this timeframe has one) continues seamlessly from
        exactly where this backfill left off.
        """
        if self._entries or self._last_resolved_start_ts is not None:
            raise RuntimeError(
                "seed_gamma_backfill() called on a catalog that has "
                "already resolved something -- this is a one-time "
                "startup seed, not a merge"
            )
        if not entries:
            return
        self._entries.extend(
            (start_ts, outcome, OutcomeSource.GAMMA) for start_ts, outcome in entries
        )
        self._last_resolved_start_ts = entries[-1][0]

    def record_anchor_price(
        self, *, start_ts: int, price: Decimal
    ) -> tuple[tuple[int, Outcome, OutcomeSource], ...]:
        """Report one window's captured anchor price (its price_to_beat).

        If this is exactly window_seconds after the last anchor seen,
        that previous window has just ended -- at this exact instant, by
        construction -- so its outcome is now fully known: UP if this new
        price is >= the previous anchor, DOWN otherwise (the same rule
        the market itself resolves on).

        If it's not exactly adjacent (a gap -- e.g. this process missed
        one or more boundaries), there's no way to know what actually
        happened in those windows -- but a strategy reading recent
        history still needs one value per window; silently leaving a
        hole would just shift older, unrelated entries into its "most
        recent N" instead, which is worse than being explicit about not
        knowing. So every skipped window (including the last one seen
        before the gap, whose end price we now can't confirm either) is
        recorded as Outcome.NONE rather than dropped.

        Every entry this appends is tagged OutcomeSource.RTDS -- this is
        the only method that ever produces that tag.

        Returns every (start_ts, outcome, source) tuple newly added this
        call, oldest first, so the caller (bot/session/prepare.py) can log
        each one -- this class stays plain data, no logging of its own, same
        as everywhere else in this codebase.
        """
        if (
            self._pending_anchor_start_ts is not None
            and start_ts <= self._pending_anchor_start_ts
        ):
            # Same or earlier boundary already recorded -- nothing new.
            return ()

        resolved: list[tuple[int, Outcome, OutcomeSource]] = []
        if self._pending_anchor_start_ts is not None:
            if start_ts == self._pending_anchor_start_ts + self.window_seconds:
                outcome = (
                    Outcome.UP
                    if price >= self._pending_anchor_price
                    else Outcome.DOWN
                )
                resolved.append(
                    (self._pending_anchor_start_ts, outcome, OutcomeSource.RTDS)
                )
            else:
                resolved.extend(
                    (gap_start_ts, Outcome.NONE, OutcomeSource.RTDS)
                    for gap_start_ts in range(
                        self._pending_anchor_start_ts,
                        start_ts,
                        self.window_seconds,
                    )
                )

            self._entries.extend(resolved)
            self._last_resolved_start_ts = resolved[-1][0]

        self._pending_anchor_start_ts = start_ts
        self._pending_anchor_price = price
        return tuple(resolved)

    def pending_gap_start_ts_values(self) -> tuple[int, ...]:
        """start_ts of every entry still Outcome.NONE -- a missed RTDS
        anchor capture (see record_anchor_price()'s gap-filling above),
        never "not resolved yet" (an entry is only ever appended once
        both boundaries around it are already known). The only caller is
        trading/outcome_catalog/gap_repair.py, which polls each of these
        against Gamma the same way trading/pending_resolution.py retries
        an unresolved ledger record -- oldest first, same order they were
        appended in.
        """
        return tuple(
            start_ts for start_ts, outcome, _source in self._entries
            if outcome is Outcome.NONE
        )

    def repair_gap(self, *, start_ts: int, outcome: Outcome) -> bool:
        """Patch one earlier Outcome.NONE entry with the real answer, once
        trading/outcome_catalog/gap_repair.py has confirmed it via Gamma.
        Re-tags the entry OutcomeSource.GAMMA -- that's genuinely where
        the corrected answer came from, even though the slot was RTDS's
        to fill originally.

        Returns False (no-op) if start_ts isn't a currently-NONE entry --
        already repaired or never a gap -- so a caller that raced another
        repair for the same start_ts doesn't need to check first.
        """
        for index, (entry_start_ts, entry_outcome, _source) in enumerate(self._entries):
            if entry_start_ts != start_ts:
                continue
            if entry_outcome is not Outcome.NONE:
                return False
            self._entries[index] = (start_ts, outcome, OutcomeSource.GAMMA)
            return True
        return False

    def recent(self, limit: int, *, most_recent_start_ts: int) -> tuple[Outcome, ...]:
        """The last `limit` outcomes -- but only if the newest one
        resolved is actually most_recent_start_ts (the window immediately
        before whichever session is asking). Without this check, a stale
        tail left over from before a gap could be handed out as if it
        were still current.
        """
        return tuple(outcome for _, outcome in self.recent_with_start_ts(
            limit, most_recent_start_ts=most_recent_start_ts
        ))

    def recent_with_start_ts(
        self, limit: int, *, most_recent_start_ts: int
    ) -> tuple[tuple[int, Outcome], ...]:
        """Same staleness-checked window as recent(), but keeping each
        entry's window start_ts alongside its outcome -- for a future
        Gamma cross-check (see module docstring), not currently used by
        any strategy's own decision-making. Source-free on purpose: a
        strategy's decision logic doesn't need to know whether an entry
        came from Gamma or RTDS, only the outcome itself (see
        all_with_start_ts() for the source-tagged version).

        limit=0 (BaseStrategy.required_history_depth's default, for a
        strategy that never asked for history) correctly means "give me
        nothing" -- Python's own list[-0:] would otherwise silently mean
        "give me everything" (-0 == 0), which is not what a caller asking
        for zero history means.
        """
        if self._last_resolved_start_ts != most_recent_start_ts or limit <= 0:
            return ()
        return tuple((start_ts, outcome) for start_ts, outcome, _ in self._entries[-limit:])

    def all_with_start_ts(
        self, *, most_recent_start_ts: int
    ) -> tuple[tuple[int, Outcome, OutcomeSource], ...]:
        """Everything currently held, same staleness check as recent() --
        for observability (see bot/session/run.py's catalog_snapshot log),
        deliberately not bounded by any one strategy's own required_
        history_depth. Keeps the source tag, unlike recent_with_start_ts(),
        so the log can show which entries are a startup Gamma backfill
        and which are our own live RTDS computation.
        """
        if self._last_resolved_start_ts != most_recent_start_ts:
            return ()
        return tuple(self._entries)
