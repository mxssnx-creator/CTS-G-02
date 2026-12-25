#!/usr/bin/env python3
"""Long hourly history and funding rates from BingX's public market API.

  python3 scripts/history_long.py DATA_DIR --symbols 150 --days 730
SYMBOL.npy: [time s, open, high, low, close, volume]; SYMBOL.funding.npy: [time s, rate].
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from walkforward import API, _get  # noqa: E402


def pages(url: str, key: str, start: int, end: int) -> dict:
    """Walk backwards by endTime until `start` (ms) or the history ends."""
    got: dict = {}
    while end > start:
        data = _get(f"{url}&endTime={end}")
        if not data:
            break
        for r in data:
            got[int(r[key])] = r
        first = min(int(r[key]) for r in data)
        if first >= end:
            break
        end = first - 1
        time.sleep(0.2)
    return {k: v for k, v in got.items() if k >= start}


def one(args: tuple) -> None:
    out, sym, start, end = args
    fn = os.path.join(out, sym + ".npy")
    if not os.path.exists(fn):
        got = pages(f"{API}/openApi/swap/v3/quote/klines?symbol={sym}&interval=1h&limit=1440", "time", start, end)
        arr = [(k / 1000, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), float(r["volume"]))
               for k, r in sorted(got.items()) if k < end]
        if arr:
            np.save(fn, np.array(arr))
    fn = os.path.join(out, sym + ".funding.npy")
    if not os.path.exists(fn):
        got: dict = {}
        hi = end
        while hi > start:                                   # this endpoint wants both bounds
            lo = max(start, hi - 200 * 86_400_000)
            for r in _get(f"{API}/openApi/swap/v2/quote/fundingRate?symbol={sym}&limit=1000&startTime={lo}&endTime={hi}") or []:
                got[int(r["fundingTime"])] = float(r["fundingRate"])
            hi = lo - 1
            time.sleep(0.2)
        if got:
            np.save(fn, np.array([(k / 1000, v) for k, v in sorted(got.items())]))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--symbols", type=int, default=150)
    ap.add_argument("--days", type=int, default=730)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    listed = {c["symbol"] for c in _get(API + "/openApi/swap/v2/quote/contracts")
              if c.get("symbol", "").endswith("-USDT") and str(c.get("status")) == "1"}
    rows = [t for t in _get(API + "/openApi/swap/v2/quote/ticker")
            if t["symbol"] in listed and not re.match(r"^(NC|USDC|FDUSD|TUSD|DAI|EUR)", t["symbol"])]
    rows.sort(key=lambda t: -float(t.get("quoteVolume") or 0))
    syms = [t["symbol"] for t in rows[: a.symbols]]
    with open(os.path.join(a.out, "universe.json"), "w") as f:
        json.dump(syms, f)
    end = int(time.time() // 3600 * 3600) * 1000
    start = end - a.days * 86_400_000
    t0 = time.time()

    def safe(sym: str) -> None:
        try:
            one((a.out, sym, start, end))
        except Exception as exc:
            print(sym, type(exc).__name__, exc, flush=True)

    with ThreadPoolExecutor(4) as ex:
        for i, _ in enumerate(ex.map(safe, syms)):
            if i % 25 == 0:
                print(f"{i}/{len(syms)} {time.time() - t0:.0f}s", flush=True)
    print(f"done in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
