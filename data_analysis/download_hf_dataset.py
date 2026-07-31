"""
Polymarket 5-Minute Crypto Up/Down Markets dataset downloader.

Pulls the free, public, no-API-key HuggingFace dataset kachoio/
polymarket-5-minute-crypto-up-down-markets -- second-by-second top-of-book
order-book recordings of Polymarket's 5-minute crypto Up/Down markets, the
same market type this bot trades (BTC/ETH/SOL/XRP/DOGE/HYPE/BNB). Two
tables per coin, joined on condition_id:

- `<coin>_markets.parquet` -- one row per resolved 5-minute market
  (identifiers, timing, outcome, tick count).
- `<coin>_ticks.parquet`   -- one row per second: bu/au/bd/ad (best bid/ask,
  Up/Down token, 0-1), su/sd/sau/sad (resting size at best bid/ask), du/dd
  (bid-side depth within 5c of best bid). No raw underlying-crypto price --
  each token's price already *is* the market-implied probability.

Full column reference: https://huggingface.co/datasets/kachoio/polymarket-5-minute-crypto-up-down-markets

Run:
    python data_analysis/download_hf_dataset.py [coin ...] [--force]

Defaults to btc only if no coin is given. Pass e.g. "btc eth sol" for more.
Cached locally under data_analysis/hf_data/ after the first pull (mirrors
telonex_pipeline.py's caching pattern) -- rerun with --force to refresh.

Requires: pip install huggingface_hub pyarrow fsspec
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

REPO = "kachoio/polymarket-5-minute-crypto-up-down-markets"
OUT_DIR = Path(__file__).resolve().parent / "hf_data"

COINS = ("btc", "eth", "sol", "xrp", "doge", "hype", "bnb")


def download_table(coin: str, table: str, *, force: bool = False) -> pd.DataFrame:
    """table is "markets" or "ticks"."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    cached = OUT_DIR / f"{coin}_{table}.parquet"
    if cached.exists() and not force:
        return pd.read_parquet(cached)

    df = pd.read_parquet(f"hf://datasets/{REPO}/{coin}_{table}.parquet")
    df.to_parquet(cached)
    return df


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--force"]
    force = "--force" in sys.argv[1:]
    coins = [a.lower() for a in args] or ["btc"]

    for coin in coins:
        if coin not in COINS:
            print(f"Unknown coin {coin!r}, expected one of {COINS}")
            sys.exit(1)

        markets = download_table(coin, "markets", force=force)
        print(f"{coin}: {len(markets)} markets -> {OUT_DIR / f'{coin}_markets.parquet'}")

        ticks = download_table(coin, "ticks", force=force)
        print(f"{coin}: {len(ticks)} ticks -> {OUT_DIR / f'{coin}_ticks.parquet'}")
