"""Tests for bot/supervisor.py: failure isolation and shutdown across
multiple bot instances sharing one process.

Fakes out run_bot_loop/build_strategy/get_market_config/OutcomeCatalog/
snapshot_path_for_bot -- only supervisor's own task-management logic
(one task per instance, a crash doesn't take down the others, cancellation
tears everything down) is under test here, not real trading behavior.
"""

from __future__ import annotations

import asyncio
import functools
from decimal import Decimal

import bot.supervisor as supervisor_module
from bot.supervisor import run_all_bots
from configs.polina_config import DEFAULT_POLINA_SETTINGS
from configs.schedule_config import DEFAULT_SCHEDULE_CONFIG
from trading.funds import PortfolioBankSettings
from trading.instances import BotInstance
from trading.risk_rules import RiskSettings

_TEST_BANK_SETTINGS = PortfolioBankSettings(starting_balance_usd=Decimal("100"))


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


def _instance(bot_id: str, market_key: str) -> BotInstance:
    return BotInstance(
        bot_id=bot_id,
        enabled=True,
        market_key=market_key,
        strategy_key="polina",
        max_consecutive_losses=None,
        strategy_settings=DEFAULT_POLINA_SETTINGS,
        schedule=DEFAULT_SCHEDULE_CONFIG,
    )


class _FakeExecutor:
    async def get_balance_usd(self):
        return None

    async def execute(self, order):  # pragma: no cover - unused here
        raise NotImplementedError


class _FakeConfig:
    def __init__(self, key: str) -> None:
        self.key = key
        self.window_seconds = 300


class _FakeHub:
    """Stands in for market/rtds_hub.py::RTDSHub -- no real websocket
    connections, just records what it was asked to subscribe to, so
    these tests never hit the real network (see module docstring).
    """

    def __init__(self, **kwargs) -> None:
        self.subscribed_configs: list[object] = []
        self.stopped = False

    async def subscribe(self, config):
        self.subscribed_configs.append(config)
        return object()

    async def stop(self) -> None:
        self.stopped = True


def _patch_supervisor_deps(monkeypatch, run_bot_loop_fake) -> _FakeHub:
    hub = _FakeHub()
    monkeypatch.setattr(supervisor_module, "run_bot_loop", run_bot_loop_fake)
    monkeypatch.setattr(supervisor_module, "build_strategy", lambda *a, **k: object())
    monkeypatch.setattr(supervisor_module, "get_market_config", lambda key: _FakeConfig(key))
    monkeypatch.setattr(supervisor_module, "OutcomeCatalog", lambda **kwargs: object())
    monkeypatch.setattr(supervisor_module, "snapshot_path_for_bot", lambda bot_id: None)
    monkeypatch.setattr(supervisor_module, "RTDSHub", lambda **kwargs: hub)
    return hub


@async_test
async def test_one_bot_crashing_does_not_stop_the_others(monkeypatch):
    ran: list[str] = []

    async def fake_run_bot_loop(*, bot_id, arbiter, **kwargs):
        ran.append(bot_id)
        if bot_id == "crasher":
            await arbiter.try_claim(bot_id)
            raise RuntimeError("boom")
        # The healthy bot just "finishes" its run for this test.
        return

    _patch_supervisor_deps(monkeypatch, fake_run_bot_loop)

    instances = [_instance("crasher", "btc-5m"), _instance("healthy", "eth-5m")]

    await run_all_bots(
        instances,
        executor=_FakeExecutor(),
        trade_history=object(),
        risk_settings=RiskSettings(enabled=False),
        portfolio_bank_settings=_TEST_BANK_SETTINGS,
        listener_config=object(),
        evaluate_every_seconds=4.0,
        arbitration_seconds=0.01,
    )

    assert set(ran) == {"crasher", "healthy"}


@async_test
async def test_crashed_bot_releases_the_slot_it_held(monkeypatch):
    captured_arbiter = {}

    async def fake_run_bot_loop(*, bot_id, arbiter, **kwargs):
        captured_arbiter["arbiter"] = arbiter
        if bot_id == "crasher":
            await arbiter.try_claim(bot_id)
            raise RuntimeError("boom")
        return

    _patch_supervisor_deps(monkeypatch, fake_run_bot_loop)

    instances = [_instance("crasher", "btc-5m"), _instance("healthy", "eth-5m")]

    await run_all_bots(
        instances,
        executor=_FakeExecutor(),
        trade_history=object(),
        risk_settings=RiskSettings(enabled=False),
        portfolio_bank_settings=_TEST_BANK_SETTINGS,
        listener_config=object(),
        evaluate_every_seconds=4.0,
        arbitration_seconds=0.01,
    )

    assert captured_arbiter["arbiter"].holder_id() is None


@async_test
async def test_no_enabled_instances_returns_without_error(monkeypatch):
    async def fake_run_bot_loop(*, bot_id, arbiter, **kwargs):  # pragma: no cover
        raise AssertionError("should never be called")

    _patch_supervisor_deps(monkeypatch, fake_run_bot_loop)

    await run_all_bots(
        [],
        executor=_FakeExecutor(),
        trade_history=object(),
        risk_settings=RiskSettings(enabled=False),
        portfolio_bank_settings=_TEST_BANK_SETTINGS,
        listener_config=object(),
        evaluate_every_seconds=4.0,
    )


@async_test
async def test_cancelling_run_all_bots_cancels_every_task(monkeypatch):
    """Cancel only once every bot has actually reached its own sleep(10)
    -- with the real _STARTUP_STAGGER_SECONDS in play, a bot still in its
    startup stagger delay would get cancelled there instead, never
    reaching (and never appending to `cancelled` from) the fake loop
    body, which would make this test flaky rather than wrong.
    """
    monkeypatch.setattr(supervisor_module, "_STARTUP_STAGGER_SECONDS", 0.0)
    started_ids: set[str] = set()
    both_started = asyncio.Event()
    cancelled: list[str] = []

    async def fake_run_bot_loop(*, bot_id, arbiter, **kwargs):
        started_ids.add(bot_id)
        if len(started_ids) == 2:
            both_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(bot_id)
            raise

    _patch_supervisor_deps(monkeypatch, fake_run_bot_loop)

    instances = [_instance("a", "btc-5m"), _instance("b", "eth-5m")]
    task = asyncio.create_task(
        run_all_bots(
            instances,
            executor=_FakeExecutor(),
            trade_history=object(),
            risk_settings=RiskSettings(enabled=False),
            portfolio_bank_settings=_TEST_BANK_SETTINGS,
            listener_config=object(),
            evaluate_every_seconds=4.0,
            arbitration_seconds=0.01,
        )
    )

    await asyncio.wait_for(both_started.wait(), timeout=2.0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert set(cancelled) == {"a", "b"}


@async_test
async def test_prewarms_rtds_connections_for_every_configured_market(monkeypatch):
    """RTDSHub must be asked to subscribe to every market in configs/
    market_config.py::MARKET_CONFIGS up front -- not just the markets the
    roster's own `instances` happen to trade -- so every symbol's price
    data is flowing before any bot's session actually needs it.
    """
    from configs.market_config import MARKET_CONFIGS

    async def fake_run_bot_loop(*, bot_id, arbiter, **kwargs):
        return

    hub = _patch_supervisor_deps(monkeypatch, fake_run_bot_loop)

    instances = [_instance("a", "btc-5m")]

    await run_all_bots(
        instances,
        executor=_FakeExecutor(),
        trade_history=object(),
        risk_settings=RiskSettings(enabled=False),
        portfolio_bank_settings=_TEST_BANK_SETTINGS,
        listener_config=object(),
        evaluate_every_seconds=4.0,
        arbitration_seconds=0.01,
    )

    assert len(hub.subscribed_configs) == len(MARKET_CONFIGS)
    assert {config.key for config in hub.subscribed_configs} == set(MARKET_CONFIGS)


@async_test
async def test_prewarm_is_skipped_when_no_instances_are_enabled(monkeypatch):
    async def fake_run_bot_loop(*, bot_id, arbiter, **kwargs):  # pragma: no cover
        raise AssertionError("should never be called")

    hub = _patch_supervisor_deps(monkeypatch, fake_run_bot_loop)

    await run_all_bots(
        [],
        executor=_FakeExecutor(),
        trade_history=object(),
        risk_settings=RiskSettings(enabled=False),
        portfolio_bank_settings=_TEST_BANK_SETTINGS,
        listener_config=object(),
        evaluate_every_seconds=4.0,
    )

    assert hub.subscribed_configs == []
