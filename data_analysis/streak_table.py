"""
BTC Up/Down streak table -- built from the outcome history CSVs produced by
data_analysis/telonex_pipeline.py (btc_updown_{5m,15m}_outcomes.csv).

For each streak length s:
    count(s)    streaks whose maximal run length is exactly s
    reached(s)  streaks that reached at least length s (cumulative count
                from s upward) -- the sample size for p1(s)
    p1(s)       count(s) / reached(s) -- the empirical probability a run
                stops exactly at s, given it reached s
    95% CI      Wilson score interval on p1(s)

Streaks reset at any timestamp gap between consecutive resolved windows
(a handful of missing/unresolved windows exist in the raw data) -- a run
never silently bridges across a gap in the recorded history.

Run standalone after telonex_pipeline.py has produced the outcome CSVs:
    python data_analysis/streak_table.py
"""

from __future__ import annotations

import math
from pathlib import Path

import pandas as pd

DATA_DIR = Path(__file__).resolve().parent / "telonex_data"

Z_95 = 1.959963984540054


def compute_run_lengths(outcomes: list[str], gap_breaks: list[bool]) -> list[int]:
    """Maximal same-outcome run lengths, resetting at each contiguity gap.

    gap_breaks[i] is True when there's a timestamp gap between row i and
    row i+1 -- i.e. len(gap_breaks) == len(outcomes) - 1.
    """
    lengths: list[int] = []
    cur_len = 0
    cur_dir: str | None = None
    for i, outcome in enumerate(outcomes):
        if i > 0 and gap_breaks[i - 1]:
            if cur_len:
                lengths.append(cur_len)
            cur_len, cur_dir = 0, None
        if outcome == cur_dir:
            cur_len += 1
        else:
            if cur_len:
                lengths.append(cur_len)
            cur_dir, cur_len = outcome, 1
    if cur_len:
        lengths.append(cur_len)
    return lengths


def wilson_ci(x: int, n: int, z: float = Z_95) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion x/n."""
    if n == 0:
        return (float("nan"), float("nan"))
    phat = x / n
    denom = 1 + z**2 / n
    center = phat + z**2 / (2 * n)
    margin = z * math.sqrt(phat * (1 - phat) / n + z**2 / (4 * n**2))
    lo = (center - margin) / denom
    hi = (center + margin) / denom
    return max(0.0, lo), min(1.0, hi)


def build_streak_table(outcomes_path: Path) -> tuple[pd.DataFrame, dict]:
    """Returns (streak_table_df, summary_dict) for one interval's outcomes CSV."""
    df = pd.read_csv(outcomes_path).sort_values("start_ts").reset_index(drop=True)

    gap_breaks = ((df["start_ts"].shift(-1) - df["end_ts"]).iloc[:-1].fillna(0) != 0).tolist()
    lengths = compute_run_lengths(df["outcome"].tolist(), gap_breaks)
    max_len = max(lengths)

    count = {s: 0 for s in range(1, max_len + 1)}
    for length in lengths:
        count[length] += 1

    reached: dict[int, int] = {}
    running = 0
    for s in range(max_len, 0, -1):
        running += count[s]
        reached[s] = running

    rows = []
    for s in range(1, max_len + 1):
        c, r = count[s], reached[s]
        if r == 0:
            continue
        p1 = 100 * c / r
        lo, hi = wilson_ci(c, r)
        rows.append(
            {
                "s": s,
                "count_s": c,
                "reached_s": r,
                "p1_pct": round(p1, 2),
                "ci95_low_pct": round(lo * 100, 2),
                "ci95_high_pct": round(hi * 100, 2),
            }
        )
    table = pd.DataFrame(rows)

    summary = {
        "total_candles": len(df),
        "total_runs": len(lengths),
        "gap_segments": sum(gap_breaks),
        "date_range_start": df["start_time_et"].iloc[0],
        "date_range_end": df["end_time_et"].iloc[-1],
        "paste_string": ",".join(f"{s}:{count[s]}" for s in sorted(count) if count[s] > 0),
    }
    return table, summary


def print_report(interval: str, table: pd.DataFrame, summary: dict) -> None:
    print(f"\n{'='*70}\n{interval} BTC Up/Down streak table\n{'='*70}")
    print(f"total candles (resolved windows): {summary['total_candles']}")
    print(f"total runs (streaks): {summary['total_runs']}   (gap segments: {summary['gap_segments']})")
    print(f"date range: {summary['date_range_start']}  ->  {summary['date_range_end']}")
    print()
    print(f"{'s':>3} {'count(s)':>9} {'reached(s)':>11} {'p1(s)%':>8} {'95% CI (%)':>18}")
    for row in table.itertuples():
        print(
            f"{row.s:>3} {row.count_s:>9} {row.reached_s:>11} {row.p1_pct:>7.2f}% "
            f"{row.ci95_low_pct:>7.2f}-{row.ci95_high_pct:>6.2f}"
        )
    print(f"\npaste-ready string:\n{summary['paste_string']}")


if __name__ == "__main__":
    for interval in ("5m", "15m"):
        outcomes_path = DATA_DIR / f"btc_updown_{interval}_outcomes.csv"
        table, summary = build_streak_table(outcomes_path)
        print_report(interval, table, summary)

        table_path = DATA_DIR / f"btc_updown_{interval}_streak_table.csv"
        table.to_csv(table_path, index=False)
        print(f"\nSaved streak table: {table_path}")

        summary_path = DATA_DIR / f"btc_updown_{interval}_streak_summary.txt"
        summary_path.write_text(
            "\n".join(
                [
                    f"total_candles: {summary['total_candles']}",
                    f"total_runs: {summary['total_runs']}",
                    f"gap_segments: {summary['gap_segments']}",
                    f"date_range: {summary['date_range_start']} -> {summary['date_range_end']}",
                    f"paste_string: {summary['paste_string']}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"Saved summary: {summary_path}")