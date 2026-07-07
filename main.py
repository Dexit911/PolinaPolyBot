"""Command-line runner for one Polymarket bot session.

This file is the current "start button" for the bot:
    1. Read CLI settings.
    2. Create the strategy.
    3. Start one market session.
    4. Keep restarting when the market finishes or a recoverable error happens.

Later, some of this will move into a trading/market loop. For now, keeping the
flow here makes it easier to see the whole bot lifecycle in one place.
"""

import argparse
import asyncio
import time
from collections.abc import Iterable
from datetime import datetime

from configs.markets import DEFAULT_MARKET_KEY, MARKET_CONFIGS, get_market_config
from configs.polina import DEFAULT_POLINA_SETTINGS
from market.live_feeds import DEFAULT_LIVE_FEEDS, LiveFeed
from market.listeners import ListenerConfig, start_market_listeners
from bot.session import initialize_market_state
from market.state import LiveMarketState
from strategies.polina import PolinaStrategy


def strategy_live_feeds(strategy: object) -> frozenset[LiveFeed]:
    """Ask a strategy which live feeds it needs before each heartbeat."""
    feeds: Iterable[LiveFeed] = getattr(
        strategy,
        "required_live_feeds",
        DEFAULT_LIVE_FEEDS,
    )
    return frozenset(feeds)


async def run_market_session(
    *,
    market_key: str,
    strategy: PolinaStrategy,
    evaluate_every_seconds: float,
    listener_config: ListenerConfig,
) -> None:
    """Run one market window from initial state until the market ends.

    Session setup happens once:
        - find/load the market slug
        - load price_to_beat
        - map Up/Down token IDs

    Then listeners keep LiveMarketState fresh while the heartbeat loop keeps
    creating snapshots and asking the strategy what to do.
    """
    config = get_market_config(market_key)
    required_feeds = strategy_live_feeds(strategy)

    # Fixed market data is loaded once at session start.
    # Live values start empty and are filled by the listeners below.
    live_state: LiveMarketState = await initialize_market_state(config)

    print(
        "Started market session "
        f"{live_state.market_slug} "
        f"({live_state.market_window_start} -> {live_state.market_window_end})"
    )

    # Listeners update LiveMarketState in the background:
    #   RTDS listener -> current BTC/ETH price
    #   order book updater -> Up/Down best asks
    listeners = start_market_listeners(
        live_state,
        config,
        required_feeds,
        listener_config,
    )

    try:
        waiting_reported = False

        # Heartbeat loop:
        # wait for required live data, freeze a snapshot, evaluate strategy,
        # then sleep before checking again.
        while not live_state.is_finished(int(time.time())):
            missing = live_state.missing_live_feeds(required_feeds)
            if missing:
                if not waiting_reported:
                    labels = ", ".join(feed.value for feed in missing)
                    print(f"Waiting for live data: {labels}")
                    waiting_reported = True
                await asyncio.sleep(evaluate_every_seconds)
                continue

            waiting_reported = False

            # Snapshot is frozen on purpose: the strategy sees one consistent
            # view of the market, even while listeners keep updating live_state.
            snapshot = live_state.create_snapshot(required_feeds)
            result = strategy.evaluate(snapshot)
            timestamp = datetime.now().isoformat(timespec="seconds")
            print(
                f"[{timestamp}] {result} "
                f"Current price difference: ${snapshot.price_difference} "
                f"Price to beat: ${snapshot.price_to_beat}"
            )

            await asyncio.sleep(evaluate_every_seconds)
    finally:
        # Always stop background listeners when this market session ends.
        await listeners.stop()


async def main() -> None:
    """Parse CLI options, build the strategy, and keep sessions running."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--market",
        default=DEFAULT_MARKET_KEY,
        choices=sorted(MARKET_CONFIGS),
        help="Market config key to trade.",
    )
    parser.add_argument(
        "--evaluate-every-seconds",
        type=float,
        default=4.0,
        help="How often to evaluate the strategy using the latest live state.",
    )
    parser.add_argument(
        "--order-book-poll-seconds",
        type=float,
        default=1.0,
        help="How often to refresh Up/Down best asks.",
    )
    args = parser.parse_args()

    strategy = PolinaStrategy(
        settings=DEFAULT_POLINA_SETTINGS,
    )
    listener_config = ListenerConfig(
        order_book_poll_seconds=args.order_book_poll_seconds,
    )

    # Simple always-on runner for now.
    # Later this loop can become the session-rule layer:
    #   15m -> start current market
    #   5m  -> wait for next market and prepare before start
    while True:
        try:
            await run_market_session(
                market_key=args.market,
                strategy=strategy,
                evaluate_every_seconds=args.evaluate_every_seconds,
                listener_config=listener_config,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A network/API problem should not kill the whole bot during testing.
            print(f"Market session failed; retrying soon: {exc}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
