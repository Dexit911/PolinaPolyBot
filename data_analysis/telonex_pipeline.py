"""
BTC Up/Down history pipeline - Telonex Markets Dataset.

Pulls the free, public, no-API-key Polymarket "markets" dataset (telonex
package) and extracts the resolved outcome history for BTC Up/Down markets
at 5m and 15m intervals into data_analysis/telonex_data/.

telonex.get_markets_dataframe()'s sync wrapper (telonex.download.
download_markets) unconditionally calls nest_asyncio.apply() before
asyncio.run(), which breaks anyio's task-local state tracking under this
project's anyio/Python versions (crashes with "TypeError: cannot create
weak reference to 'NoneType' object" while httpx's AsyncClient tears
down). Worked around below by calling the async download function
directly through a plain asyncio.run(), skipping nest_asyncio entirely --
safe here since this script never runs from inside an already-running
event loop.

Requires: pip install telonex[dataframe] pyarrow
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pandas as pd
from telonex.dataframe import _load_pandas
from telonex.download import download_markets_async

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from configs.market_config import MARKET_CONFIGS  # noqa: E402
from market.api import et_iso_from_seconds  # noqa: E402

OUT_DIR = Path(__file__).resolve().parent / "telonex_data"
RAW_DIR = OUT_DIR / "raw"

# Exact slug prefix the bot itself uses (configs/market_config.py::
# MarketConfig.slug_template) -- anchoring on this instead of a loose
# substring match matters because "5m" is itself a substring of "15m";
# the previous version of this file matched 15m markets into the "5m"
# output too.
SLUG_PATTERN = r"^btc-updown-{interval}-\d+$"


def download_all_polymarket_markets(*, force: bool = False) -> pd.DataFrame:
    """Full Polymarket markets dataset (every market, every asset), cached
    locally after the first pull. Bypasses telonex.get_markets_dataframe()'s
    sync wrapper -- see module docstring for why.
    """
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    cached = RAW_DIR / "polymarket_markets.parquet"
    if cached.exists() and not force:
        return pd.read_parquet(cached)

    file_path = asyncio.run(
        download_markets_async(exchange="polymarket", download_dir=str(RAW_DIR))
    )
    return _load_pandas([file_path])


def filter_btc_updown_markets(markets_df: pd.DataFrame, interval: str) -> pd.DataFrame:
    """BTC Up/Down markets for exactly this interval (e.g. "5m", "15m")."""
    pattern = SLUG_PATTERN.format(interval=interval)
    mask = markets_df["slug"].astype(str).str.match(pattern, na=False)
    filtered = markets_df[mask].copy()
    return filtered.sort_values("start_date_us").reset_index(drop=True)


def build_outcome_history(filtered_df: pd.DataFrame, interval: str) -> pd.DataFrame:
    """One row per resolved window: slug, start/end timestamps, and the
    real UP/DOWN outcome.

    Window start_ts is parsed from the slug itself (same convention as
    configs/market_config.py::MarketConfig.start_ts_for_slug), not from
    the dataset's own start_date_us -- that column turns out to be when
    the market opened for trading, not the observation window's start;
    end_date_us (confirmed against every row) always equals
    slug_start_ts + window_seconds, so the slug is the only reliable
    source for the window boundary itself.

    result_id "0" -> outcome_0 ("Up"), "1" -> outcome_1 ("Down") --
    confirmed against real data (every BTC Up/Down market's outcome_0/
    outcome_1 columns are exactly "Up"/"Down"), not assumed. Unresolved/
    still-active windows (result_id == "") are dropped -- there is no
    outcome to report yet.
    """
    market_config = MARKET_CONFIGS[f"btc-{interval}"]
    window_seconds = market_config.window_seconds

    resolved = filtered_df[filtered_df["result_id"].isin(["0", "1"])].copy()
    resolved["outcome"] = resolved["result_id"].map({"0": "UP", "1": "DOWN"})
    resolved["start_ts"] = resolved["slug"].map(market_config.start_ts_for_slug)
    resolved = resolved[resolved["start_ts"].notna()].copy()
    resolved["start_ts"] = resolved["start_ts"].astype(int)
    resolved["end_ts"] = resolved["start_ts"] + window_seconds
    resolved["start_time_et"] = resolved["start_ts"].map(et_iso_from_seconds)
    resolved["end_time_et"] = resolved["end_ts"].map(et_iso_from_seconds)

    return (
        resolved[["slug", "start_ts", "start_time_et", "end_ts", "end_time_et", "outcome"]]
        .sort_values("start_ts")
        .reset_index(drop=True)
    )


def compute_streaks(outcomes: pd.Series, max_len: int = 25) -> dict[int, int]:
    """Same streak-counting logic used throughout the risk calculator."""
    directions = outcomes.tolist()
    counts = {i: 0 for i in range(1, max_len + 1)}
    if not directions:
        return counts

    cur_len, cur_dir = 1, directions[0]
    for d in directions[1:]:
        if d == cur_dir:
            cur_len += 1
        else:
            counts[min(cur_len, max_len)] += 1
            cur_dir, cur_len = d, 1
    counts[min(cur_len, max_len)] += 1
    return counts


def counts_to_paste_string(counts: dict[int, int]) -> str:
    """Format as 'length:count,length:count,...' for the risk calculator."""
    return ",".join(f"{k}:{v}" for k, v in sorted(counts.items()) if v > 0)


def save_clean_timestamp_outcome(outcomes_df: pd.DataFrame, path: Path) -> None:
    """Minimal two-column export (timestamp, outcome) for tools that only
    need the bare sequence -- e.g. streak_time_analysis.py -- rather than
    the full outcomes CSV's slug/start/end columns.
    """
    clean = outcomes_df[["start_ts", "outcome"]].rename(columns={"start_ts": "timestamp"})
    clean.to_csv(path, index=False)


if __name__ == "__main__":
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    all_markets = download_all_polymarket_markets()
    print(f"Pulled {len(all_markets)} total Polymarket markets (all types, cached in {RAW_DIR}).")

    for interval in ("5m", "15m"):
        filtered = filter_btc_updown_markets(all_markets, interval)
        print(f"\n{interval}: {len(filtered)} BTC Up/Down markets found")

        if len(filtered) == 0:
            print(f"No matches for {interval} -- inspect all_markets['slug'] manually.")
            continue

        raw_path = OUT_DIR / f"btc_updown_{interval}_raw.csv"
        filtered.to_csv(raw_path, index=False)
        print(f"Saved raw history ({len(filtered)} rows, all columns): {raw_path}")

        outcomes = build_outcome_history(filtered, interval)
        outcomes_path = OUT_DIR / f"btc_updown_{interval}_outcomes.csv"
        outcomes.to_csv(outcomes_path, index=False)
        print(f"Saved outcome history ({len(outcomes)} resolved): {outcomes_path}")

        clean_path = OUT_DIR / f"btc_updown_{interval}_clean.csv"
        save_clean_timestamp_outcome(outcomes, clean_path)
        print(f"Saved clean timestamp/outcome file: {clean_path}")

        counts = compute_streaks(outcomes["outcome"])
        print(f"{interval} streak paste string:\n{counts_to_paste_string(counts)}")
