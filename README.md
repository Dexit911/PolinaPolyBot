# PolinaPolyBot

Automated Up/Down trading bot for Polymarket crypto markets (BTC/ETH), running the "Polina" strategy on a fixed-window (5m/15m) loop.

## Setup

```powershell
pip install -r requirements.txt

# One-time: link a wallet and save its API creds to .env
python -m auth.setup                  # the "main" wallet
python -m auth.setup --profile alice  # an additional wallet (see configs/profiles.py)
```

`auth.setup` prompts for a funder address + private key, derives Polymarket API credentials, and writes them to `.env` under that wallet's own `PROFILE_<ID>_*` keys (never overwriting another wallet's saved creds). It does not place any orders. Each bot fans its trades out across every enabled wallet -- add/remove/configure wallets from the Wallets tab in the GUI, or edit `configs/profiles.py` by hand.

## Running

```powershell
# Paper trade (simulated fills, no real orders) -- default market is btc-5m
python main.py

# Live trade on the default market (btc-5m)
python main.py --live

# Pick a market explicitly
python main.py --market btc-15m --live
python main.py --market eth-15m --live
```

To run it detached from your terminal (keeps trading after you close the window it was launched from):

```powershell
Start-Process python -ArgumentList "main.py --live" -WorkingDirectory "C:\Users\0453d\PycharmProjects\PolinaPolyBot"
```

### CLI flags

| Flag | Default | Meaning |
|---|---|---|
| `--market` | `btc-5m` | Market config key. See `configs/market_config.py` for the full list. |
| `--live` | off | Place real orders. Without it, runs in paper mode. Drops any wallet with missing/invalid `.env` creds; fails fast only if *no* enabled wallet ends up usable -- never silently falls back to paper. |
| `--evaluate-every-seconds` | `4.0` | How often the strategy re-evaluates live state. |
| `--order-book-poll-seconds` | `1.0` | How often Up/Down best-ask prices refresh. |
| `--retry-seconds` | `5.0` | Delay before restarting after a failed market session. |

## GUI

```powershell
python ui_main.py
```

A Tkinter app (`ui/`) for running the bot without the command line: pick a market, start/stop it, and watch its logs live (Run tab), edit timeframes/risk/schedule settings (their own tabs, writing back to `configs/*.py`), and review past sessions (Stats tab). It never imports the bot's own orchestration code directly -- Start always launches `python main.py ...` as a subprocess (see `ui/bot_process.py`), so the GUI and the CLI can never drift into two different code paths for actually running the bot.

## Testing

```powershell
python -m pytest tests/
```

Unit tests only -- no network calls, no waiting on a real market boundary. Covers `trading/outcome_catalog/` (the self-computed/backfilled outcome history) and `bot/heartbeat.py`'s strategy-driven boundary-prep decision. See `tests/` for what's covered.

## Project layout

| Package | Owns |
|---|---|
| `auth/` | Multi-wallet credential storage (`.env`, keyed by `profile_id`), building the Polymarket `ClobClient` |
| `configs/` | Static config: which markets exist, timeframe windows, default strategy settings, the bot manifest (`instances.py`) and wallet manifest (`profiles.py`) |
| `bot/` | Orchestration: the always-on loop, one market session (including the per-wallet trade fan-out), heartbeat evaluation, logging |
| `market/` | Live market data: Gamma slug/token lookup, CLOB order books, Chainlink/RTDS price feed, listeners |
| `strategies/` | Trading logic (`PolinaStrategy`, `CandleStreakStrategy`) -- turns a market snapshot into a trade signal or nothing, wallet-agnostic |
| `trading/` | Turns a trade signal into per-wallet orders: session rules/gating, execution (paper vs. live), per-wallet risk settings, and the self-computed/backfilled outcome history (`trading/outcome_catalog/`) |
| `ui/` | Tkinter GUI -- launches the bot as a subprocess, never imports its orchestration code directly |
| `tests/` | Pytest unit tests -- no network, no real waiting |

## Known gotchas

- **A wallet's signature type is per-profile**, not hardcoded: `trading/profiles.py::Profile.signature_type` (default `auth/clob_client.py::DEFAULT_SIGNATURE_TYPE`). Values: `0`=EOA, `1`=Polymarket Proxy, `2`=Polymarket Gnosis Safe, `3`=smart-contract wallet/vault (`POLY_1271`). Wrong value for a wallet shows up as spurious "insufficient balance" errors on that wallet's trades because the client checks the wrong address.
- **`ActiveWindow` bounds are seconds *elapsed since the session started*, not wall-clock time.** `configs/timeframe_config.py`'s `5m` entry (`ActiveWindow("04:00", "05:00")`) means trading is only allowed in the last 60 seconds of each 5-minute window, not once a day. See `trading/session_rules.py:is_inside_active_window`.
- **`market/fetcher.py` is legacy/debug-only** (one-shot snapshot tool, run standalone via `python -m market.fetcher`). It is not part of the live trading path.