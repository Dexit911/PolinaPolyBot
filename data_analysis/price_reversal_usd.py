"""
Real-dollar version of price_reversal_analysis.py.

That script used the Polymarket order book's own mid-price drift (in
cents) as a proxy for Polina's signal, because the HF dataset has no raw
crypto price. This version uses actual BTC/USDT prices instead
(download_binance_prices.py), matching market/state.py::MarketSnapshot.
price_difference exactly:

    price_difference(t) = btc_price(t) - btc_price(market_start)   # USD

A market is "triggered" if price_difference at (market_end - 60s) -- 1
minute left -- falls within `tolerance` dollars of -threshold (Down
leading, Polina's threshold_down case) or +threshold (Up leading,
threshold_up). For triggered markets we check price_difference at market
close: has it crossed back over $0? Cross-checked against the market's
actual resolved `outcome` column.

Binance BTCUSDT is a proxy for Chainlink's BTC/USD feed (what the bot
actually trades against) -- expect the two to track closely but not tick
for tick.

Run:
    python data_analysis/price_reversal_usd.py [coin] [--threshold N] [--tolerance N]

Defaults: coin=btc, threshold=30, tolerance=2 (dollars). Requires
data_analysis/hf_data/<coin>_markets.parquet (download_hf_dataset.py) and
data_analysis/binance_data/btcusdt_1s.parquet (download_binance_prices.py).

Requires: pip install pandas pyarrow
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

HF_DATA_DIR = Path(__file__).resolve().parent / "hf_data"
BINANCE_PATH = Path(__file__).resolve().parent / "binance_data" / "btcusdt_1s.parquet"


def load_markets(coin: str) -> pd.DataFrame:
    markets_path = HF_DATA_DIR / f"{coin}_markets.parquet"
    if not markets_path.exists():
        print(f"Missing {markets_path} -- run download_hf_dataset.py {coin} first.")
        sys.exit(1)
    if not BINANCE_PATH.exists():
        print(f"Missing {BINANCE_PATH} -- run download_binance_prices.py first.")
        sys.exit(1)
    return pd.read_parquet(markets_path)


def join_price(markets: pd.DataFrame, prices: pd.DataFrame, ts_col: str, price_col: str) -> pd.DataFrame:
    left = markets[["condition_id", ts_col]].rename(columns={ts_col: "t"}).sort_values("t")
    merged = pd.merge_asof(left, prices, on="t", direction="nearest", tolerance=2)
    return merged.rename(columns={"open": price_col})[["condition_id", price_col]]


def build_trigger_frame(markets: pd.DataFrame) -> pd.DataFrame:
    markets = markets.copy()
    markets["start_ts"] = markets["market_start"].astype("int64") // 10**9
    markets["end_ts"] = markets["market_end"].astype("int64") // 10**9
    markets["target_t"] = markets["end_ts"] - 60

    prices = pd.read_parquet(BINANCE_PATH, columns=["t", "open"]).sort_values("t")

    start_px = join_price(markets, prices, "start_ts", "price_start")
    target_px = join_price(markets, prices, "target_t", "price_1min")
    end_px = join_price(markets, prices, "end_ts", "price_end")

    frame = (
        markets[["condition_id", "outcome"]]
        .merge(start_px, on="condition_id", how="inner")
        .merge(target_px, on="condition_id", how="inner")
        .merge(end_px, on="condition_id", how="inner")
    )
    frame["diff_1min"] = frame["price_1min"] - frame["price_start"]
    frame["diff_final"] = frame["price_end"] - frame["price_start"]
    return frame.dropna(subset=["diff_1min", "diff_final"])


def analyze_side(frame: pd.DataFrame, *, threshold: float, tolerance: float, side: str) -> None:
    """side is 'down' (diff_1min near -threshold) or 'up' (near +threshold)."""
    center = -threshold if side == "down" else threshold
    triggered = frame[(frame["diff_1min"] - center).abs() <= tolerance]
    n = len(triggered)
    print(f"\n{side.upper()} leading by ~${threshold} (+/-${tolerance}) with 1 minute left: {n} markets")
    if n == 0:
        return

    if side == "down":
        reversed_mask = triggered["diff_final"] > 0
        outcome_flip = triggered["outcome"] == "Up"
    else:
        reversed_mask = triggered["diff_final"] < 0
        outcome_flip = triggered["outcome"] == "Down"

    pct_reversed = 100 * reversed_mask.mean()
    pct_outcome_flip = 100 * outcome_flip.mean()
    print(f"  Price crossed back over $0 by close: {reversed_mask.sum()}/{n} ({pct_reversed:.1f}%)")
    print(f"  Actually resolved the other way:     {outcome_flip.sum()}/{n} ({pct_outcome_flip:.1f}%)")
    print(f"  Median diff_final: ${triggered['diff_final'].median():.2f} "
          f"(mean ${triggered['diff_final'].mean():.2f})")


if __name__ == "__main__":
    args = sys.argv[1:]
    threshold = 30.0
    tolerance = 2.0
    coin = "btc"
    positional = []
    i = 0
    while i < len(args):
        if args[i] == "--threshold":
            threshold = float(args[i + 1])
            i += 2
        elif args[i] == "--tolerance":
            tolerance = float(args[i + 1])
            i += 2
        else:
            positional.append(args[i])
            i += 1
    if positional:
        coin = positional[0].lower()

    markets = load_markets(coin)
    print(f"{coin}: {len(markets)} markets")

    frame = build_trigger_frame(markets)
    print(f"Built trigger frame for {len(frame)}/{len(markets)} markets "
          f"(dropped markets missing a matching price within 2s)")

    analyze_side(frame, threshold=threshold, tolerance=tolerance, side="down")
    analyze_side(frame, threshold=threshold, tolerance=tolerance, side="up")
