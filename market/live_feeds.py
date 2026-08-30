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
    # Best bid on the *next* window's Up/Down order books, polled while
    # the current window is still running -- what strategies/
    # nastradamus.py watches (Polymarket opens next-window betting ahead
    # of the boundary, so early bids there already lean toward a side).
    # Unlike UP_BEST_ASK/DOWN_BEST_ASK, the tokens this polls aren't the
    # current session's own up_token_id/down_token_id -- market/
    # listeners.py::run_next_market_book_listener resolves the next
    # window's own tokens itself (a separate Gamma lookup, independent of
    # bot/runner.py's own next-window prep task, which exists for anchor-
    # price boundary capture and isn't threaded into a running session).
    NEXT_MARKET_BOOK = "next_market_book"
    # Live Up/Down best-ask prices for one or more *other* configured
    # markets, in their own currently-running window -- not this session's
    # own market, and not the next window of it (that's NEXT_MARKET_BOOK
    # above). What strategies/chess.py watches (a "king" market's price is
    # the trigger; the strategy's own market is a "pawn" it trades). Which
    # market_key(s) to watch isn't part of this enum -- a strategy declares
    # that separately via BaseStrategy.peer_market_keys (see strategies/
    # base.py), since a plain LiveFeed member carries no parameters.
    # market/market_book_hub.py::MarketBookHub is the shared, ref-counted
    # connection every subscriber (any bot watching the same peer market_key)
    # shares, the same recipe market/rtds_hub.py::RTDSHub already uses for
    # shared price data.
    PEER_MARKET_BOOK = "peer_market_book"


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
