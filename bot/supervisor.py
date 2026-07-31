"""Runs N bot instances (see trading/instances.py) concurrently in one
process, on one event loop, sharing one wallet.

Easy idea:
    bot/runner.py::run_bot_loop already takes everything it needs as
    parameters (market, strategy, executor, shared services) -- this
    file's only job is to build one set of those parameters per enabled
    BotInstance and run them all as sibling asyncio tasks, plus own the
    things that must be shared across all of them: trading/funds's
    BalanceService (one wallet balance), TradingSlotArbiter (one
    trading slot, priority-ordered by manifest position), and
    LiveLossGuard (one real-money losing-streak breaker, shared since
    every bot trades through the same executor), and market/
    rtds_hub.py's RTDSHub (one RTDS connection per symbol, deduplicated
    across every bot -- see market/price_service.py::PriceService, the
    adapter actually passed down to bot/runner.py). _prewarm_all_markets()
    opens every configured market's connection up front (see configs/
    market_config.py::MARKET_CONFIGS), not just the ones `instances`
    happens to trade right now.

    main.py is the only caller -- both its "real manifest" and "CLI
    override / no manifest yet" paths end up here (see trading/
    instances.py::default_instance_from_legacy_configs), so there is only
    ever one code path for running 1..N bots, not two.

Failure isolation:
    run_bot_loop() already retries ordinary session failures forever
    (network hiccups, a slow Gamma settlement, etc) -- anything that
    still escapes it is a programming error, not something to retry
    automatically (a crash loop would just hammer the exchange's APIs).
    That bot's task ends, logged loudly, and stays stopped; every other
    bot's task keeps running. If the crashed bot held the shared trading
    slot, it's released here so the roster doesn't deadlock waiting for
    a bot that will never call bot/runner.py's own release again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Sequence

from bot.logging_setup import CURRENT_BOT_ID, log_trade_event
from bot.runner import run_bot_loop
from configs.market_config import MARKET_CONFIGS, get_market_config
from market.listeners import ListenerConfig
from market.price_service import PriceService
from market.rtds_hub import RTDSHub
from strategies.candle_streak_state import state_path_for_bot
from strategies.registry import build_strategy
from trading.execution import SwitchableExecutor, TradeExecutor
from trading.funds import (
    BalanceService,
    LiveLossGuard,
    PortfolioBank,
    PortfolioBankSettings,
    TradingSlotArbiter,
)
from trading.instances import BotInstance
from trading.outcome_catalog import OutcomeCatalog
from trading.outcome_catalog.ui_snapshot import snapshot_path_for_bot
from trading.risk_rules import RiskSettings
from trading.trade_history import TradeHistory

logger = logging.getLogger(__name__)

# Spreads out each bot's startup work (most notably the one-time Gamma
# backfill in trading/outcome_catalog/backfill.py, which is itself a
# retry-forever burst of requests) instead of every bot hitting Gamma in
# the same instant.
_STARTUP_STAGGER_SECONDS = 0.5


async def run_all_bots(
    instances: Sequence[BotInstance],
    *,
    executor: TradeExecutor,
    trade_history: TradeHistory,
    risk_settings: RiskSettings,
    portfolio_bank_settings: PortfolioBankSettings,
    listener_config: ListenerConfig,
    evaluate_every_seconds: float,
    retry_seconds: float = 5.0,
    arbitration_seconds: float = 1.0,
) -> None:
    """Run every instance in `instances` (already filtered to enabled
    ones by the caller -- see trading/instances.py::enabled_instances)
    until cancelled.

    arbitration_seconds is passed straight through to TradingSlotArbiter
    -- overridable so tests don't have to wait out the real default.
    """
    if not instances:
        logger.warning("No enabled bot instances configured -- nothing to run.")
        return

    balance_service = BalanceService(executor, risk_settings)
    arbiter = TradingSlotArbiter(
        [instance.bot_id for instance in instances], arbitration_seconds=arbitration_seconds
    )
    bank = PortfolioBank(portfolio_bank_settings.starting_balance_usd)
    # Only meaningful when running live through a SwitchableExecutor (see
    # main.py::build_executor) -- constructed with executor=None otherwise,
    # which makes every record_session() call downstream a no-op.
    live_loss_guard = LiveLossGuard(
        executor=executor if isinstance(executor, SwitchableExecutor) else None,
        limit=risk_settings.switch_to_paper_after_losses,
    )
    hub = RTDSHub(listener_config=listener_config)
    price_service = PriceService(hub, listener_config=listener_config)
    await _prewarm_all_markets(hub)

    tasks = [
        asyncio.create_task(
            _run_one_bot(
                instance,
                index=index,
                executor=executor,
                trade_history=trade_history,
                arbiter=arbiter,
                balance_service=balance_service,
                bank=bank,
                listener_config=listener_config,
                price_service=price_service,
                evaluate_every_seconds=evaluate_every_seconds,
                retry_seconds=retry_seconds,
                live_loss_guard=live_loss_guard,
            ),
            name=instance.bot_id,
        )
        for index, instance in enumerate(instances)
    ]

    try:
        await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    finally:
        await hub.stop()


async def _prewarm_all_markets(hub: RTDSHub) -> None:
    """Open one shared RTDS connection per distinct rtds_symbol across
    every configured market (configs/market_config.py::MARKET_CONFIGS) --
    all 7 underlying symbols (BTC/ETH/SOL/XRP/BNB/DOGE/HYPE), not just the
    ones this roster's `instances` currently trade. RTDSHub.subscribe()
    already dedups by rtds_symbol (btc-5m and btc-15m share one
    connection), so looping every market entry here, rather than a
    separately-maintained distinct-symbol list, can't drift out of sync
    with configs/market_config.py.

    Pinned for the life of the process -- these SymbolFeed handles are
    deliberately never unsubscribed, so every symbol's price data keeps
    flowing continuously instead of a connection only opening once some
    bot's session happens to need it, and a bot newly enabled on an
    already-known symbol sees live data immediately rather than waiting
    out a fresh connect. hub.stop() (see run_all_bots' finally) tears
    every connection down at shutdown regardless.
    """
    for market_config in MARKET_CONFIGS.values():
        await hub.subscribe(market_config)


async def _run_one_bot(
    instance: BotInstance,
    *,
    index: int,
    executor: TradeExecutor,
    trade_history: TradeHistory,
    arbiter: TradingSlotArbiter,
    balance_service: BalanceService,
    bank: PortfolioBank,
    listener_config: ListenerConfig,
    price_service: PriceService,
    evaluate_every_seconds: float,
    retry_seconds: float,
    live_loss_guard: LiveLossGuard,
) -> None:
    # Set once, at the very start of this bot's own task -- every log
    # line this bot's run_bot_loop() (and anything it awaits: its own
    # background prep task via create_task, its executor calls via
    # to_thread) produces from here on is tagged with this id, with no
    # parameter threading (see bot/logging_setup.py's module docstring).
    CURRENT_BOT_ID.set(instance.bot_id)

    if index > 0:
        await asyncio.sleep(index * _STARTUP_STAGGER_SECONDS)

    state_path = (
        state_path_for_bot(instance.bot_id) if instance.strategy_key == "candle_streak" else None
    )
    strategy = build_strategy(
        instance.strategy_key,
        settings=instance.strategy_settings,
        state_path=state_path,
        bank=bank,
    )
    config = get_market_config(instance.market_key)
    outcome_catalog = OutcomeCatalog(market_key=config.key, window_seconds=config.window_seconds)

    try:
        await run_bot_loop(
            market_key=instance.market_key,
            strategy=strategy,
            evaluate_every_seconds=evaluate_every_seconds,
            listener_config=listener_config,
            price_service=price_service,
            executor=executor,
            trade_history=trade_history,
            outcome_catalog=outcome_catalog,
            arbiter=arbiter,
            balance_service=balance_service,
            bank=bank,
            bot_id=instance.bot_id,
            retry_seconds=retry_seconds,
            strategy_key=instance.strategy_key,
            max_consecutive_losses=instance.max_consecutive_losses,
            snapshot_path=snapshot_path_for_bot(instance.bot_id),
            live_loss_guard=live_loss_guard,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Bot %s crashed fatally; it will not restart", instance.bot_id)
        log_trade_event(
            f"Bot {instance.bot_id} crashed fatally and will not restart automatically "
            "-- check logs/debug.log and restart it manually once fixed",
            event="bot_fatal",
            level=logging.ERROR,
        )
        if arbiter.holder_id() == instance.bot_id:
            with contextlib.suppress(Exception):
                await arbiter.release(instance.bot_id)
                log_trade_event("Trading slot released", event="slot_released", reason="bot_fatal")
