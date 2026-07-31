
"""
Raw BTC/USDT 1-second price history from Binance's public data archive.

The HF order-book dataset (download_hf_dataset.py) has no raw crypto price,
only the Polymarket Up/Down order book -- but Polina's actual signal
(strategies/polina.py, market/state.py::MarketSnapshot.price_difference) is
current_price - price_to_beat in raw USD, sourced live from Chainlink. To
backtest that signal against dataset history we need a real USD price
series to join in by timestamp. Binance BTCUSDT is used as a close proxy
for Chainlink's BTC/USD feed.


Pulls daily 1-second kline zips from https://data.binance.vision (no API
key, no rate limit -- static files on S3/CloudFront) and concatenates them
into one local parquet, keyed by second (open_time).

Run:
    python data_analysis/download_binance_prices.py [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--force]

Defaults to the BTC HF dataset's own span (2026-03-24 to 2026-05-18) if
--start/--end aren't given -- read from data_analysis/hf_data/btc_markets.parquet
if present. Cached per-day under data_analysis/binance_data/raw/, and
concatenated into data_analysis/binance_data/btcusdt_1s.parquet.

Requires: pip install pandas pyarrow requests
"""

from __future__ import annotations

import io
import sys
import zipfile
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import requests

SYMBOL = "BTCUSDT"
BASE_URL = "https://data.binance.vision/data/spot/daily/klines/{symbol}/1s/{symbol}-1s-{day}.zip"

OUT_DIR = Path(__file__).resolve().parent / "binance_data"
RAW_DIR = OUT_DIR / "raw"

KLINE_COLUMNS = [
    "open_time", "open", "high", "low", "close", "volume",
    "close_time", "quote_volume", "count",
    "taker_buy_volume", "taker_buy_quote_volume", "ignore",
]


def daterange(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def infer_default_range() -> tuple[date, date]:
    markets_path = Path(__file__).resolve().parent / "hf_data" / "btc_markets.parquet"
    if not markets_path.exists():
        raise SystemExit(
            "No --start/--end given and data_analysis/hf_data/btc_markets.parquet "
            "not found -- run download_hf_dataset.py first, or pass explicit dates."
        )
    markets = pd.read_parquet(markets_path, columns=["market_start", "market_end"])
    return markets["market_start"].min().date(), markets["market_end"].max().date()


def download_day(day: date, *, force: bool = False) -> pd.DataFrame | None:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    day_str = day.isoformat()
    cached = RAW_DIR / f"{SYMBOL}-1s-{day_str}.parquet"
    if cached.exists() and not force:
        return pd.read_parquet(cached)

    url = BASE_URL.format(symbol=SYMBOL, day=day_str)
    resp = requests.get(url, timeout=30)
    if resp.status_code == 404:
        print(f"  {day_str}: not available (404), skipping")
        return None
    resp.raise_for_status()

    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        csv_name = zf.namelist()[0]
        with zf.open(csv_name) as f:
            df = pd.read_csv(f, header=None, names=KLINE_COLUMNS)

    # Some daily files ship a text header row ("open_time,open,...") instead
    # of starting straight with data -- drop it if present.
    if not str(df.iloc[0]["open_time"]).lstrip("-").isdigit():
        df = df.iloc[1:]

    df["open_time"] = df["open_time"].astype("int64")
    df["open"] = df["open"].astype(float)
    df["close"] = df["close"].astype(float)
    df = df[["open_time", "open", "close"]]

    # Binance's daily kline archive has used seconds, milliseconds, and (as
    # of 2026) microseconds for open_time across its history -- detect the
    # unit from magnitude rather than assuming, and normalize to whole
    # seconds ("t") to match the HF ticks table's epoch-second "t" column.
    sample = int(df["open_time"].iloc[0])
    if sample >= 10**14:
        divisor = 1_000_000
    elif sample >= 10**11:
        divisor = 1_000
    else:
        divisor = 1
    df["t"] = df["open_time"] // divisor

    df.to_parquet(cached)
    return df


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--force"]
    force = "--force" in sys.argv[1:]
    start_arg = next((a.split("=", 1)[1] for a in args if a.startswith("--start=")), None)
    end_arg = next((a.split("=", 1)[1] for a in args if a.startswith("--end=")), None)

    if start_arg and end_arg:
        start_date = date.fromisoformat(start_arg)
        end_date = date.fromisoformat(end_arg)
    else:
        start_date, end_date = infer_default_range()

    print(f"Fetching BTCUSDT 1s klines {start_date} -> {end_date} ({(end_date - start_date).days + 1} days)")

    frames = []
    for day in daterange(start_date, end_date):
        df = download_day(day, force=force)
        if df is not None:
            frames.append(df)
            print(f"  {day}: {len(df)} rows (cached)")

    if not frames:
        print("No data downloaded.")
        sys.exit(1)

    combined = pd.concat(frames, ignore_index=True).drop_duplicates("open_time").sort_values("open_time")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUT_DIR / "btcusdt_1s.parquet"
    combined.to_parquet(out_path)
    print(f"\nSaved {len(combined)} total rows -> {out_path}")
