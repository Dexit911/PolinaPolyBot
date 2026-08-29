"""LiveLossGuard: one wallet's own "stop risking real money" breaker.

Every bot fans its trades out across every enabled wallet (see trading/
profiles.py), each with its own TradeExecutor (see trading/execution.py),
so a losing streak while trading real money isn't a per-bot concern the
way BotInstance.max_consecutive_losses is -- it's a property of that one
wallet, independent of every other wallet's own streak. One guard per
enabled wallet, constructed once by bot/supervisor.py alongside that
wallet's own BalanceService/PortfolioBank (see trading/profiles.py::
ProfileRuntime), is threaded into every bot's bot/runner.py::
run_bot_loop() call.

Two ways a session's result reaches this class, both keyed by session_id
(bot/settlement.py and trading/pending_resolution.py both pass
SessionState/SessionRecord.market_slug -- unique per window per bot, since
two bots can't share a market_key, see trading/instances.py):

    record_session()   -- the one authoritative source. Fed Polymarket's
                           own Gamma-confirmed result, either immediately
                           (bot/settlement.py) or, if Gamma was still
                           lagging at settle time, later (trading/pending_
                           resolution.py's retry). This is the only method
                           that can ever reset the streak on a win, and the
                           only one whose result also drives the ledger/
                           Stats tab/Telegram notifications.
    record_fast_loss()  -- an early warning, fed by bot/runner.py from
                           trading/outcome_catalog/'s RTDS-derived outcome
                           for the window that just ended (available
                           within seconds, not Gamma's multi-minute lag --
                           see that module's own docstring for why it's
                           trustworthy: same Chainlink oracle Polymarket
                           itself resolves against). Deliberately
                           asymmetric: only ever pushes the streak toward
                           tripping *sooner*, never resets it and never
                           substitutes for record_session()'s eventual
                           Gamma-confirmed answer. The realistic failure
                           mode -- Polymarket doing a manual/dispute
                           override that RTDS's raw-price read can't see
                           coming -- can only make this trip a little too
                           early, never fail to trip on a real loss. Once
                           tripped, trip_to_paper() is one-way for the rest
                           of the run anyway (see trading/execution.py),
                           so an occasional early trip just means slightly
                           more caution, never a missed real-money loss.

_counted_session_ids makes the two paths safe together regardless of which
fires first for a given session_id: whichever runs first claims it, so
Gamma's (usually slower) confirmation of a loss record_fast_loss() already
counted is a no-op rather than double-counting the same loss. In the rare
case RTDS and Gamma disagree (Gamma says the session it flagged was
actually a win), record_session() also finds the id already claimed and
skips resetting the streak on it -- deliberately: see record_fast_loss()'s
own docstring for why leaving the streak slightly too cautious is the
correct trade-off here, not a bug to fix.

Optional: if RiskSettings.switch_to_paper_after_losses is None, or the
executor in play isn't a SwitchableExecutor (e.g. the process was started
without --live, so there's no real money at risk to begin with), every
call on this class is a no-op.
"""

from __future__ import annotations

from trading.execution import SwitchableExecutor


class LiveLossGuard:
    def __init__(
        self,
        *,
        executor: SwitchableExecutor | None,
        limit: int | None,
    ) -> None:
        self._executor = executor
        self._limit = limit
        self._consecutive_losses = 0
        # Every session_id either record_session() or record_fast_loss()
        # has already acted on -- see module docstring for why this is
        # what keeps the two paths from double-counting one real loss.
        # Grows for the life of the process, but at most one entry per
        # market window this bot trades (one every few minutes), so this
        # is not a meaningful memory concern even for a long-running bot.
        self._counted_session_ids: set[str] = set()

    def _active(self) -> bool:
        return self._limit is not None and self._executor is not None and self._executor.is_live

    def record_session(self, session_id: str, *, won: bool | None) -> None:
        """Update the streak from one session's Gamma-confirmed result.

        won=None covers both "this session never traded" and "traded but
        the outcome couldn't be resolved yet" -- bot/settlement.py's own
        _resolve_trade_result() already collapses both to None, and
        neither should move this streak, or claim session_id, either way
        (a still-pending session must remain claimable by whichever path
        -- this one, later, or record_fast_loss() -- resolves it first).
        """
        if not self._active():
            return

        if won is None:
            return

        if session_id in self._counted_session_ids:
            return
        self._counted_session_ids.add(session_id)

        if won:
            self._consecutive_losses = 0
            return

        self._bump_and_maybe_trip()

    def record_fast_loss(self, session_id: str) -> None:
        """An RTDS-derived early loss signal for session_id -- see module
        docstring for the full reasoning (asymmetric, only ever loss,
        never a win/reset).
        """
        if not self._active():
            return

        if session_id in self._counted_session_ids:
            return
        self._counted_session_ids.add(session_id)

        self._bump_and_maybe_trip()

    def _bump_and_maybe_trip(self) -> None:
        self._consecutive_losses += 1
        if self._consecutive_losses < self._limit:
            return

        reason = (
            f"{self._consecutive_losses} consecutive real-money losses reached the limit "
            f"{self._limit}"
        )
        self._executor.trip_to_paper(reason)
