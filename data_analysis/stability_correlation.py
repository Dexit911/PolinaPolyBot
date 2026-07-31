"""
Stability score vs. actual trade outcome
------------------------------------------
Reads real polina-strategy trades out of logs/trade_history.jsonl and runs
stability.py's compute_stability_score() for each trade's resolution
timestamp, to look for a "red line" -- some stability metric that's visibly
worse on the LOSS rows than the WIN rows.

Run:
    python data_analysis/stability_correlation.py

Writes data_analysis/stability_vs_trades.csv and prints a WIN vs LOSS
summary to the console.

Requires: pip install requests
"""

from __future__ import annotations

import csv
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from stability import compute_stability_score, MSK_OFFSET  # noqa: E402
from datetime import datetime, timezone  # noqa: E402

SYMBOL_MAP = {"btc": "BTCUSDT", "eth": "ETHUSDT", "sol": "SOLUSDT", "bnb": "BNBUSDT", "doge": "DOGEUSDT", "xrp": "XRPUSDT", "hype": "HYPEUSDT"}

TRADE_HISTORY_PATH = Path(__file__).resolve().parent.parent / "logs" / "trade_history.jsonl"


def load_trades(strategy_key: str = "polina"):
    trades = []
    with TRADE_HISTORY_PATH.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if r.get("strategy_key") != strategy_key or not r.get("traded"):
                continue
            won = r.get("won")
            if won is None:
                continue
            coin = r["market_slug"].split("-updown-")[0]
            if coin not in SYMBOL_MAP:
                continue
            dt_msk = datetime.fromtimestamp(r["resolved_at_ms"] / 1000, tz=timezone.utc) + MSK_OFFSET
            trades.append(
                {
                    "time": dt_msk.strftime("%Y-%m-%d %H:%M:%S"),
                    "resolved_at_ms": r["resolved_at_ms"],
                    "market": r["market_slug"],
                    "result": "WIN" if won else "LOSS",
                    "pnl": r.get("pnl_usd"),
                    "symbol": SYMBOL_MAP[coin],
                }
            )
    trades.sort(key=lambda t: t["resolved_at_ms"], reverse=True)
    return trades


def main():
    trades = load_trades()
    rows = []
    failures = []

    for t in trades:
        end_ms = t["resolved_at_ms"]
        try:
            result = compute_stability_score(end_ms, symbol=t["symbol"])
        except Exception as exc:
            failures.append((t["market"], str(exc)))
            continue
        rows.append(
            {
                "time": t["time"],
                "market": t["market"],
                "result": t["result"],
                "pnl": t["pnl"],
                "symbol": t["symbol"],
                "stability_score": result["score"],
                "atr_ratio": result["atr_ratio"],
                "funding_rate": result["funding_rate"],
                "liquidations": result["liquidations"],
                "flags": "; ".join(result["flags"]),
            }
        )
        time.sleep(1.6)  # be polite to Coinalyze's 40 calls/min rate limit

    out_path = Path(__file__).resolve().parent / "stability_vs_trades.csv"
    with out_path.open("w", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["time", "market", "result", "pnl", "symbol", "stability_score", "atr_ratio", "funding_rate", "liquidations", "flags"],
        )
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} rows to {out_path}")

    if failures:
        print(f"\n{len(failures)} lookups failed:")
        for market, err in failures:
            print(f"  {market}: {err}")

    wins = [r for r in rows if r["result"] == "WIN"]
    losses = [r for r in rows if r["result"] == "LOSS"]

    def avg(vals):
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else None

    print(f"\n{len(wins)} WIN, {len(losses)} LOSS rows scored")
    print("-" * 76)
    print(f"{'':10s} {'avg score':>10s} {'avg ATR ratio':>14s} {'avg funding':>14s} {'avg liq $':>14s}")
    for label, group in (("WIN", wins), ("LOSS", losses)):
        score = avg([r["stability_score"] for r in group])
        atrr = avg([r["atr_ratio"] for r in group])
        fund = avg([r["funding_rate"] for r in group])
        liq = avg([r["liquidations"] for r in group])
        liq_str = f"{liq:14,.0f}" if liq is not None else f"{'n/a':>14s}"
        print(f"{label:10s} {score:10.1f} {atrr:14.3f} {fund if fund is None else fund:14.6f} {liq_str}")

    print("\nLOSS rows in detail:")
    for r in losses:
        print(
            f"  {r['time']} {r['market']:28s} score={r['stability_score']:3d} "
            f"atr_ratio={r['atr_ratio']:.3f} funding={r['funding_rate']:.6f} "
            f"liq={r['liquidations']} {r['flags']}"
        )


if __name__ == "__main__":
    main()