"""
How often does a Polina-style DOWN (or UP) signal at the 1-minute mark
reverse by market close?

Uses the HF order-book dataset (data_analysis/download_hf_dataset.py) as a
proxy for Polina's price_difference: that strategy computes
current_crypto_price - price_to_beat (both in dollars), but this dataset
has no raw crypto price, only the Up/Down token order book. So "price
difference" here is redefined against the book itself:

    mid_up(t) = (bu + au) / 2 * 100          # implied P(Up), in cents
    diff(t)   = mid_up(t) - mid_up(start)    # "the line" is the book's own
                                              # opening mid, not 50/50

A market is "triggered" if diff at (market_end - 60s) -- i.e. with 1 minute
left -- falls within `tolerance` cents of `-threshold` (Down leading,
Polina's threshold_down case) or `+threshold` (Up leading, threshold_up).
For triggered markets we then check diff at the market's last tick: has it
crossed back over 0 (the Down/Up lead evaporated or flipped) by close? We
also cross-check against the market's actual resolved `outcome` column,
since a near-zero final mid doesn't always resolve the way it implies.

Run:
    python data_analysis/price_reversal_analysis.py [coin] [--threshold N] [--tolerance N]

Defaults: coin=btc, threshold=30, tolerance=2 (i.e. diff in [-32, -28] or
[28, 32] counts as triggered). Requires data_analysis/hf_data/<coin>_markets.parquet
and <coin>_ticks.parquet -- run download_hf_dataset.py first.

Requires: pip install pandas pyarrow
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

DATA_DIR = Path(__file__).resolve().parent / "hf_data"


def load_tables(coin: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    markets_path = DATA_DIR / f"{coin}_markets.parquet"
    ticks_path = DATA_DIR / f"{coin}_ticks.parquet"
    if not markets_path.exists() or not ticks_path.exists():
        print(f"Missing {markets_path} or {ticks_path} -- run download_hf_dataset.py {coin} first.")
        sys.exit(1)
    return pd.read_parquet(markets_path), pd.read_parquet(ticks_path)


def build_trigger_frame(markets: pd.DataFrame, ticks: pd.DataFrame) -> pd.DataFrame:
    """One row per market: mid_start, mid_at_1min_left, mid_final, outcome."""
    markets = markets.copy()
    markets["start_ts"] = markets["market_start"].astype("int64") // 10**9
    markets["end_ts"] = markets["market_end"].astype("int64") // 10**9
    markets["target_t"] = markets["end_ts"] - 60

    ticks = ticks.sort_values(["condition_id", "t"])
    ticks["mid_up"] = (ticks["bu"] + ticks["au"]) / 2 * 100

    first_ticks = ticks.groupby("condition_id", as_index=False).first()[
        ["condition_id", "t", "mid_up"]
    ].rename(columns={"t": "start_t", "mid_up": "mid_start"})

    last_ticks = ticks.groupby("condition_id", as_index=False).last()[
        ["condition_id", "t", "mid_up"]
    ].rename(columns={"t": "final_t", "mid_up": "mid_final"})

    targets = markets[["condition_id", "target_t", "outcome"]].sort_values("target_t")
    ticks_for_asof = ticks[["condition_id", "t", "mid_up"]].sort_values("t")
    at_1min = pd.merge_asof(
        targets,
        ticks_for_asof,
        left_on="target_t",
        right_on="t",
        by="condition_id",
        direction="nearest",
        tolerance=5,
    ).rename(columns={"t": "matched_t", "mid_up": "mid_at_1min"})

    frame = (
        markets[["condition_id", "outcome"]]
        .merge(first_ticks, on="condition_id", how="inner")
        .merge(last_ticks, on="condition_id", how="inner")
        .merge(at_1min[["condition_id", "mid_at_1min"]], on="condition_id", how="inner")
    )
    frame["diff_1min"] = frame["mid_at_1min"] - frame["mid_start"]
    frame["diff_final"] = frame["mid_final"] - frame["mid_start"]
    return frame.dropna(subset=["diff_1min", "diff_final"])


def analyze_side(frame: pd.DataFrame, *, threshold: float, tolerance: float, side: str) -> None:
    """side is 'down' (diff_1min near -threshold) or 'up' (near +threshold)."""
    center = -threshold if side == "down" else threshold
    triggered = frame[(frame["diff_1min"] - center).abs() <= tolerance]
    n = len(triggered)
    print(f"\n{side.upper()} leading by ~{threshold} (+/-{tolerance}c) with 1 minute left: {n} markets")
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
    print(f"  Book crossed back over 0 by close: {reversed_mask.sum()}/{n} ({pct_reversed:.1f}%)")
    print(f"  Actually resolved the other way:   {outcome_flip.sum()}/{n} ({pct_outcome_flip:.1f}%)")
    print(f"  Median diff_final: {triggered['diff_final'].median():.1f}c "
          f"(mean {triggered['diff_final'].mean():.1f}c)")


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

    markets, ticks = load_tables(coin)
    print(f"{coin}: {len(markets)} markets, {len(ticks)} ticks")

    frame = build_trigger_frame(markets, ticks)
    print(f"Built trigger frame for {len(frame)}/{len(markets)} markets "
          f"(dropped markets missing a tick near the 1-minute mark)")

    analyze_side(frame, threshold=threshold, tolerance=tolerance, side="down")
    analyze_side(frame, threshold=threshold, tolerance=tolerance, side="up")
