"""Command-line start button for PolinaPolyBot."""

import argparse
import asyncio
import logging

from auth.clob_client import build_client
from auth.credentials import load_credentials
from bot.logging_setup import configure_logging, log_trade_event
from bot.loop import run_bot_loop
from bot.process_lock import BotAlreadyRunningError, ProcessLock
from configs.market_config import DEFAULT_MARKET_KEY, MARKET_CONFIGS, get_market_config
from configs.strategy_config import DEFAULT_STRATEGY_KEY
from configs.trading_config import DEFAULT_TRADING_SETTINGS
from market.listeners import ListenerConfig
from strategies.registry import STRATEGY_FACTORIES, build_strategy
from trading.execution import LiveExecutor, PaperExecutor, TradeExecutor
from trading.outcome_catalog import OutcomeCatalog
from trading.trade_history import load_trade_history


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--market",
        default=DEFAULT_MARKET_KEY,
        choices=sorted(MARKET_CONFIGS),
        help="Market config key to trade.",
    )
    parser.add_argument(
        "--strategy",
        default=DEFAULT_STRATEGY_KEY,
        choices=sorted(STRATEGY_FACTORIES),
        help="Strategy to run.",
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
    parser.add_argument(
        "--retry-seconds",
        type=float,
        default=5.0,
        help="How long to wait before restarting a failed market session.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help=(
            "Place real orders instead of paper trades. Requires .env "
            "credentials (see auth/setup.py). Fails immediately if "
            "credentials are missing or invalid -- does not silently fall "
            "back to paper mode."
        ),
    )
    return parser.parse_args()


def build_executor(*, live: bool) -> TradeExecutor:
    if not live:
        return PaperExecutor()

    credentials = load_credentials(".env")
    client = build_client(credentials)
    return LiveExecutor(client, DEFAULT_TRADING_SETTINGS.max_live_trade_usd)


async def main() -> None:
    """Parse CLI options, build dependencies, and start the bot loop."""
    args = parse_args()
    configure_logging(strategy_key=args.strategy)

    # Must happen before anything touches trade_history -- see
    # bot/process_lock.py for why a second concurrent instance is
    # dangerous, not just wasteful.
    lock = ProcessLock()
    try:
        lock.acquire()
    except BotAlreadyRunningError as exc:
        log_trade_event(str(exc), event="startup_blocked", level=logging.ERROR)
        raise SystemExit(1) from exc

    try:
        strategy = build_strategy(args.strategy)
        listener_config = ListenerConfig(
            order_book_poll_seconds=args.order_book_poll_seconds,
        )
        executor = build_executor(live=args.live)

        # Persisted ledger -- Stats tab only (see trading/trade_history.py).
        trade_history = load_trade_history()

        # In-memory only -- what a history-reading strategy would read (see
        # trading/outcome_catalog/). bot/loop.py only ever feeds this for
        # a strategy that actually declares LiveFeed.MARKET_HISTORY (same
        # required_live_feeds mechanism every other data need goes
        # through) -- PolinaStrategy declares it but never reads
        # market_history in evaluate() (just turns on the catalog-feeding/
        # logging side channel); CandleStreakStrategy actually reads it to
        # decide every bet. On startup, bot/loop.py also does a one-time
        # Gamma backfill (see trading/outcome_catalog/backfill.py) before
        # this builds up further from our own anchor-price captures as
        # sessions run.
        config = get_market_config(args.market)
        outcome_catalog = OutcomeCatalog(
            market_key=config.key, window_seconds=config.window_seconds
        )

        await run_bot_loop(
            market_key=args.market,
            strategy=strategy,
            evaluate_every_seconds=args.evaluate_every_seconds,
            listener_config=listener_config,
            executor=executor,
            trade_history=trade_history,
            outcome_catalog=outcome_catalog,
            retry_seconds=args.retry_seconds,
        )
    finally:
        lock.release()


if __name__ == "__main__":
    asyncio.run(main())
