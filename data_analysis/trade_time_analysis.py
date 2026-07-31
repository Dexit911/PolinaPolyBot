"""
Trade timing analysis - what time of day (and day of week) does this bot
actually place trades?

Reads logs/trade_history.jsonl (trading/trade_history.py::SessionRecord --
one line per finished session, across every bot start and every bot_id) and
buckets every *traded* row by when the trade actually fired.

Prefers entered_at_ms (the real trade-entry timestamp) and falls back to
resolved_at_ms -- when the session was settled, up to a full window later --
for rows written before entered_at_ms existed. Rows needing that fallback
are counted and reported separately so an approximate answer is never
silently mistaken for an exact one.

Run:
    python data_analysis/trade_time_analysis.py [path/to/trade_history.jsonl] [--utc]

Timestamps are bucketed in the local system timezone by default; pass
--utc to bucket in UTC instead. Output: an hour-of-day and day-of-week
trade-count table printed to the console, plus trade_by_hour.png /
trade_by_weekday.png saved next to the input file.

Requires: pip install pandas matplotlib
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trading.trade_history import DEFAULT_TRADE_HISTORY_PATH, load_trade_history  # noqa: E402

WEEKDAY_ORDER = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def build_trade_frame(path: Path, *, utc: bool) -> pd.DataFrame:
    history = load_trade_history(path)
    rows = []
    for record in history.records:
        if not record.traded:
            continue
        approx = record.entered_at_ms is None
        ts_ms = record.entered_at_ms if not approx else record.resolved_at_ms
        rows.append(
            {
                "ts_ms": ts_ms,
                "approx": approx,
                "bot_id": record.bot_id or "(untagged)",
                "market_key": record.market_key or "(untagged)",
                "won": record.won,
            }
        )

    df = pd.DataFrame(rows)
    if df.empty:
        return df

    df["dt"] = pd.to_datetime(df["ts_ms"], unit="ms", utc=True)
    if not utc:
        df["dt"] = df["dt"].dt.tz_convert(datetime.now().astimezone().tzinfo)
    df["hour"] = df["dt"].dt.hour
    df["weekday"] = df["dt"].dt.day_name()
    return df


def print_summary(df: pd.DataFrame, *, utc: bool) -> None:
    tz_label = "UTC" if utc else "local time"
    total = len(df)
    approx_count = int(df["approx"].sum())

    print(f"{total} trades placed, bucketed by {tz_label}.")
    if approx_count:
        print(
            f"  {approx_count} of these predate entered_at_ms and use resolved_at_ms "
            f"instead (off by up to one session window -- rarely enough to cross an "
            f"hour boundary, but not exact)."
        )
    print()

    by_hour = df.groupby("hour").size().reindex(range(24), fill_value=0)
    print("Trades by hour:")
    peak_hour = by_hour.idxmax()
    for hour, count in by_hour.items():
        marker = "  <-- most active" if hour == peak_hour and count > 0 else ""
        bar = "#" * count
        print(f"  {hour:02d}:00  {count:3d}  {bar}{marker}")
    print(f"\nMost active hour: {peak_hour:02d}:00-{peak_hour:02d}:59 ({tz_label}), {by_hour.max()} trades")

    print("\nTrades by day of week:")
    by_weekday = df.groupby("weekday").size().reindex(WEEKDAY_ORDER, fill_value=0)
    for day, count in by_weekday.items():
        print(f"  {day:<10s} {count:3d}  {'#' * count}")

    print("\nTrades by bot:")
    by_bot = df.groupby("bot_id").size().sort_values(ascending=False)
    for bot_id, count in by_bot.items():
        print(f"  {bot_id:<15s} {count:3d}")


def plot_by_hour(df: pd.DataFrame, out_path: Path, *, utc: bool) -> None:
    by_hour = df.groupby("hour").size().reindex(range(24), fill_value=0)
    tz_label = "UTC" if utc else "local time"

    fig, ax = plt.subplots(figsize=(10, 5))
    ax.bar(by_hour.index, by_hour.values, color="#2a78d6", alpha=0.85)
    ax.set_xlabel(f"Hour of day ({tz_label})")
    ax.set_ylabel("Trades placed")
    ax.set_xticks(range(0, 24))
    ax.set_title("When trades actually fire, by hour of day")
    fig.tight_layout()
    plt.savefig(out_path, dpi=150)
    plt.close()
    print(f"\nSaved {out_path}")


def plot_by_weekday(df: pd.DataFrame, out_path: Path, *, utc: bool) -> None:
    by_weekday = df.groupby("weekday").size().reindex(WEEKDAY_ORDER, fill_value=0)
    tz_label = "UTC" if utc else "local time"

    fig, ax = plt.subplots(figsize=(10, 5))
    ax.bar(WEEKDAY_ORDER, by_weekday.values, color="#2a78d6", alpha=0.85)
    ax.set_ylabel("Trades placed")
    ax.set_title(f"When trades actually fire, by day of week ({tz_label})")
    fig.tight_layout()
    plt.savefig(out_path, dpi=150)
    plt.close()
    print(f"Saved {out_path}")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--utc"]
    utc = "--utc" in sys.argv[1:]
    path = Path(args[0]) if args else DEFAULT_TRADE_HISTORY_PATH

    if not path.exists():
        print(f"No trade history found at {path}")
        sys.exit(1)

    df = build_trade_frame(path, utc=utc)
    if df.empty:
        print(f"{path} has no traded sessions yet -- nothing to analyze.")
        sys.exit(0)

    print_summary(df, utc=utc)

    out_dir = path.resolve().parent
    plot_by_hour(df, out_dir / "trade_by_hour.png", utc=utc)
    plot_by_weekday(df, out_dir / "trade_by_weekday.png", utc=utc)
