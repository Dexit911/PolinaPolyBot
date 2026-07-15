from enum import StrEnum


class LiveFeed(StrEnum):
    CURRENT_PRICE = "current_price"
    UP_BEST_ASK = "up_best_ask"
    DOWN_BEST_ASK = "down_best_ask"
    # Unlike the three above, nothing polls this continuously and
    # market/listeners.py::start_market_listeners has no case for it on
    # purpose -- it's set once per session, not updated intra-window (see
    # market/state.py::MarketSnapshot.market_history). Declaring it here
    # anyway, rather than inventing a separate flag, is what lets any
    # strategy that needs recent resolved outcomes say so through the same
    # mechanism every other data need already goes through -- bot/runner.py
    # checks this to decide whether to feed trading/outcome_catalog/catalog.py's
    # OutcomeCatalog at all for the active strategy. PolinaStrategy
    # declares this today (see strategies/polina.py).
    MARKET_HISTORY = "market_history"


DEFAULT_LIVE_FEEDS = frozenset(
    {

        LiveFeed.CURRENT_PRICE,
        LiveFeed.UP_BEST_ASK,
        LiveFeed.DOWN_BEST_ASK,
    }
)

# Feeds that need a real anchor price at a window's own exact start --
# dropping into a session already in progress (see TimeframeConfig.
# allow_join_active_session) means missing that instant entirely, which
# breaks trading/outcome_catalog/catalog.py's pairing math (two consecutive
# anchor prices resolve the window between them; a missing one just
# looks like a gap). Currently just MARKET_HISTORY, but declared as its
# own set -- not folded into an if-feed-is-X check anywhere -- so a
# future feed with the same requirement only needs to be added here;
# see bot/heartbeat.py::strategy_requires_boundary_prep() and bot/
# session.py::initialize_market_state()'s require_boundary_prep param.
FEEDS_REQUIRING_BOUNDARY_PREP = frozenset({LiveFeed.MARKET_HISTORY})
