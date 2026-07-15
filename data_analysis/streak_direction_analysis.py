"""
UP vs DOWN streak comparison -- built from the same outcome history CSVs as
streak_table.py (btc_updown_{5m,15m}_outcomes.csv), but split by direction
instead of pooling UP and DOWN runs together. Answers: which direction tends
to run longer, by how much, and what's the single longest streak of each.

Streaks reset at any timestamp gap between consecutive resolved windows, same
rule as streak_table.py -- a run never silently bridges a gap in the recorded
history.



Run standalone after telonex_pipeline.py has produced the outcome CSVs:
    python data_analysis/streak_direction_analysis.py
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

DATA_DIR = Path(__file__).resolve().parent / "telonex_data"


@dataclass
class Run:
    direction: str
    length: int
    start_time: str
    end_time: str


def compute_runs(df: pd.DataFrame) -> list[Run]:
    """One Run per maximal same-direction streak, resetting at each
    timestamp gap between consecutive resolved windows (mirrors
    streak_table.py::compute_run_lengths, but keeps direction + the
    start/end timestamps of each run instead of just its length).
    """
    gap_breaks = ((df["start_ts"].shift(-1) - df["end_ts"]).iloc[:-1].fillna(0) != 0).tolist()

    runs: list[Run] = []
    cur_len = 0
    cur_dir: str | None = None
    cur_start_idx = 0
    outcomes = df["outcome"].tolist()

    def flush(end_idx: int) -> None:
        if cur_len:
            runs.append(
                Run(
                    direction=cur_dir,
                    length=cur_len,
                    start_time=df["start_time_et"].iloc[cur_start_idx],
                    end_time=df["end_time_et"].iloc[end_idx],
                )
            )

    for i, outcome in enumerate(outcomes):
        if i > 0 and gap_breaks[i - 1]:
            flush(i - 1)
            cur_len, cur_dir = 0, None
        if outcome == cur_dir:
            cur_len += 1
        else:
            flush(i - 1)
            cur_dir, cur_len, cur_start_idx = outcome, 1, i
    flush(len(outcomes) - 1)

    return runs


def direction_count_table(lengths: list[int], max_len: int) -> pd.DataFrame:
    """Per-length count(s)/reached(s)/p1(s) table for one direction only
    (same shape as streak_table.py::build_streak_table, minus the CI)."""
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
        rows.append({"s": s, "count_s": c, "reached_s": r, "p1_pct": round(100 * c / r, 2)})
    return pd.DataFrame(rows)


def reached_counts(lengths: list[int], max_len: int) -> dict[int, int]:
    """reached(s) = number of runs whose length is >= s, for s in 1..max_len.
    reached(max_len + 1) is implicitly 0 (nothing runs longer than the max)."""
    reached: dict[int, int] = {max_len + 1: 0}
    running = 0
    for s in range(max_len, 0, -1):
        running += sum(1 for l in lengths if l == s)
        reached[s] = running
    return reached


def continue_rate_table(up_lengths: list[int], down_lengths: list[int], max_len: int) -> pd.DataFrame:
    """continue_rate(s) = reached(s+1) / reached(s) -- probability a streak
    that has already reached length s goes on to reach s+1, i.e. 1 - p1(s).
    gap = continue_rate_UP(s) - continue_rate_DOWN(s): positive means UP
    streaks are "stickier" (more likely to extend) at that length than DOWN."""
    reached_up = reached_counts(up_lengths, max_len)
    reached_down = reached_counts(down_lengths, max_len)

    rows = []
    for s in range(1, max_len + 1):
        ru, rd = reached_up[s], reached_down[s]
        cont_up = 100 * reached_up[s + 1] / ru if ru else float("nan")
        cont_down = 100 * reached_down[s + 1] / rd if rd else float("nan")
        gap = cont_up - cont_down if ru and rd else float("nan")
        rows.append(
            {
                "s": s,
                "reached_UP_s": ru,
                "reached_DOWN_s": rd,
                "continue_rate_UP_pct": round(cont_up, 2) if ru else float("nan"),
                "continue_rate_DOWN_pct": round(cont_down, 2) if rd else float("nan"),
                "gap_pct": round(gap, 2) if ru and rd else float("nan"),
            }
        )
    return pd.DataFrame(rows)


def analyze(outcomes_path: Path, interval: str) -> None:
    df = pd.read_csv(outcomes_path).sort_values("start_ts").reset_index(drop=True)
    runs = compute_runs(df)

    up_runs = [r for r in runs if r.direction == "UP"]
    down_runs = [r for r in runs if r.direction == "DOWN"]
    up_lengths = [r.length for r in up_runs]
    down_lengths = [r.length for r in down_runs]

    longest_up = max(up_runs, key=lambda r: r.length)
    longest_down = max(down_runs, key=lambda r: r.length)

    up_candles = sum(up_lengths)
    down_candles = sum(down_lengths)
    total_candles = up_candles + down_candles

    mean_up, mean_down = statistics.mean(up_lengths), statistics.mean(down_lengths)
    median_up, median_down = statistics.median(up_lengths), statistics.median(down_lengths)
    stdev_up = statistics.stdev(up_lengths) if len(up_lengths) > 1 else 0.0
    stdev_down = statistics.stdev(down_lengths) if len(down_lengths) > 1 else 0.0

    longer_direction = "DOWN" if mean_down > mean_up else ("UP" if mean_up > mean_down else "TIE")
    mean_ratio = (mean_down / mean_up) if mean_up else float("nan")

    max_len = max(max(up_lengths), max(down_lengths))
    up_table = direction_count_table(up_lengths, max_len).rename(
        columns={"count_s": "up_count_s", "reached_s": "up_reached_s", "p1_pct": "up_p1_pct"}
    )
    down_table = direction_count_table(down_lengths, max_len).rename(
        columns={"count_s": "down_count_s", "reached_s": "down_reached_s", "p1_pct": "down_p1_pct"}
    )
    combined = pd.merge(up_table, down_table, on="s", how="outer").sort_values("s").reset_index(drop=True)

    table_path = DATA_DIR / f"btc_updown_{interval}_direction_streak_table.csv"
    combined.to_csv(table_path, index=False)

    cont_table = continue_rate_table(up_lengths, down_lengths, max_len)
    cont_table_path = DATA_DIR / f"btc_updown_{interval}_continue_rate_table.csv"
    cont_table.to_csv(cont_table_path, index=False)

    summary_lines = [
        f"total_candles: {total_candles}",
        f"up_candles: {up_candles} ({100 * up_candles / total_candles:.2f}%)",
        f"down_candles: {down_candles} ({100 * down_candles / total_candles:.2f}%)",
        f"up_runs: {len(up_runs)}",
        f"down_runs: {len(down_runs)}",
        f"up_down_run_count_ratio: {len(up_runs) / len(down_runs):.4f}",
        f"mean_up_streak_length: {mean_up:.4f}",
        f"mean_down_streak_length: {mean_down:.4f}",
        f"mean_length_ratio_down_over_up: {mean_ratio:.4f}",
        f"median_up_streak_length: {median_up}",
        f"median_down_streak_length: {median_down}",
        f"stdev_up_streak_length: {stdev_up:.4f}",
        f"stdev_down_streak_length: {stdev_down:.4f}",
        f"longest_up_streak: {longest_up.length}  ({longest_up.start_time} -> {longest_up.end_time})",
        f"longest_down_streak: {longest_down.length}  ({longest_down.start_time} -> {longest_down.end_time})",
        f"longer_on_average: {longer_direction}",
    ]
    summary_path = DATA_DIR / f"btc_updown_{interval}_direction_streak_summary.txt"
    summary_path.write_text("\n".join(summary_lines) + "\n", encoding="utf-8")

    print(f"\n{'=' * 70}\n{interval} BTC Up/Down direction comparison\n{'=' * 70}")
    for line in summary_lines:
        print(line)
    print(f"\nSaved table: {table_path}")
    print(f"Saved summary: {summary_path}")

    print(f"\n{'s':>3} {'reached_UP':>10} {'reached_DOWN':>12} {'cont_UP%':>9} {'cont_DOWN%':>11} {'gap%':>7}")
    for row in cont_table.itertuples():
        ru = "" if pd.isna(row.reached_UP_s) else f"{row.reached_UP_s:.0f}"
        rd = "" if pd.isna(row.reached_DOWN_s) else f"{row.reached_DOWN_s:.0f}"
        cu = "" if pd.isna(row.continue_rate_UP_pct) else f"{row.continue_rate_UP_pct:.2f}"
        cd = "" if pd.isna(row.continue_rate_DOWN_pct) else f"{row.continue_rate_DOWN_pct:.2f}"
        g = "" if pd.isna(row.gap_pct) else f"{row.gap_pct:+.2f}"
        print(f"{row.s:>3} {ru:>10} {rd:>12} {cu:>9} {cd:>11} {g:>7}")
    print(f"Saved continuation-rate table: {cont_table_path}")

    plot_comparison(up_lengths, down_lengths, interval)


def plot_comparison(up_lengths: list[int], down_lengths: list[int], interval: str) -> None:
    """Two-panel PNG: (1) count(s) distribution, UP vs DOWN, log-scale bars,
    the direct answer to "which streak length is more common per direction";
    (2) survival curve P(streak reaches >= s), UP vs DOWN overlaid, the
    direct answer to "which direction tends to run longer"."""
    max_len = max(max(up_lengths), max(down_lengths))

    up_count = {s: up_lengths.count(s) for s in range(1, max_len + 1)}
    down_count = {s: down_lengths.count(s) for s in range(1, max_len + 1)}

    def survival(lengths: list[int]) -> list[float]:
        n = len(lengths)
        return [100 * sum(1 for l in lengths if l >= s) / n for s in range(1, max_len + 1)]

    up_survival = survival(up_lengths)
    down_survival = survival(down_lengths)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14, 5.5))

    xs = list(range(1, max_len + 1))
    width = 0.4
    ax1.bar([x - width / 2 for x in xs], [up_count[s] for s in xs], width=width, color="#2a9d5c", label="UP (green)")
    ax1.bar([x + width / 2 for x in xs], [down_count[s] for s in xs], width=width, color="#e34948", label="DOWN (red)")
    ax1.set_yscale("log")
    ax1.set_xlabel("Streak length s")
    ax1.set_ylabel("count(s)  (log scale)")
    ax1.set_title(f"BTC {interval}: streak-length distribution by direction")
    ax1.legend()

    ax2.plot(xs, up_survival, color="#2a9d5c", marker="o", markersize=3, label="UP (green)")
    ax2.plot(xs, down_survival, color="#e34948", marker="o", markersize=3, label="DOWN (red)")
    ax2.set_xlabel("Streak length s")
    ax2.set_ylabel("P(streak reaches >= s)  %")
    ax2.set_title(f"BTC {interval}: survival curve by direction")
    ax2.legend()

    fig.tight_layout()
    out_path = DATA_DIR / f"btc_updown_{interval}_direction_comparison.png"
    plt.savefig(out_path, dpi=150)
    plt.close()
    print(f"Saved {out_path}")


if __name__ == "__main__":
    for interval in ("5m", "15m"):
        outcomes_path = DATA_DIR / f"btc_updown_{interval}_outcomes.csv"
        if outcomes_path.exists():
            analyze(outcomes_path, interval)
