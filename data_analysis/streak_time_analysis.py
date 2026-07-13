"""
Streak timing analysis - when do long streaks actually happen?

Reads a clean timestamp+outcome CSV (see telonex_pipeline.py's
save_clean_timestamp_outcome() -- timestamp is Unix *seconds*, outcome is
UP/DOWN), reconstructs each streak with its start time, and produces four
charts:

  1. streak_by_hour.png          - avg/max streak length + % long-streak
                                    rate by hour of day (UTC)
  2. streak_by_weekday.png       - avg streak length + streak count by
                                    day of week (UTC)
  3. streak_over_time.png        - p1(track_s) win rate and streak
                                    volume by calendar month -- the
                                    "is the edge decaying" chart
  4. streak_timeline_spikes.png  - every individual streak >= min_length,
                                    plotted at its own exact length and
                                    exact start time -- nothing
                                    aggregated, so real spikes show up as
                                    spikes instead of getting smoothed
                                    into an average

Run:
    python streak_time_analysis.py btc_updown_5m_clean.csv [track_s]

A bare filename (no directory) is resolved against data_analysis/telonex_data/
first, then the current directory. Output PNGs are written next to the
input CSV, prefixed with its own stem (so a 5m run and a 15m run never
overwrite each other's charts).

Requires: pip install pandas matplotlib
"""

from __future__ import annotations

import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

DATA_DIR = Path(__file__).resolve().parent / "telonex_data"


def resolve_csv_path(raw: str) -> Path:
    candidate = Path(raw)
    if candidate.exists():
        return candidate
    in_data_dir = DATA_DIR / raw
    if in_data_dir.exists():
        return in_data_dir
    raise FileNotFoundError(f"Could not find {raw!r} as given or under {DATA_DIR}")


def load_and_reconstruct_streaks(csv_path: Path) -> pd.DataFrame:
    """Reads timestamp,outcome and reconstructs every completed streak
    with its start time and length.

    timestamp is Unix seconds (see telonex_pipeline.py::build_outcome_history
    -- parsed from each market's own slug, not the dataset's start_date_us,
    which turns out to mean something else entirely).

    A streak resets not just on a direction change but also on any gap
    between consecutive candle timestamps -- a handful of missing/
    unresolved windows exist in the raw history, and a streak should
    never silently bridge a gap that isn't actually contiguous data.
    """
    df = pd.read_csv(csv_path).sort_values("timestamp").reset_index(drop=True)
    df["dt"] = pd.to_datetime(df["timestamp"], unit="s", utc=True)

    step = df["timestamp"].diff().mode().iloc[0]

    streaks = []
    cur_len, cur_dir, cur_start = 1, df["outcome"].iloc[0], df["dt"].iloc[0]

    for i in range(1, len(df)):
        outcome = df["outcome"].iloc[i]
        gap = df["timestamp"].iloc[i] - df["timestamp"].iloc[i - 1] != step
        if outcome == cur_dir and not gap:
            cur_len += 1
        else:
            streaks.append({"start_dt": cur_start, "length": cur_len})
            cur_dir, cur_len, cur_start = outcome, 1, df["dt"].iloc[i]
    streaks.append({"start_dt": cur_start, "length": cur_len})

    return pd.DataFrame(streaks)


def plot_by_hour(streaks: pd.DataFrame, out_path: Path, track_s: int) -> None:
    streaks = streaks.copy()
    streaks["hour"] = streaks["start_dt"].dt.hour
    streaks["is_long"] = streaks["length"] >= track_s + 3

    grouped = streaks.groupby("hour")["length"].agg(["mean", "max", "count"])
    long_streak_rate = streaks.groupby("hour")["is_long"].mean()

    fig, ax1 = plt.subplots(figsize=(10, 5))
    ax1.bar(grouped.index, grouped["mean"], color="#2a78d6", alpha=0.7, label="Avg streak length")
    ax1.set_xlabel("Hour of day (UTC)")
    ax1.set_ylabel("Average streak length", color="#2a78d6")
    ax1.set_xticks(range(0, 24))

    ax2 = ax1.twinx()
    ax2.plot(long_streak_rate.index, long_streak_rate.values * 100, color="#e34948", marker="o", label="% long streaks")
    ax2.set_ylabel(f"% of streaks reaching {track_s + 3}+", color="#e34948")

    plt.title("Streak behavior by hour of day")
    fig.tight_layout()
    plt.savefig(out_path, dpi=150)
    plt.close()
    print(f"Saved {out_path}")


def plot_by_weekday(streaks: pd.DataFrame, out_path: Path) -> None:
    streaks = streaks.copy()
    streaks["weekday"] = streaks["start_dt"].dt.day_name()
    order = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

    grouped = streaks.groupby("weekday")["length"].mean().reindex(order)
    counts = streaks.groupby("weekday")["length"].count().reindex(order)

    fig, ax1 = plt.subplots(figsize=(10, 5))
    ax1.bar(order, grouped.values, color="#2a78d6", alpha=0.7)
    ax1.set_ylabel("Average streak length", color="#2a78d6")

    ax2 = ax1.twinx()
    ax2.plot(order, counts.values, color="#e34948", marker="o")
    ax2.set_ylabel("Number of streaks", color="#e34948")

    plt.title("Streak behavior by day of week (UTC)")
    fig.tight_layout()
    plt.savefig(out_path, dpi=150)
    plt.close()
    print(f"Saved {out_path}")


def plot_over_time(streaks: pd.DataFrame, out_path: Path, track_s: int) -> None:
    streaks = streaks.copy()
    streaks["month"] = streaks["start_dt"].dt.to_period("M").astype(str)
    streaks["is_track"] = streaks["length"] == track_s

    monthly_p1 = streaks.groupby("month")["is_track"].mean() * 100
    monthly_count = streaks.groupby("month")["length"].count()

    fig, ax1 = plt.subplots(figsize=(12, 5))
    ax1.plot(monthly_p1.index, monthly_p1.values, color="#e34948", marker="o", label=f"p1({track_s}) %")
    ax1.axhline(50, color="gray", linestyle="--", linewidth=1)
    ax1.set_ylabel(f"p1({track_s}) win rate %", color="#e34948")
    plt.xticks(rotation=45, ha="right")

    ax2 = ax1.twinx()
    ax2.bar(monthly_count.index, monthly_count.values, color="#2a78d6", alpha=0.3)
    ax2.set_ylabel("Streaks per month", color="#2a78d6")

    plt.title(f"p1({track_s}) win rate and streak volume over calendar time")
    fig.tight_layout()
    plt.savefig(out_path, dpi=150)
    plt.close()
    print(f"Saved {out_path}")


def plot_streak_timeline(streaks: pd.DataFrame, out_path: Path, min_length: int = 4) -> None:
    """Every completed streak is its own point on the timeline, plotted at
    its exact length. A streak of 4 and a streak of 5 are two completely
    separate points -- nothing here aggregates or folds one into another.

    min_length filters out the very short, extremely frequent streaks
    (1, 2, 3) so the chart isn't just a dense wall of noise -- those
    happen constantly and would drown out the rarer, more interesting
    longer streaks. Pass min_length=1 for everything.
    """
    tall = streaks[streaks["length"] >= min_length].copy()

    fig, ax = plt.subplots(figsize=(14, 5))
    ax.vlines(tall["start_dt"], 0, tall["length"], color="#2a78d6", linewidth=0.8, alpha=0.6)
    ax.scatter(tall["start_dt"], tall["length"], color="#e34948", s=12, zorder=3)

    ax.set_ylabel("Streak length")
    ax.set_xlabel("Time")
    ax.set_title(f"Every individual streak >= length {min_length}, plotted at its own exact length")
    ax.set_ylim(bottom=0)
    plt.xticks(rotation=45, ha="right")
    fig.tight_layout()
    plt.savefig(out_path, dpi=150)
    plt.close()
    print(f"Saved {out_path} ({len(tall)} streaks >= {min_length} plotted)")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python streak_time_analysis.py path/to/clean.csv [track_s]")
        sys.exit(1)

    csv_path = resolve_csv_path(sys.argv[1])
    track_s = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    out_dir = csv_path.resolve().parent
    stem = csv_path.stem

    streaks = load_and_reconstruct_streaks(csv_path)
    print(f"Reconstructed {len(streaks)} streaks from {csv_path}")

    plot_by_hour(streaks, out_dir / f"{stem}_streak_by_hour.png", track_s)
    plot_by_weekday(streaks, out_dir / f"{stem}_streak_by_weekday.png")
    plot_over_time(streaks, out_dir / f"{stem}_streak_over_time.png", track_s)
    plot_streak_timeline(streaks, out_dir / f"{stem}_streak_timeline_spikes.png", min_length=4)