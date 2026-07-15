"""Single source of truth for "who actually won this session."

Gamma-only, deliberately -- there used to be a self-computed price-vs-
price-to-beat fallback here for when Gamma hadn't resolved a market yet,
but that traded a wrong risk for a smaller one: a *missing* outcome is
safe (callers already treat None as "not known yet, don't act"), while a
*wrong-but-confident* guessed outcome is not -- it silently corrupts
whatever reads it (trade_history's win/loss stats, or the risk circuit
breaker), since it looks exactly as valid as a real one.

So the only fallback now is time: if this returns None, the caller
(bot/settlement.py) records the session as pending, and trading/pending_
resolution.py retries it later, once Gamma has actually settled. See
trading/trade_history.py::update_resolved_outcome for how a pending record
gets fixed in place once that happens.
"""

from __future__ import annotations

import aiohttp

from market.api import REQUEST_TIMEOUT
from market.gamma import get_resolved_outcome
from strategies.types import Outcome


async def resolve_session_outcome(*, market_slug: str) -> Outcome | None:
    """Resolve which side actually won, via Polymarket's own settlement.
    Returns None if Gamma hasn't resolved this market yet -- callers must
    treat that as "not yet known" and retry later (trading/pending_
    resolution.py), never as a signal to guess.
    """
    try:
        async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
            return await get_resolved_outcome(session, market_slug)
    except Exception:
        return None


