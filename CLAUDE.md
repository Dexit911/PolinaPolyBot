
# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Automated Up/Down trading bot for Polymarket crypto markets (BTC/ETH/SOL/XRP/BNB/DOGE/HYPE). Runs any
number of bot instances concurrently from one wallet — each its own market/timeframe/strategy ("polina" or
"candle_streak") — coordinated through a single shared trading slot rather than per-bot budgets (see
"Multi-bot" below). Two entrypoints share the same orchestration code: `main.py` (CLI) and `ui_main.py`
(Tkinter GUI, `ui/`).

## Commands

```powershell
# Setup
pip install -r requirements.txt
python -m auth.setup                  # one-time: link wallet, write API creds to .env (places no orders)

# Run every enabled bot in configs/instances.py (paper by default; --live fails fast if .env creds are bad)
python main.py
python main.py --live

# Single-bot override: ignores configs/instances.py, runs just this one bot instead
python main.py --market btc-15m --strategy candle_streak --live

# GUI
python ui_main.py

# Tests (unit only -- no network calls, no waiting on a real market boundary)
python -m pytest tests/
python -m pytest tests/test_candle_streak.py -k some_test_name   # single test

# Build the portable Windows distribution (dist/PolinaPolyBot/, then PolinaPolyBot_portable.zip)
python build_portable.py
```

## Architecture

### Orchestration chain

`bot/supervisor.py::run_all_bots` (one task per enabled `BotInstance`, sharing one wallet) -> `bot/loop.py`
(always-on per bot, decides when to start the next session) -> `bot/session.py::run_market_session` (one
market window, calls `bot/heartbeat.py::run_heartbeat_once` on a timer until the window ends) ->
`bot/heartbeat.py` (freezes one `MarketSnapshot`, asks the strategy to `evaluate()` it, returns a
structured result) -> `bot/session.py::_execute_trade_signal` (slippage checks, claims the shared trading
slot, then hands the order to a `TradeExecutor`).

Each layer only does its own job: the supervisor never evaluates a strategy; the loop never places an
order or knows about other bots; a session never decides what the *next* session should be; a heartbeat
never sleeps, retries, or logs.

### Multi-bot: manifest, supervisor, and the shared trading slot

One process now runs N bot instances as sibling asyncio tasks on one event loop (not N processes — see
`bot/process_lock.py` below), because the ledger, wallet, and trading slot must be shared in-memory state,
not coordinated across process boundaries.

- **`trading/instances.py::BotInstance`** is one configured bot: `bot_id`, `market_key`, `strategy_key`,
  its own `strategy_settings`/`schedule`/`max_consecutive_losses`. `validate_instances()` rejects duplicate
  `bot_id`s and duplicate `market_key`s — **two bots on the same market isn't supported yet** (would need a
  shared per-market `OutcomeCatalog`/boundary-prep registry that doesn't exist). Position in the manifest
  sequence *is* priority (index 0 highest) — there's no separate priority field.
- **`configs/instances.py`** is the UI-generated manifest (`BOT_INSTANCES` tuple), rendered by
  `ui/config_writer.py::render_instances_config` and validated at import time in whichever process imports
  it first. If it doesn't exist yet (pre-migration install, or a CLI-only user), `main.py`/`ui/
  instances_store.py` synthesize one bot from the legacy `DEFAULT_*` config singletons
  (`trading/instances.py::default_instance_from_legacy_configs`) — this is what makes `--market`/
  `--strategy` and "no manifest yet" both flow through the exact same `run_all_bots` path as a real
  multi-bot manifest, rather than a second code path.
- **`trading/funds.py::BalanceService`** is the only thing that queries the real wallet balance — cached
  briefly (TTL + force-refresh after a fill) so N bots' loop iterations collapse to about one real balance
  call instead of one per bot. It also runs the *global* wallet floor/ceiling (`trading/risk_rules.py::
  check_wallet_rules`); each bot's own consecutive-loss breaker (`check_loss_limit`) stays per-bot.
- **`trading/funds.py::TradingSlotArbiter`** is the money model: rather than give each bot its own dollar
  budget, only **one bot may be trading at any moment**. When the slot is free and several bots claim it
  within a short arbitration window, the highest-priority claimant wins; everyone else's trade for that
  window is skipped (logged as `slot_blocked`), not queued. **No preemption, ever** — once granted, a bot
  keeps the slot until its own strategy says it's done (`strategies/base.py::BaseStrategy.
  has_open_trade_cycle`, default `False`; `CandleStreakStrategy` overrides it to stay `True` through an
  open martingale recovery, since interrupting one mid-cycle would lock in its losses).
- **`bot/logging_setup.py::CURRENT_BOT_ID`** (a `ContextVar`, set once per bot task by the supervisor) is
  how every log line gets attributed to the right bot without threading a logger/id through every call
  site — asyncio copies context into `create_task`/`to_thread`, so a bot's own background prep task and
  threaded executor calls inherit it automatically. Log files stay shared (`logs/trades.log` etc.); every
  line just gains a `[bot_id]` tag.
- Per-bot file paths: `strategies/candle_streak_state.py::state_path_for_bot` and `trading/outcome_catalog/
  ui_snapshot.py::snapshot_path_for_bot` — two CandleStreak bots (or two bots on the same strategy) must
  not clobber each other's cross-session state/UI snapshot file.
- `trading/trade_history.py::SessionRecord` carries `bot_id`/`strategy_key`/`market_key`/`record_id` (all
  optional, so pre-migration ledger rows still load). `update_resolved_outcome()` matches by `record_id`;
  matching by `market_slug` is kept only as the fallback for legacy rows that predate `record_id`.

### `bot/process_lock.py` is still process-level, not per-bot

One `ProcessLock` still guards the whole process (not one per `BotInstance`) — the reason it exists
(`trade_history.jsonl` isn't safe for concurrent *processes*) is unchanged; N bots sharing one process and
one ledger is exactly what avoids needing N locks.

### Strategies are pluggable, live feeds are the plug

`strategies/base.py::BaseStrategy` is the strategy contract: `evaluate(snapshot) -> StrategyResult`, a
declared `required_live_feeds: frozenset[LiveFeed]`, and `has_open_trade_cycle` (see above). New strategies
register in `strategies/registry.py::STRATEGY_FACTORIES`/`STRATEGY_CLASSES`/`SETTINGS_TYPES` and get their
own `configs/<name>_config.py`. `build_strategy(key, *, settings=None, state_path=None)` takes optional
per-bot overrides — `None` falls back to that strategy's `DEFAULT_*` singleton, which is what the
single-bot CLI/legacy-synthesis path relies on.

`LiveFeed` (`market/live_feeds.py`) is the generic mechanism for *any* data a strategy might need — not
just price feeds. Every data dependency, including cross-session history, goes through this same
declarative set rather than a strategy-specific special case:

- `bot/heartbeat.py` checks `required_live_feeds` before every evaluation and returns `WAITING_FOR_DATA`
  if anything's missing, instead of the strategy being called with an incomplete snapshot.
- `LiveFeed.MARKET_HISTORY` is how a strategy opts into `trading/outcome_catalog/` (self-computed/backfilled
  resolved-outcome history) — see `strategies/candle_streak.py` for a strategy that actually reads it in
  `evaluate()`, vs. `strategies/polina.py` which declares it only to turn on catalog logging.
- `market/live_feeds.py::FEEDS_REQUIRING_BOUNDARY_PREP` marks feeds that need a real anchor price captured
  at a window's *exact* start via RTDS (see below) rather than joining a session already in progress —
  `bot/heartbeat.py::strategy_requires_boundary_prep()` reads this to decide, independent of any one
  timeframe's own `allow_join_active_session` setting.

When adding a new capability a strategy might need (a new data source, a new precondition, a new
slot-holding rule), extend `LiveFeed`/`BaseStrategy` and these declarative mechanisms rather than
special-casing it per strategy.

### Two ways to learn a window's price-to-beat

- **REST** (`market/price_to_beat.py::get_price_to_beat`): fine for joining a session already in progress.
- **RTDS boundary-prep** (`get_price_to_beat_from_rtds`): required when `TimeframeConfig.allow_join_active_session`
  is `False` (currently 5m — REST is unreliable right at window start for that timeframe) or when the active
  strategy needs one (`FEEDS_REQUIRING_BOUNDARY_PREP`). `bot/session.py::initialize_market_state` sleeps
  until shortly before the target boundary, then captures the anchor price live. `bot/loop.py` starts this
  prep for the *next* window in the background as soon as the current session starts (not after it ends),
  since the capture window is short and would otherwise usually be missed. Each bot does this
  independently — N bots each open their own short-lived RTDS socket around their own boundaries (no
  shared connection pooling yet).

### Execution boundary

`trading/execution.py::TradeExecutor` (Protocol) has two implementations: `PaperExecutor` (simulated,
in-process) and `LiveExecutor` (real orders via `py_clob_client_v2`). `bot/session.py` never knows which
one is active; it's shared by every bot instance in the process. Order gating happens in three layers:
`trading/session_rules.py` (per-session, checked every heartbeat — trade count, active window, schedule),
`trading/risk_rules.py` (per-bot consecutive-loss breaker, checked once per session-start attempt, plus the
global wallet floor/ceiling now living in `trading/funds.py::BalanceService`), and the shared
`TradingSlotArbiter` claim right before submission (see "Multi-bot" above).

### GUI never touches bot internals

`ui/` is a Tkinter app that edits `configs/*.py` (via `ui/config_writer.py`/`ui/instances_store.py`) and
displays logs/history, but **never imports `bot.loop`/`bot.session`/`bot.supervisor`**. The Run tab's Start
button always launches `python main.py` (no args — runs every enabled bot from `configs/instances.py`) as a
subprocess (`ui/bot_process.py`) — this is intentional so the GUI and CLI can never drift onto two
different code paths for actually running the bot. `bot/process_lock.py` is still one lock per process, so
only one `ui/bot_process.py` subprocess (running however many bots) can be active at a time.

Layout: `ui/tabs/roster.py::Roster` (bot list + per-bot P&L + a TOTAL, always visible on the left) selects
between two tab sets shown in the same `ttk.Notebook` on the right (`ui/app.py` swaps them via
`Notebook.forget()`/`add()`, not by destroying/recreating widgets):
- **GLOBAL** (the default): today's Strategy/Risk/Schedule/Timeframes/Credentials/Stats tabs, now doubling
  as templates for newly added bots plus genuinely global settings (wallet floor/ceiling, timeframes); Run
  is now just Start/Stop/Live plus the *merged*, `[bot_id]`-tagged log stream across every bot.
- **A selected bot** (`ui/tabs/bot_tabs.py`): that bot's own Settings/Schedule/Logs/Stats — "the same
  interface, scoped to one bot." Enabling/disabling or reordering a bot here edits `configs/instances.py`
  but only takes effect on the *next* Start — there's no live per-bot stop/reorder of an already-running
  subprocess yet.

`ui/log_hub.py::LogHub` is the single point that drains `ui/bot_process.py`'s `output_queue` — both the
merged Run-tab view and any bot's own filtered Logs sub-tab subscribe to it rather than each reading the
queue themselves (only one reader can ever drain a `queue.Queue`).

### Logging: three logger trees, tagged per bot

See `bot/logging_setup.py` docstring for the full event schema. Summary:
- **Trade log** (parent name `"trade"`, per-bot child `"trade.<bot_id>"`) — curated events a person
  watching the bot cares about (session start, heartbeat status, trade execution, `slot_blocked`). `logs/
  trades.log` + console, INFO+. Every call goes through `log_trade_event()`, which attaches structured
  fields via `extra` (including `bot_id`) for a future UI handler to read `record.event`/`record.<field>`
  directly instead of parsing text.
- **Developer log** (root logger) — connection/reconnect/retry detail. `logs/debug.log` (DEBUG+), console
  (WARNING+ only).
- **Diagnostics log** (parent `"diagnostics"`) — observational only, never read by trading logic (e.g.
  `bot/diagnostics.py` tracking price movement after entry for future stop-loss design). File only.

Every handler carries a filter that stamps `record.bot_id` from `bot/logging_setup.py::CURRENT_BOT_ID`
(`"-"` when unset) and the shared format prints it as a `[bot_id]` tag — one merged chronological file per
tree, filterable per bot by that tag (`ui/log_hub.py::extract_bot_id`). UI-facing strings go through
`ui/i18n.py`/`ui/log_translate.py` for Russian translation of trade-log lines (the `[bot_id]` tag is
preserved through the standard-prefix match, never translated).

### Project layout

| Package | Owns |
|---|---|
| `auth/` | Wallet setup, `.env` credential storage, building the Polymarket `ClobClient` |
| `configs/` | Static config: markets, timeframe windows, default strategy/risk/trading settings, and the multi-bot manifest (`instances.py`, UI-generated) |
| `bot/` | Orchestration: multi-bot supervisor, per-bot always-on loop, one market session, heartbeat evaluation, logging, process lock |
| `market/` | Live market data: Gamma slug/token lookup, CLOB order books, Chainlink/RTDS price feed, listeners |
| `strategies/` | Trading logic — turns a `MarketSnapshot` into a `StrategyResult` (trade or not) |
| `trading/` | Turns a trade signal into an order: session/risk gating, execution, shared-wallet coordination (`funds.py`), the multi-bot manifest shape (`instances.py`), and `outcome_catalog/` (self-computed history) |
| `ui/` | Tkinter GUI — roster + per-bot/global tabs, launches the bot as a subprocess, never imports orchestration code directly |
| `tests/` | Pytest unit tests — no network, no real waiting |
| `data_analysis/` | Standalone offline analysis scripts (e.g. Telonex dataset pipeline) — not part of the live trading path |
| `packaging/`, `build_portable.py` | Builds the portable double-click Windows distribution (see docstrings in both — `packaging/launcher.py` is the only PyInstaller-frozen piece; the rest ships as plain, user-editable `.py` under a bundled interpreter) |

## Known gotchas

- **Wallet signature type is hardcoded**, not read from `.env`: `auth/clob_client.py` (`SIGNATURE_TYPE`).
  Values: `0`=EOA, `1`=Polymarket Proxy, `2`=Polymarket Gnosis Safe, `3`=smart-contract wallet/vault
  (`POLY_1271`). Wrong value shows up as spurious "insufficient balance" errors because the client checks
  the wrong address.
- **`ActiveWindow` bounds are seconds *elapsed since the session started*, not wall-clock time.**
  `configs/timeframe_config.py`'s `5m` entry (`ActiveWindow("04:00", "05:00")`) means trading is only
  allowed in the last 60 seconds of each 5-minute window, not once a day. See
  `trading/session_rules.py::is_inside_active_window`.
- **`market/fetcher.py` is legacy/debug-only** (one-shot snapshot tool, run standalone via
  `python -m market.fetcher`). Not part of the live trading path.
- **Only one bot *process* may run at a time** — `bot/process_lock.py::ProcessLock`, acquired before
  anything touches `trade_history`. That one process can run any number of `BotInstance`s; a second
  concurrent *process* is what's dangerous (two writers on the same ledger file), not multiple bots.
- **Two bots on the same `market_key` aren't supported yet** — `trading/instances.py::validate_instances`
  rejects it (would need a shared per-market `OutcomeCatalog`/boundary-prep registry that doesn't exist).
- **The shared trading slot never preempts.** A lower-priority bot mid-cycle (e.g. CandleStreak recovering
  from a loss) keeps the slot across sessions until it wins or gives up, even if a higher-priority bot
  wants it in the meantime — see `strategies/base.py::BaseStrategy.has_open_trade_cycle` and `trading/
  funds.py::TradingSlotArbiter`.
- **Enabling/disabling or reordering a bot in the roster only takes effect on the next Start** — there's no
  live IPC into a running subprocess to stop or re-prioritize one bot without restarting the whole process.
