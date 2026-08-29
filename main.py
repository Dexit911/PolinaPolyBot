"""Command-line start button for PolinaPolyBot."""

import argparse
import asyncio
import contextlib
import logging

from auth.clob_client import build_client
from auth.credentials import load_credentials
from bot.logging_setup import TRADE_LOGGER_NAME, configure_logging, log_trade_event
from bot.process_lock import BotAlreadyRunningError, ProcessLock
from bot.supervisor import run_all_bots
from configs.market_config import MARKET_CONFIGS
from configs.telegram_config import DEFAULT_TELEGRAM_SETTINGS
from market.listeners import ListenerConfig
from notifications.config import resolve_telegram_settings
from notifications.handler import TelegramLogHandler
from notifications.ledger_watcher import watch_trade_history
from notifications.telegram_notifier import TelegramNotifier
from strategies.registry import STRATEGY_FACTORIES
from trading.execution import LiveExecutor, PaperExecutor, SwitchableExecutor, TradeExecutor
from trading.instances import (
    BotInstance,
    default_instance_from_legacy_configs,
    enabled_instances,
    validate_instances,
)
from trading.profiles import Profile, default_profile_from_legacy_configs, enabled_profiles
from trading.trade_history import load_trade_history


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--market",
        default=None,
        choices=sorted(MARKET_CONFIGS),
        help=(
            "Run a single bot on this market instead of the configured "
            "multi-bot manifest (configs/instances.py). Passing either "
            "this or --strategy runs one bot, ignoring the manifest."
        ),
    )
    parser.add_argument(
        "--strategy",
        default=None,
        choices=sorted(STRATEGY_FACTORIES),
        help="Strategy for the single bot started by --market/--strategy.",
    )
    parser.add_argument(
        "--evaluate-every-seconds",
        type=float,
        default=0.2,
        help="How often to evaluate the strategy using the latest live state.",
    )
    parser.add_argument(
        "--order-book-poll-seconds",
        type=float,
        default=0.5,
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


def build_executor(*, live: bool, profile: Profile) -> TradeExecutor:
    if not live:
        return PaperExecutor()

    credentials = load_credentials(profile.profile_id, ".env")
    client = build_client(credentials, signature_type=profile.signature_type)
    live_executor = LiveExecutor(client, profile.max_trade_usd)
    # Wrapped even when profile.risk_settings.switch_to_paper_after_losses
    # is off -- trading/funds::LiveLossGuard (one per wallet, constructed
    # by bot/supervisor.py) is what decides whether to ever call
    # trip_to_paper(), this just makes the escape hatch available whenever
    # real money is actually at risk (never when paper).
    return SwitchableExecutor(live_executor, PaperExecutor())


def build_executors(*, live: bool, profiles: list[Profile]) -> dict[str, TradeExecutor]:
    """One executor per enabled wallet. A wallet whose credentials are
    missing/invalid under --live is dropped from the returned dict (and
    loudly logged) rather than aborting the whole run -- a different
    wallet's own bad .env entry shouldn't stop every other wallet's bots
    from trading. Only raises SystemExit if *no* wallet ends up usable
    while --live was requested, preserving today's fail-fast contract for
    the common single-wallet case.
    """
    executors: dict[str, TradeExecutor] = {}
    for profile in profiles:
        try:
            executors[profile.profile_id] = build_executor(live=live, profile=profile)
        except (FileNotFoundError, ValueError) as exc:
            log_trade_event(
                f"Wallet {profile.profile_id!r}: {exc} -- its trades will be skipped this run",
                event="wallet_credentials_missing",
                level=logging.ERROR,
                profile_id=profile.profile_id,
            )

    if live and not executors:
        log_trade_event(
            "No enabled wallet has valid --live credentials -- refusing to start.",
            event="startup_blocked",
            level=logging.ERROR,
        )
        raise SystemExit(1)

    return executors


def setup_telegram_notifications() -> TelegramNotifier | None:
    """Start the Telegram notifier and attach it to the trade log, if
    configs/telegram_config.py::DEFAULT_TELEGRAM_SETTINGS.enabled and its
    bot_token/chat_id are set. None (feature off, not an error) otherwise
    -- see notifications/config.py.

    Attaching a logging.Handler to TRADE_LOGGER_NAME is the exact extension
    point bot/logging_setup.py's own docstring describes for a future
    subscriber; nothing else about how bots run changes because of this.
    """
    telegram_settings = resolve_telegram_settings(DEFAULT_TELEGRAM_SETTINGS)
    if telegram_settings is None:
        return None

    notifier = TelegramNotifier(telegram_settings)
    notifier.start()
    logging.getLogger(TRADE_LOGGER_NAME).addHandler(TelegramLogHandler(notifier))
    return notifier


def resolve_instances(args: argparse.Namespace) -> list[BotInstance]:
    """One code path for 1..N bots: a --market/--strategy CLI override
    synthesizes a single instance and runs it through the exact same
    bot/supervisor.py as a real multi-bot manifest (see trading/
    instances.py::default_instance_from_legacy_configs), and a missing
    manifest (a pre-migration install; configs/instances.py is only ever
    created by the UI, see ui/instances_store.py) falls back to the same
    synthesis with no override at all.
    """
    if args.market is not None or args.strategy is not None:
        instance = default_instance_from_legacy_configs(
            bot_id="main", market_key=args.market, strategy_key=args.strategy
        )
        validate_instances([instance])
        return [instance]

    try:
        from configs.instances import BOT_INSTANCES
    except ImportError:
        return [default_instance_from_legacy_configs(bot_id="main")]

    return enabled_instances(BOT_INSTANCES)


def resolve_profiles() -> list[Profile]:
    """The wallet manifest -- independent of resolve_instances(), since a
    wallet is never tied to one bot (see trading/profiles.py). Falls back
    to a single synthesized "main" wallet if configs/profiles.py hasn't
    been created yet (a pre-migration install; it's only ever created by
    the UI, see ui/profiles_store.py).
    """
    try:
        from configs.profiles import PROFILES
    except ImportError:
        return [default_profile_from_legacy_configs()]

    return enabled_profiles(PROFILES)


async def main() -> None:
    """Parse CLI options, build shared dependencies, and run every
    configured bot instance until the process is cancelled.
    """
    args = parse_args()
    configure_logging()
    telegram_notifier = setup_telegram_notifications()

    # Must happen before anything touches trade_history -- see
    # bot/process_lock.py for why a second concurrent instance is
    # dangerous, not just wasteful.
    lock = ProcessLock()
    try:
        lock.acquire()
    except BotAlreadyRunningError as exc:
        log_trade_event(str(exc), event="startup_blocked", level=logging.ERROR)
        raise SystemExit(1) from exc

    ledger_watcher_task: asyncio.Task[None] | None = None
    try:
        instances = resolve_instances(args)
        profiles = resolve_profiles()
        listener_config = ListenerConfig(
            order_book_poll_seconds=args.order_book_poll_seconds,
        )
        executors = build_executors(live=args.live, profiles=profiles)
        # Wallets that failed to build an executor (see build_executors)
        # don't participate in this run's fan-out at all.
        profiles = [p for p in profiles if p.profile_id in executors]

        # Persisted ledger, shared across every bot instance -- Stats tab
        # only (see trading/trade_history.py). Each SessionRecord carries
        # its own bot_id/profile_id, so one shared file is safe with one
        # process writing it (bot/supervisor.py runs every bot on this
        # same event loop, never a second process).
        trade_history = load_trade_history()

        # Watches the same ledger file for newly-resolved trades and
        # notifies Telegram -- a separate reader, same pattern the Tk UI
        # already uses for its own process (see notifications/ledger_
        # watcher.py's own docstring). No-op background task if Telegram
        # isn't configured.
        if telegram_notifier is not None:
            ledger_watcher_task = asyncio.create_task(
                watch_trade_history(telegram_notifier, executors),
                name="telegram-ledger-watcher",
            )

        await run_all_bots(
            instances,
            profiles=profiles,
            executors=executors,
            trade_history=trade_history,
            listener_config=listener_config,
            evaluate_every_seconds=args.evaluate_every_seconds,
            retry_seconds=args.retry_seconds,
        )
    finally:
        if ledger_watcher_task is not None:
            ledger_watcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ledger_watcher_task
        if telegram_notifier is not None:
            telegram_notifier.stop()
        lock.release()


if __name__ == "__main__":
    asyncio.run(main())
