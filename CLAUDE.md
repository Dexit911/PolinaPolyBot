
# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Automated Up/Down trading bot for Polymarket crypto markets (BTC/ETH/SOL/XRP/BNB/DOGE/HYPE). Runs any
number of bot instances concurrently — each its own market/timeframe/strategy ("polina", "candle_streak",
or "nastradamus") — and fans every bot's trades out across any number of independent wallets, each with its
own credentials and risk limits (see ARCHITECTURE.md's "Multi-bot" and "Multi-wallet" sections). Two
entrypoints share the same orchestration code: `main.py` (CLI) and `ui_main.py` (Tkinter GUI, `ui/`).

## Commands

```powershell
# Setup
pip install -r requirements.txt
python -m auth.setup                  # one-time: link the "main" wallet, write API creds to .env (places no orders)
python -m auth.setup --profile alice  # same, for an additional wallet profile

# Run every enabled bot in configs/instances.py, fanned out across every enabled wallet in
# configs/profiles.py (paper by default; --live drops any wallet with bad/missing .env creds,
# fails fast only if *no* wallet ends up usable)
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

Full system design (orchestration chain, multi-bot/multi-wallet fan-out, resting orders and brackets,
strategy/live-feed plugin mechanism, RTDS connection sharing, execution boundary, GUI layout, logging,
notifications, and the project layout table) lives in **`ARCHITECTURE.md`** — read it before making any
structural change (new strategy, new order type, new cross-cutting concern). This file only keeps what you
need on every session: commands and known gotchas.

<!-- The full architecture writeup used to live inline in this section; it's now ARCHITECTURE.md. Keep new
architectural detail there, not here, so this file stays short enough to actually stay current. -->

## Known gotchas

- **A wallet's signature type is per-`Profile`** (`trading/profiles.py::Profile.signature_type`, default
  `auth/clob_client.py::DEFAULT_SIGNATURE_TYPE`). Values: `0`=EOA, `1`=Polymarket Proxy, `2`=Polymarket
  Gnosis Safe, `3`=smart-contract wallet/vault (`POLY_1271`). Wrong value for a given wallet shows up as
  spurious "insufficient balance" errors on that wallet's trades because the client checks the wrong
  address.
- **`ActiveWindow` bounds are seconds *elapsed since the session started*, not wall-clock time.**
  e.g. an entry of `ActiveWindow("04:00", "05:00")` on the `5m` timeframe would mean trading is only
  allowed in the last 60 seconds of each 5-minute window, not once a day -- currently both configured
  timeframes in `configs/timeframe_config.py` use the full window instead (`ActiveWindow("00:00",
  "05:00")` for `5m`, `ActiveWindow("00:00", "15:00")` for `15m`), so a strategy is evaluated on every
  heartbeat throughout the session, not just near the end. See `trading/session_rules.py::
  is_inside_active_window`.
- **`market/fetcher.py` is legacy/debug-only** (one-shot snapshot tool, run standalone via
  `python -m market.fetcher`). Not part of the live trading path.
- **Only one bot *process* may run at a time** — `bot/process_lock.py::ProcessLock`, acquired before
  anything touches `trade_history`. That one process can run any number of `BotInstance`s; a second
  concurrent *process* is what's dangerous (two writers on the same ledger file), not multiple bots.
- **Two bots on the same `market_key` aren't supported yet** — `trading/instances.py::validate_instances`
  rejects it (would need a shared per-market `OutcomeCatalog`/boundary-prep registry that doesn't exist).
  Unrelated to wallets: this restriction is about two *bots*, not two wallets — any number of wallets can
  (and do) trade the same market already, via the per-wallet fan-out.
- **There is no cross-bot/cross-wallet exclusivity at all** (the old `TradingSlotArbiter` was removed — see
  ARCHITECTURE.md's "Why removing the trading slot was safe" section). Every enabled wallet independently
  gets its own attempt at every bot's signal, every time; a wallet that can't afford one trade just sits it
  out, it never blocks or gets blocked by another bot or wallet.
- **Enabling/disabling or reordering a bot in the roster only takes effect on the next Start** — there's no
  live IPC into a running subprocess to stop or re-prioritize one bot without restarting the whole process.
  Same for adding/removing/toggling a wallet in the Wallets tab.
- **Each wallet's `LiveLossGuard` live→paper trip is permanent for the process's lifetime, and independent
  per wallet** — there's no live→paper→live auto-recovery; once tripped, restarting with `--live` is the
  only way back to real orders for that wallet (a different wallet's own trip, or lack of one, is
  unaffected). Its RTDS-derived fast signal (`bot/runner.py`'s `record_fast_loss()`, see ARCHITECTURE.md's
  "Multi-wallet" section) usually reacts within seconds of a window ending, but that's *only the trip
  itself* — the ledger, Stats tab, and every Telegram notification stay entirely on Gamma's slower clock,
  since `record_session()` (Gamma-confirmed) is still the only source either of those ever reads. If Gamma
  is lagging, a loss can trip a wallet's guard (via RTDS) long before its own Telegram message or Stats row
  shows up: near-instant if Gamma has already settled the market by the time `bot/settlement.py::
  settle_session` checks, but if not, the ledger doesn't get it until `trading/pending_resolution.py::
  retry_pending_resolutions` confirms it later — which normally only runs once per session-start attempt
  (i.e. once per window boundary), not on a tight timer.
- **A resting-order bracket fill (`bot/settlement.py::settle_bracket_fill`) doesn't touch the per-bot
  consecutive-loss breaker or `BaseStrategy.on_session_resolved()`** — those two hooks still only fire from
  `settle_session()`'s end-of-window resolution. A strategy that uses brackets (currently only
  "nastradamus") and cares about early-exit outcomes feeding those hooks has to handle that itself; see
  ARCHITECTURE.md's "Resting orders and brackets" section.
- **`data_analysis/`, `price_logger/`, and `statistics/` are stale/ad-hoc, not source** — the first two are
  empty leftover directories (their content was dropped in the `v18.5.1` commit), the third holds a couple
  of hand-generated HTML reports. Nothing imports any of them; safe to delete, not worth architecting around.
