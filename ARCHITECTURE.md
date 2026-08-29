# ARCHITECTURE.md

Deep-dive system design for PolinaPolyBot. `CLAUDE.md` stays short (what this is, commands, known
gotchas) and points here for everything else. Read this when you need to know *why* something is built
the way it is, not just *what* a function does — the code's own docstrings cover the latter and this file
tries not to repeat them.

## Directory map

| Package | Owns |
|---|---|
| `auth/` | Multi-wallet credential storage (`.env`, keyed by `profile_id`), building the Polymarket `ClobClient` |
| `configs/` | Static config: markets, timeframe windows, default strategy/trading settings, the multi-bot manifest (`instances.py`, UI-generated), and the wallet manifest (`profiles.py`, UI-generated) |
| `bot/` | Orchestration: multi-bot supervisor, per-bot always-on loop (`runner.py`), one market session (`session/`, including the per-wallet fan-out and the resting-order lifecycle), post-session settlement (`settlement.py`), heartbeat evaluation, logging, process lock |
| `market/` | Live market data: Gamma slug/token lookup, CLOB order books, Chainlink/RTDS price feed (`rtds.py`/`rtds_hub.py`/`price_service.py`), listeners |
| `strategies/` | Trading logic — turns a `MarketSnapshot` into a `StrategyResult` (trade or not), wallet-agnostic |
| `trading/` | Turns a trade signal into per-wallet orders: session/risk gating, execution (`execution.py`, `orders/`), per-wallet money objects (`funds/`), the wallet manifest shape (`profiles.py`) and the bot manifest shape (`instances.py`), and `outcome_catalog/` (self-computed history) |
| `notifications/` | Optional Telegram notifications — a pure external layer, reads `trade_history.jsonl` and subscribes to the trade log; never imported by `bot/market/strategies/trading` |
| `ui/` | Tkinter GUI — roster + wallets + per-bot/global tabs, launches the bot as a subprocess, never imports orchestration code directly |
| `tests/` | Pytest unit tests — no network, no real waiting |
| `packaging/`, `build_portable.py` | Builds the portable double-click Windows distribution (`packaging/launcher.py` is the only PyInstaller-frozen piece; the rest ships as plain, user-editable `.py` under a bundled interpreter) |

Not source, don't treat as architecture: `data_analysis/` and `price_logger/` are empty leftover
directories (their content was already dropped in the `v18.5.1` commit, "drop data_analysis/" — nothing
imports either path anymore) and `statistics/` holds a couple of hand-generated HTML balance reports, not
code. All three are candidates for deletion whenever someone's doing a cleanup pass; nothing depends on
them existing.

## Orchestration chain

`bot/supervisor.py::run_all_bots` (one task per enabled `BotInstance`, sharing one wallet) → `bot/
runner.py::run_bot_loop` (always-on per bot, decides when to start the next session) → `bot/session/
run.py::run_market_session` (one market window, calls `bot/heartbeat.py::run_heartbeat_once` on a timer
until the window ends, and — every tick, regardless of whether a new signal is allowed this tick — polls
any resting orders via `bot/session/resting_orders.py`) → `bot/heartbeat.py` (freezes one `MarketSnapshot`,
asks the strategy to `evaluate()` it, returns a structured result) → `bot/session/execute_signal.py::
execute_trade_signal` (slippage checks, claims the shared trading slot, then hands the order to a
`TradeExecutor` — either a one-shot FOK fill or a resting GTC entry, see "Resting orders and brackets"
below). Once `run_market_session` returns, `bot/runner.py` hands the finished session to `bot/settlement.py::
settle_session`, which resolves its outcome and fans it out to risk state, the shared bank, the ledger,
and the strategy's `on_session_resolved()` hook. A resting-order bracket fill is the one thing settled
*mid-session* instead — see `bot/settlement.py::settle_bracket_fill`, called directly from `bot/session/
resting_orders.py` the moment a take-profit/stop-loss leg reports filled.

`bot/session/` is a package (`prepare.py` builds a window's starting `LiveMarketState`, `run.py` runs it
until the window ends, `execute_signal.py` handles one trade signal, `resting_orders.py` interprets
resting-order fill/cancel events for the session, `formatting.py` is a log-text helper) — `bot/session/
__init__.py` re-exports `initialize_market_state`/`run_market_session` so `bot/runner.py` doesn't need to
know it's a package rather than one file.

Each layer only does its own job: the supervisor never evaluates a strategy; the loop never places an
order or knows about other bots; a session never decides what the *next* session should be, or how a
resolved outcome updates risk/history/bank (that's `bot/settlement.py`); a heartbeat never sleeps,
retries, or logs. The resting-order split follows the same rule: `trading/orders/` is pure mechanics
(place/poll/cancel one order, link a bracket's two legs), `bot/session/resting_orders.py` is the only place
that decides what a fill *means* for this session.

## Multi-bot: manifest and supervisor

One process runs N bot instances as sibling asyncio tasks on one event loop (not N processes — see
`bot/process_lock.py` below), because the ledger and wallet state must be shared in-memory state, not
coordinated across process boundaries.

- **`trading/instances.py::BotInstance`** is one configured bot: `bot_id`, `market_key`, `strategy_key`,
  its own `strategy_settings`/`max_consecutive_losses`. `validate_instances()` rejects duplicate
  `bot_id`s and duplicate `market_key`s — **two bots on the same market isn't supported yet** (would need a
  shared per-market `OutcomeCatalog`/boundary-prep registry that doesn't exist). Manifest order is cosmetic
  only (it just staggers each bot's startup, see `bot/supervisor.py::_STARTUP_STAGGER_SECONDS`) — there's no
  priority field, and no shared trading slot to prioritize for (see "Multi-wallet" below). The no-trade
  schedule (`trading/schedule.py::ScheduleConfig`) is **not** a `BotInstance` field — it's global, one
  `configs/schedule_config.py::DEFAULT_SCHEDULE_CONFIG` shared by every bot (edited from the GLOBAL
  Schedule tab). **A `BotInstance` never references a wallet** — every enabled wallet independently applies
  to every bot's trades (see "Multi-wallet" below).
- **`configs/instances.py`** is the UI-generated manifest (`BOT_INSTANCES` tuple), rendered by
  `ui/config_writer.py::render_instances_config` and validated at import time in whichever process imports
  it first. If it doesn't exist yet (pre-migration install, or a CLI-only user), `main.py`/`ui/
  instances_store.py` synthesize one bot from the legacy `DEFAULT_*` config singletons
  (`trading/instances.py::default_instance_from_legacy_configs`) — this is what makes `--market`/
  `--strategy` and "no manifest yet" both flow through the exact same `run_all_bots` path as a real
  multi-bot manifest, rather than a second code path.
- **`bot/logging_setup.py::CURRENT_BOT_ID`** (a `ContextVar`, set once per bot task by the supervisor) is
  how every log line gets attributed to the right bot without threading a logger/id through every call
  site — asyncio copies context into `create_task`/`to_thread`, so a bot's own background prep task and
  threaded executor calls inherit it automatically. Log files stay shared (`logs/trades.log` etc.); every
  line just gains a `[bot_id]` tag.
- Per-bot file paths: `strategies/candle_streak_state.py::state_path_for_bot` and `trading/outcome_catalog/
  ui_snapshot.py::snapshot_path_for_bot` — two CandleStreak bots (or two bots on the same strategy) must
  not clobber each other's cross-session state/UI snapshot file.
- `trading/trade_history.py::SessionRecord` carries `bot_id`/`strategy_key`/`market_key`/`record_id`/
  `profile_id` (all optional, so pre-migration ledger rows still load), plus `entered_at_ms`/`exit_price`/
  `close_reason` for a position that closed early via a bracket fill rather than market resolution (see
  "Resting orders and brackets" below). `update_resolved_outcome()` matches by `record_id`; matching by
  `market_slug` is kept only as the fallback for legacy rows that predate `record_id`.

## Multi-wallet: wallet manifest and the per-wallet fan-out

A wallet ("profile") is a completely separate, flat concept from a bot — **every enabled wallet
independently applies to every enabled bot's trades**. When a bot's strategy signals a trade, it fans out
across every enabled wallet: each wallet checks its own risk rules and, if allowed, executes its own order,
capped by its own settings. There is **no shared trading slot and no arbitration between bots or wallets** —
a losing/blocked wallet just sits a trade out; every other wallet still gets its own independent attempt.
This replaced an earlier single-shared-wallet design that had exactly one `TradingSlotArbiter` (removed) —
see "Why removing the trading slot was safe" below.

- **`trading/profiles.py::Profile`** is one configured wallet: `profile_id`, `display_name`, `enabled`,
  `signature_type`, `max_trade_usd` (a hard per-order ceiling, enforced by that wallet's own
  `LiveExecutor` — was a single global `TradingSettings.max_live_trade_usd` before multi-wallet), its own
  `risk_settings: RiskSettings` (wallet floor/ceiling + `switch_to_paper_after_losses` — reused type,
  just no longer a process-wide singleton), and its own `portfolio_bank_settings: PortfolioBankSettings`
  (that wallet's own simulated paper bankroll seed). `validate_profiles()` rejects duplicate `profile_id`s,
  bad charset (lowercase/digits/`_` only — a `profile_id` doubles as an env-var-name segment, see below),
  and an invalid `signature_type`.
- **`configs/profiles.py`** is the UI-generated wallet manifest (`PROFILES` tuple, `ui/tabs/
  wallets_tab.py` → `ui/profiles_store.py` → `ui/config_writer.py::render_profiles_config`), fully
  independent of `configs/instances.py` — neither file imports the other. Falls back to one synthesized
  `"main"` wallet (`trading/profiles.py::default_profile_from_legacy_configs`) if the file doesn't exist
  yet, same pre-migration pattern as the bot manifest.
- **`auth/credentials.py`** stores every wallet's secrets in one `.env`, keyed by prefix:
  `PROFILE_<PROFILE_ID_UPPER>_PRIVATE_KEY`/`_FUNDER_ADDRESS`/`_API_KEY`/`_API_SECRET`/`_API_PASSPHRASE`.
  `save_credentials()` merges into the existing file (rewrites only that wallet's own keys, preserving
  every other wallet's) rather than overwriting the whole file. `load_credentials("main", ...)` falls back
  to the legacy unprefixed keys (`PRIVATE_KEY` etc.) if the prefixed ones aren't present, so an existing
  single-wallet `.env` from before multi-wallet support keeps working untouched. Reads via
  `dotenv.dotenv_values()` (not `load_dotenv()`), deliberately — the latter merges into the process-wide
  `os.environ` and never clears a key that's since been removed from the file, which would let a later call
  silently keep serving a stale value. `auth/clob_client.py::SIGNATURE_TYPE` is now `DEFAULT_SIGNATURE_TYPE`,
  a fallback rather than a hardcoded constant — each `Profile` can override it via its own `signature_type`
  field, since different wallets (different people, different Polymarket account setups) can genuinely need
  different values (`0`=EOA, `1`=Polymarket Proxy, `2`=Polymarket Gnosis Safe, `3`=smart-contract
  wallet/vault/`POLY_1271`).
- **`trading/profiles.py::ProfileRuntime`** bundles one wallet's constructed runtime objects — its own
  `executor: TradeExecutor`, `balance_service: BalanceService`, `bank: PortfolioBank`,
  `live_loss_guard: LiveLossGuard`. `bot/supervisor.py::run_all_bots` builds one bundle per enabled wallet
  (`executors: Mapping[str, TradeExecutor]`, built once per wallet in `main.py::build_executors` — a wallet
  with missing/invalid `--live` credentials is dropped and logged, not fatal to the whole run, unless *no*
  wallet ends up usable) and hands the **full** `dict[str, ProfileRuntime]` to every bot task — every wallet
  applies to every bot, so there's nothing to select per bot.
- **`bot/session/execute_signal.py::execute_trade_signal`** is where the fan-out actually happens, right
  after the (unchanged, once-per-signal) slippage checks: loop over every `ProfileRuntime`, skip a disabled
  wallet, check `balance_service.check_global_risk()` (that wallet's own floor/ceiling — logged as
  `wallet_blocked` if it fails), then branch on the order's `time_in_force`. A one-shot FOK order calls
  `executor.execute(order)` immediately (that wallet's own `max_trade_usd` ceiling enforced inside
  `LiveExecutor` itself; a rejection is logged as `wallet_order_rejected`) and records the fill right there.
  A GTC order instead calls `executor.place_resting_order(...)` and defers — see "Resting orders and
  brackets" below for what happens next. Either way, a wallet that's blocked or rejected just doesn't get an
  entry — every other wallet still gets its own attempt. `strategy.on_order_result(submitted=...)` is called
  once per signal (`True` if *any* wallet filled outright, or deferred until a resting entry's fate is known
  — never both). `trading/session_state.py::SessionState.entries: dict[str, EntryContext]` holds one entry
  per wallet that filled (`any_entry` picks any one, for callers that only care "did this bot trade, on what
  outcome" — every entry shares the same `outcome`/`price_difference`/`entered_at_ms`, since it's one
  strategy decision; only `entry_price`/`amount_usd` can differ per wallet).
- **`bot/settlement.py::settle_session`** resolves the market outcome once, then for *each* wallet that
  filled and hasn't already closed early via a bracket (`session_state.closed_early`, see below): computes
  that wallet's own won/profit from its own entry, credits *that* wallet's own `PortfolioBank`, feeds *that*
  wallet's own `LiveLossGuard.record_session()`, and writes one `SessionRecord` (`trading/trade_history.py`,
  tagged with that `profile_id`) — one trade signal that fills on 3 wallets becomes 3 ledger rows sharing
  the same `market_slug`/`resolved_outcome`. The bot's own `RiskState`/consecutive-loss breaker
  (`trading/risk_rules.py`) stays driven by `session_state.any_entry` — it's about whether the strategy's
  *call* was right, independent of which/how many wallets filled. `trading/pending_resolution.py::
  retry_pending_resolutions` mirrors this for a session that couldn't be confirmed at settle time:
  `banks`/`live_loss_guards` are now `Mapping[str, ...]` keyed by `profile_id`, and a per-call cache dedupes
  repeated Gamma lookups when several pending records share one `market_slug` (one signal, several wallets).

### Why removing the trading slot was safe

The old `TradingSlotArbiter` (deleted, `trading/funds/arbiter.py`) had two jobs: stop two bots racing to
spend the same wallet's balance, and let `CandleStreakStrategy` hog the wallet across a martingale recovery
so a different bot couldn't "steal" capital mid-cycle. Both go away cleanly under multi-wallet:
`LiveExecutor.execute()` already does a fresh, real-time balance check against the exchange immediately
before placing each order (not `BalanceService`'s 5s-cached figure), so an actual double-spend is still
caught per wallet with or without an arbiter; `PortfolioBank.record_realized_pnl()` is deliberately
synchronous/lock-free (single event loop, no `await` mid-arithmetic), so concurrent bots crediting the same
paper bank can't interleave incorrectly either. "Hogging" a wallet across bots stops being a meaningful
concept once there's no shared exclusivity to hog — every bot independently gets to try every wallet, every
time it has a signal. `strategies/base.py::BaseStrategy.has_open_trade_cycle` (removed) existed solely to
drive the arbiter's release timing; `CandleStreakStrategy` keeps whatever purely-internal state it needs
for its own pending-confirmation give-up logic, just without exposing it for arbitration.

### `bot/process_lock.py` is still process-level, not per-bot

One `ProcessLock` still guards the whole process (not one per `BotInstance`) — the reason it exists
(`trade_history.jsonl` isn't safe for concurrent *processes*) is unchanged; N bots sharing one process and
one ledger is exactly what avoids needing N locks.

## Resting orders and brackets

Every strategy before "Nastradamus" only ever needed one-shot FOK market orders — `execute()` either fills
immediately or fails, nothing to track afterward. `trading/orders/` is the other half:
an order that goes on the book and waits, gets polled until it fills/gets cancelled, and can optionally
bracket an entry with a take-profit/stop-loss exit pair. Built to be reusable by any future strategy, not
specific to Nastradamus.

- **`trading/orders/types.py`** — plain data shapes shared by everything else in the package:
  `RestingOrderHandle` (an order accepted onto the book, not yet known to be filled), `RestingOrderResult`
  (accepted-or-rejected outcome of *submitting* one), `OrderStatus` (`OPEN`/`FILLED`/`CANCELLED`/
  `REJECTED`), `OrderPurpose` (`ENTRY`/`TAKE_PROFIT`/`STOP_LOSS`), `BestPrices` (a top-of-book snapshot the
  caller must build from a real order book, since `trading/` must not depend on `market/`'s live-feed
  internals).
- **`trading/execution.py::TradeExecutor`** grew three methods beyond `execute()`/`get_balance_usd()`:
  `place_resting_order`, `cancel_resting_order`, `poll_resting_order`. `PaperExecutor` simulates a resting
  book entirely in-memory (`_resting_orders: dict[str, RestingOrderHandle]`) and decides a simulated fill by
  comparing the handle's `limit_price` against caller-supplied `BestPrices` — it has no real exchange to
  poll, so `poll_resting_order` *requires* `market_price`, unlike `LiveExecutor`, which ignores that
  argument and asks the real exchange (`get_order`) instead, since that's authoritative for a live order.
- **`trading/orders/tracker.py::RestingOrderTracker`** — purely mechanical polling: given every currently
  open handle across every wallet, fetch one order-book snapshot per distinct token (even if several
  handles share one, e.g. an entry plus its two bracket legs), ask each handle's own executor for its
  status, and return only the ones that changed away from `OPEN`. Owns its own `aiohttp` session, same
  create-once/close-in-`finally` lifecycle as `market/listeners.py::run_order_book_updater`.
- **`trading/orders/bracket.py::BracketManager`** — OCO (one-cancels-other) take-profit/stop-loss
  management. Stateless: every method takes the executor and handle(s) it needs directly rather than
  holding its own registry, so the caller owns where bracket state actually lives (`trading/session_state.py`
  below). `open()` places both legs and, if either is rejected, cancels whichever one *did* place — a
  single-sided resting exit is worse than no bracket at all, since it leaves the position exposed on the
  side that failed to post.
- **`bot/session/resting_orders.py`** is the orchestration layer that gives tracker events meaning for one
  session: promotes a filled resting entry into `session_state.entries` (same shape a FOK fill produces,
  just discovered later), opens a bracket if the strategy's order requested one
  (`strategies/result.py::OrderIntent.bracket: BracketSpec | None`), and on a bracket leg's fill, cancels the
  sibling and calls `bot/settlement.py::settle_bracket_fill` immediately rather than waiting for the window
  to end. `bot/session/run.py` calls `gather_open_handles()`/`resting_order_tracker.poll()` every tick
  regardless of whether a *new* signal is allowed that tick, and `cleanup_unfilled_orders()` once the
  window ends — cancelling anything still resting rather than letting it ride into the next session. A
  still-pending entry that never filled just disappears; a filled entry whose bracket never filled falls
  back to the ordinary hold-to-resolution settlement path (`settle_session`), deliberately not force-flattened.
- **`trading/session_state.py::SessionState`** grew `pending_orders`/`pending_brackets` (a wallet's
  still-open resting entry, and the bracket spec waiting for it to fill), `open_brackets` (a wallet's live
  take-profit/stop-loss pair once its entry filled), and `closed_early` (wallets already settled by
  `settle_bracket_fill`, so `settle_session` doesn't double-credit them at window end).
- **`strategies/nastradamus.py::NastradamusStrategy`** is the first (so far only) consumer. It watches the
  *next* market window's order book while the current window is still running
  (`LiveFeed.NEXT_MARKET_BOOK` — Polymarket opens next-window betting ahead of the boundary, so early money
  already sitting there is treated as a signal of which side the market expects to win) and, once the
  highest early bid on either side reaches `entry_threshold` during its own `window_start`–`window_end` peek
  window (its own elapsed-seconds setting, deliberately separate from the shared
  `TimeframeConfig.active_windows`), places a resting buy at that bid with a take-profit/stop-loss bracket
  attached. Registered in `strategies/registry.py` the same way every other strategy is — no special-casing
  in the fan-out or session loop.

**Known gap:** `settle_bracket_fill` deliberately does not touch `trading/risk_rules.py`'s per-bot
consecutive-loss breaker or `BaseStrategy.on_session_resolved()` — those still only fire from
`settle_session`'s end-of-window resolution. What an early bracket exit *should* mean for those two hooks
is left to whichever strategy actually uses brackets to decide, since it's a strategy-semantics question,
not something the generic resting-order infra should answer unasked.

## Strategies are pluggable, live feeds are the plug

`strategies/base.py::BaseStrategy` is the strategy contract: `evaluate(snapshot) -> StrategyResult` and a
declared `required_live_feeds: frozenset[LiveFeed]`. New strategies
register in `strategies/registry.py::STRATEGY_FACTORIES`/`STRATEGY_CLASSES`/`SETTINGS_TYPES` and get their
own `configs/<name>_config.py`. `build_strategy(key, *, settings=None, state_path=None, bank=None)` takes
optional per-bot overrides — `None` for `settings`/`state_path` falls back to that strategy's `DEFAULT_*`
singleton/default file path, which is what the single-bot CLI/legacy-synthesis path relies on; `bank` is
the shared `trading/funds::PortfolioBank` every bot's task constructs once and passes through — required
for `"candle_streak"` (its bet sizing reads it directly), ignored by strategies that don't use it.

`LiveFeed` (`market/live_feeds.py`) is the generic mechanism for *any* data a strategy might need — not
just price feeds. Every data dependency, including cross-session history, goes through this same
declarative set rather than a strategy-specific special case:

- `bot/heartbeat.py` checks `required_live_feeds` before every evaluation and returns `WAITING_FOR_DATA`
  if anything's missing, instead of the strategy being called with an incomplete snapshot.
- `LiveFeed.MARKET_HISTORY` is how a strategy opts into `trading/outcome_catalog/` (self-computed/backfilled
  resolved-outcome history) — see `strategies/candle_streak.py` for a strategy that actually reads it in
  `evaluate()`, vs. `strategies/polina.py` which declares it only to turn on catalog logging.
- `LiveFeed.NEXT_MARKET_BOOK` is the best bid on the *next* window's Up/Down order books, polled while the
  current window is still running — what `strategies/nastradamus.py` watches (see "Resting orders and
  brackets" above). Unlike `UP_BEST_ASK`/`DOWN_BEST_ASK`, the tokens this polls aren't the current session's
  own — `market/listeners.py::run_next_market_book_listener` resolves the next window's own tokens itself, a
  separate Gamma lookup independent of `bot/runner.py`'s own next-window prep task (which exists for
  anchor-price boundary capture and isn't threaded into a running session).
- `market/live_feeds.py::FEEDS_REQUIRING_BOUNDARY_PREP` marks feeds that need a real anchor price captured
  at a window's *exact* start via RTDS (see below) rather than joining a session already in progress —
  `bot/heartbeat.py::strategy_requires_boundary_prep()` reads this to decide, independent of any one
  timeframe's own `allow_join_active_session` setting.

When adding a new capability a strategy might need (a new data source, a new precondition, a new
slot-holding rule), extend `LiveFeed`/`BaseStrategy` and these declarative mechanisms rather than
special-casing it per strategy.

## Two ways to learn a window's price-to-beat

- **REST** (`market/price_to_beat.py::get_price_to_beat`): fine for joining a session already in progress.
- **RTDS boundary-prep** (via `market/price_service.py::PriceService.get_anchor_price`): required when
  `TimeframeConfig.allow_join_active_session` is `False` (currently 5m — REST is unreliable right at window
  start for that timeframe) or when the active strategy needs one (`FEEDS_REQUIRING_BOUNDARY_PREP`).
  `bot/session/prepare.py::initialize_market_state` sleeps until shortly before the target boundary, then
  captures the anchor price live. `bot/runner.py` starts this prep for the *next* window in the background
  as soon as the current session starts (not after it ends), since the capture window is short and would
  otherwise usually be missed.

## Shared RTDS connections (`market/rtds_hub.py` / `market/price_service.py`)

Every bot session that needs Chainlink prices used to open its own RTDS websocket — one long-running
connection per session for the continuous `current_price` feed, plus a separate one-shot connection for
each window's anchor-price capture. With several bots trading the same underlying symbol at different
timeframes (e.g. `btc-5m` and `btc-15m` both watching Chainlink BTC), that's several redundant sockets
against the same feed.

- **`market/rtds_hub.py::RTDSHub`** keeps exactly one connection open per distinct `rtds_symbol`, ref-counted
  across every subscriber (continuous listeners and one-shot boundary captures alike) — the connection opens
  on the first subscriber and closes once the last one unsubscribes. Constructed once per process by `bot/
  supervisor.py`, which also prewarms every configured market's connection up front
  (`_prewarm_all_markets`), pinned for the process lifetime.
- **`market/price_service.py::PriceService`** is the adapter everything else calls — `market/listeners.py`'s
  continuous `current_price` feed and boundary-prep's anchor-price capture alike. Bots/strategies never
  import `market.rtds_hub` directly; `PriceService` is the only intended caller, and it falls back to a
  standalone connection (`market/price_to_beat.py::get_price_to_beat_from_rtds`) if the hub produces no tick
  at all for a boundary.
- Both the hub's shared connection (`market/rtds_hub.py::_run_symbol_connection`) and a session's own
  standalone one (`market/listeners.py::run_chainlink_price_listener`) share one wire-parsing/reconnect
  implementation, `market/rtds.py::run_rtds_connection_loop` — a wire-protocol change only needs to happen
  once.

## Execution boundary

`trading/execution.py::TradeExecutor` (Protocol) has two real implementations: `PaperExecutor` (simulated,
in-process) and `LiveExecutor` (real orders via `py_clob_client_v2`), plus `SwitchableExecutor`, a
`TradeExecutor` itself that wraps a `LiveExecutor`/`PaperExecutor` pair and delegates to whichever is
currently active — `main.py::build_executor` builds one **per enabled wallet** for every `--live` run, so
each wallet's own `trading/funds::LiveLossGuard` has something to call `trip_to_paper()` on (a one-way
switch: once tripped, every call delegates to the paper side for the rest of the run, for that wallet
only). `bot/session/execute_signal.py` never knows which variant is active for a given wallet; it just
calls `ProfileRuntime.executor` per wallet in its fan-out, one-shot `execute()` or resting
`place_resting_order()` depending on the order's `time_in_force` (see "Multi-wallet" and "Resting orders
and brackets" above). Order gating happens in two layers now: `trading/session_rules.py` (per-session,
checked every heartbeat — trade count, active window, schedule) and, per wallet,
`balance_service.check_global_risk()` (that wallet's own floor/ceiling) right before submission inside the
fan-out. `trading/risk_rules.py::check_loss_limit` (per-bot consecutive-loss breaker) is checked once per
session-start attempt, independent of any wallet. `LiveLossGuard` (one per wallet, see "Multi-wallet" above)
is an orthogonal layer — it doesn't gate any one order, it flips which executor that wallet's future orders
go through.

## GUI never touches bot internals

`ui/` is a Tkinter app that edits `configs/*.py` (via `ui/config_writer.py`/`ui/instances_store.py`/`ui/
profiles_store.py`) and displays logs/history, but **never imports `bot.runner`/`bot.session`/
`bot.supervisor`**. The Run tab's Start button always launches `python main.py` (no args — runs every
enabled bot from `configs/instances.py`, fanned out across every enabled wallet from `configs/profiles.py`)
as a subprocess (`ui/bot_process.py`) — this is intentional so the GUI and CLI can never drift onto two
different code paths for actually running the bot. `bot/process_lock.py` is still one lock per process, so
only one `ui/bot_process.py` subprocess (running however many bots/wallets) can be active at a time.

Layout: `ui/tabs/roster.py::Roster` (bot list + per-bot P&L + a TOTAL, always visible on the left) selects
between two tab sets shown in the same `ttk.Notebook` on the right (`ui/app.py` swaps them via
`Notebook.forget()`/`add()`, not by destroying/recreating widgets):
- **GLOBAL** (the default): Risk/Schedule/Timeframes/Wallets/Stats tabs — genuinely global settings
  (`max_trades_per_session` + Telegram toggle, the no-trade blackout schedule shared by every bot,
  timeframes); Wallets (`ui/tabs/wallets_tab.py`) is the flat, independent wallet manifest — add/remove
  wallets, each with its own credentials (embeds `ui/tabs/credentials_tab.py::CredentialsTab`,
  parameterized by `profile_id`) and its own risk limits (max trade / min / max / starting balance /
  switch-to-paper-after-losses); Run is just Start/Stop/Live plus the *merged*, `[bot_id]`-tagged log stream
  across every bot. There's no global Strategy tab — a newly added bot just starts from that strategy's own
  fixed built-in default.
- **A selected bot** (`ui/tabs/bot_tabs.py`): that bot's own Settings/Logs/Stats — "the same
  interface, scoped to one bot." Enabling/disabling or reordering a bot here edits `configs/instances.py`
  but only takes effect on the *next* Start — there's no live per-bot stop/reorder of an already-running
  subprocess yet.

`ui/log_hub.py::LogHub` is the single point that drains `ui/bot_process.py`'s `output_queue` — both the
merged Run-tab view and any bot's own filtered Logs sub-tab subscribe to it rather than each reading the
queue themselves (only one reader can ever drain a `queue.Queue`).

## Logging: three logger trees, tagged per bot

See `bot/logging_setup.py` docstring for the full event schema. Summary:
- **Trade log** (parent name `"trade"`, per-bot child `"trade.<bot_id>"`) — curated events a person
  watching the bot cares about (session start, heartbeat status, trade execution, `wallet_blocked`,
  `resting_order_placed`, `bracket_open_failed`, `bracket_leg_filled`, `bracket_settled`). `logs/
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

## Notifications

`notifications/` is optional (off unless `configs/telegram_config.py::DEFAULT_TELEGRAM_SETTINGS.enabled`)
and deliberately a pure external layer — nothing in `bot/market/strategies/trading` imports it or knows it
exists; `main.py` is the only wiring point. Two independent pieces, both started/stopped from `main.py`:
- **`ledger_watcher.py::watch_trade_history`** — a background asyncio task that polls `trade_history.jsonl`
  (the same file `bot/settlement.py`/`trading/pending_resolution.py` already write, unchanged, for the
  Stats tab) for newly-resolved trades, the same read pattern the Tk UI already uses from its own process
  (see "GUI never touches bot internals" above). Messages are Russian, tagged live vs paper (`💰`/`📝
  БУМАГА` — looked up per record via its `profile_id` against the `executors: Mapping[str, TradeExecutor]`
  `main.py` passes in, one per wallet; a legacy record with no `profile_id` is reported as paper, since
  there's no wallet left to ask), include the market's window time span (derived from `configs/
  market_config.py::MarketConfig.start_ts_for_slug()`), and are resilient to a single bad record — a read
  or format failure is logged and skipped, never kills the task for the rest of the run.
- **`handler.py::TelegramLogHandler`** — a `logging.Handler` attached to `logging.getLogger(bot.logging_
  setup.TRADE_LOGGER_NAME)`, the exact subscriber extension point that logger tree's own docstring
  describes. Only subscribes to `live_trading_disabled` (`trading/execution.py::SwitchableExecutor.
  trip_to_paper()`'s event) — an event that already existed before this package did, so listening to it is
  pure observation, not a hook added for notifications.

`configs/telegram_config.py::DEFAULT_TELEGRAM_SETTINGS` (UI-generated, like every other `configs/*.py`
singleton) holds `enabled`/`bot_token`/`chat_id`. Only `enabled` has a UI control (a checkbox on the GLOBAL
Risk tab, `ui/tabs/risk_tab.py` — grouped there since both notified events are risk-adjacent, not because
it's a wallet/trading-limit setting itself); `bot_token`/`chat_id` are edited by hand directly in that file,
same as `auth/`'s wallet credentials are edited by hand in `.env` — a bot token isn't the kind of value
worth a Tk text-entry round-trip.
