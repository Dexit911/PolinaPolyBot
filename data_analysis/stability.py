"""
Market Stability Indicator
---------------------------
Pulls free public data from Binance Futures API and computes a
"stability score" (0-100) meant to answer: is it safe to trade right now?

Data sources:
  - Klines (OHLCV)       -> Binance, free, no key -- used to compute ATR ratio
                            (short-term vs long-term volatility)
  - Funding rate history -> Binance, free, no key -- used to detect
                            crowded/extreme positioning
  - Liquidation history  -> Coinalyze, free tier, needs an API key -- Binance
                            has no free historical REST endpoint for this, only
                            a live websocket, so we go through Coinalyze
                            instead. Set COINALYZE_API_KEY in .env (get a key
                            at coinalyze.net -> account settings). Without a
                            key, get_liquidations() just returns None and the
                            liquidation component of the score is skipped.

Usage:
  python stability.py                                    -> checks current market now
  python stability.py "2026-07-29 17:00"                 -> checks a specific MSK time
  python stability.py "2026-07-29 17:00" 35 5             -> sweeps 17:00 to 17:35 MSK
                                                             in 5-minute steps
"""

import os
import sys
import requests
import statistics
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv()

BINANCE_BASE = "https://fapi.binance.com"
COINALYZE_BASE = "https://api.coinalyze.net/v1"
COINALYZE_API_KEY = os.getenv("COINALYZE_API_KEY")
SYMBOL = "BTCUSDT"
MSK_OFFSET = timedelta(hours=3)  # Moscow is UTC+3, no DST

# Binance USDT-M perp symbol -> Coinalyze symbol (exchange-suffixed; .A = Binance)
COINALYZE_SYMBOL_MAP = {
    "BTCUSDT": "BTCUSDT_PERP.A",
    "ETHUSDT": "ETHUSDT_PERP.A",
    "SOLUSDT": "SOLUSDT_PERP.A",
    "BNBUSDT": "BNBUSDT_PERP.A",
    "DOGEUSDT": "DOGEUSDT_PERP.A",
    "XRPUSDT": "XRPUSDT_PERP.A",
    "HYPEUSDT": "HYPEUSDT_PERP.A",
}


def to_utc_ms(dt_msk: datetime) -> int:
    """Convert a naive MSK datetime to a UTC millisecond timestamp."""
    dt_utc = dt_msk - MSK_OFFSET
    dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    return int(dt_utc.timestamp() * 1000)


def get_klines(end_time_ms: int, symbol: str = SYMBOL, interval: str = "1m", limit: int = 200):
    """Fetch OHLCV candles ending at end_time_ms."""
    url = f"{BINANCE_BASE}/fapi/v1/klines"
    params = {
        "symbol": symbol,
        "interval": interval,
        "endTime": end_time_ms,
        "limit": limit,
    }
    r = requests.get(url, params=params, timeout=10)
    r.raise_for_status()
    raw = r.json()
    candles = []
    for c in raw:
        candles.append({
            "open_time": c[0],
            "open": float(c[1]),
            "high": float(c[2]),
            "low": float(c[3]),
            "close": float(c[4]),
            "volume": float(c[5]),
        })
    return candles


def true_range(prev_close, high, low):
    return max(high - low, abs(high - prev_close), abs(low - prev_close))


def atr(candles, period):
    """Average True Range over the last `period` candles."""
    trs = []
    for i in range(1, len(candles)):
        trs.append(true_range(candles[i - 1]["close"], candles[i]["high"], candles[i]["low"]))
    if len(trs) < period:
        return None
    return statistics.mean(trs[-period:])


def get_funding_rate(end_time_ms: int, symbol: str = SYMBOL):
    """Most recent funding rate at/before end_time_ms."""
    url = f"{BINANCE_BASE}/fapi/v1/fundingRate"
    params = {"symbol": symbol, "endTime": end_time_ms, "limit": 1}
    r = requests.get(url, params=params, timeout=10)
    r.raise_for_status()
    data = r.json()
    if not data:
        return None
    return float(data[-1]["fundingRate"])


def get_liquidations(end_time_ms: int, symbol: str = SYMBOL, lookback_minutes: int = 15):
    """
    Total long+short liquidation $ volume in the `lookback_minutes` window
    ending at end_time_ms, via Coinalyze's liquidation-history endpoint.

    Returns None (never raises) if COINALYZE_API_KEY isn't set, the symbol
    has no Coinalyze mapping, or the request fails for any reason -- this is
    a soft signal, not something a score computation should ever hard-fail
    on.
    """
    if not COINALYZE_API_KEY:
        return None
    coinalyze_symbol = COINALYZE_SYMBOL_MAP.get(symbol)
    if coinalyze_symbol is None:
        return None

    to_sec = end_time_ms // 1000
    from_sec = to_sec - lookback_minutes * 60
    params = {
        "symbols": coinalyze_symbol,
        "interval": "1min",
        "from": from_sec,
        "to": to_sec,
        "convert_to_usd": "true",
        "api_key": COINALYZE_API_KEY,
    }
    try:
        r = requests.get(f"{COINALYZE_BASE}/liquidation-history", params=params, timeout=10)
        r.raise_for_status()
        data = r.json()
        if not data:
            return None
        history = data[0].get("history", [])
        return sum(float(point.get("l", 0)) + float(point.get("s", 0)) for point in history)
    except Exception:
        return None


def compute_stability_score(end_time_ms: int, symbol: str = SYMBOL):
    candles = get_klines(end_time_ms, symbol=symbol, interval="1m", limit=200)
    if len(candles) < 110:
        raise RuntimeError("Not enough candle data returned")

    atr_short = atr(candles, 14)
    atr_long = atr(candles, 100)
    atr_ratio = atr_short / atr_long if atr_long else None

    funding = get_funding_rate(end_time_ms, symbol=symbol)
    liquidations = get_liquidations(end_time_ms, symbol=symbol)

    score = 100
    flags = []

    # 1. Volatility regime -- disconnected from the score for now (kept in the
    #    returned atr_ratio/flags for reference) to isolate liquidations'
    #    effect on the score while correlating against trade history.
    if atr_ratio is not None:
        if atr_ratio > 1.4:
            flags.append(f"ATR spike: short-term volatility is {atr_ratio:.2f}x the long-term average")
        elif atr_ratio > 1.2:
            flags.append(f"ATR elevated: {atr_ratio:.2f}x long-term average")

    # 2. Funding rate extremity (rough thresholds, tune from your own backtests)
    if funding is not None:
        if abs(funding) > 0.0006:
            score -= 20
            flags.append(f"Funding rate extreme: {funding:.5f} ({'long' if funding > 0 else 'short'}-crowded)")
        elif abs(funding) > 0.0003:
            score -= 10
            flags.append(f"Funding rate elevated: {funding:.5f}")

    # 3. Liquidations (only if you've wired up a real data source)
    if liquidations is not None:
        # example thresholding, adjust once you have real numbers
        if liquidations > 3_000_000:
            score -= 30
            flags.append(f"Liquidation spike: ${liquidations:,.0f} in window")

    score = max(0, score)
    return {
        "score": score,
        "atr_short": atr_short,
        "atr_long": atr_long,
        "atr_ratio": atr_ratio,
        "funding_rate": funding,
        "liquidations": liquidations,
        "flags": flags,
        "tradeable": score >= 70,
    }


def main():
    if len(sys.argv) > 1:
        dt_str = sys.argv[1]
        start_msk = datetime.strptime(dt_str, "%Y-%m-%d %H:%M")
    else:
        start_msk = datetime.utcnow() + MSK_OFFSET  # "now" in MSK

    duration_min = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    step_min = int(sys.argv[3]) if len(sys.argv) > 3 else 5

    end_msk = start_msk + timedelta(minutes=duration_min)
    dt_msk = start_msk
    while dt_msk <= end_msk:
        end_ms = to_utc_ms(dt_msk)
        result = compute_stability_score(end_ms)

        print(f"\nStability check for {dt_msk.strftime('%Y-%m-%d %H:%M')} MSK ({SYMBOL})")
        print("-" * 55)
        print(f"ATR(14):        {result['atr_short']:.2f}")
        print(f"ATR(100):       {result['atr_long']:.2f}")
        print(f"ATR ratio:      {result['atr_ratio']:.2f}")
        if result["funding_rate"] is not None:
            print(f"Funding rate:   {result['funding_rate']:.5f}")
        if result["liquidations"] is not None:
            print(f"Liquidations:   ${result['liquidations']:,.0f}")
        print(f"\nStability score: {result['score']}/100")
        print(f"Tradeable:        {'YES' if result['tradeable'] else 'NO - stand down'}")
        if result["flags"]:
            print("\nFlags:")
            for f in result["flags"]:
                print(f"  - {f}")

        dt_msk += timedelta(minutes=step_min)


if __name__ == "__main__":
    main()