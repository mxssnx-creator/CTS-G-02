#!/usr/bin/env python3
"""Which last-N evaluation actually picks winners? Every candidate (scope, window, floor) is read from
results closed before the entry and scored on the positions it admits.

  python3 scripts/lastn_study.py DATA_DIR --symbols 40 --days 10 --end-offset-days 5
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from multiprocessing import Pool

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tradesim as ts  # noqa: E402
from walkforward import load, symbols_of  # noqa: E402
core = ts.core

SCOPES = ("set and symbol", "set, all symbols", "symbol, all steps")
WINDOWS = ((3,), (5,), (10,), (25,), (50,), (100,), (200,), (500,), (10, 50), (50, 200), (25, 100, 500))
FLOORS = (1.0, 1.5, 3.0)


def job(args: tuple) -> np.ndarray:
    """[half, scope, window, floor, (n, gain, loss, wins)]; last scope row 'all' is the ungated base."""
    sig, tf, p = args
    out = np.zeros((2, len(SCOPES), len(WINDOWS), len(FLOORS), 4))
    base = np.zeros((2, 4))
    rng = "short" if ":" not in sig else {v: k for k, v in ts.ranges.SUFFIX.items()}[sig.rsplit(":", 1)[1]]
    sets = [s for s in ts.exits_of(rng) if not ts.VARIANTS[s[2]][2]]
    rows = ts.positions(sig, tf, False, [s[0] for s in sets], p["cost"], p["sl_min"])
    if rows is None:
        return out, base
    ex, sym, dirs, tin, tout, net, mark = rows
    ex, sym = ex.astype(np.int64), sym.astype(np.int64)
    side = (dirs < 0).astype(np.int64)
    groups = ((ex * 1000 + sym) * 2 + side, ex * 2 + side, sym * 2 + side)
    half = np.where(tin < p["mid"], 0, 1)
    live = (tin >= p["start"]) & (tin < p["end"])

    def add(into: np.ndarray, keep: np.ndarray) -> None:
        for h in (0, 1):
            v = mark[keep & (half == h)]
            into[h] += (len(v), v[v > 0].sum(), -v[v < 0].sum(), (v > 0).sum())

    add(base, live)
    for s, g in enumerate(groups):
        gate = core.LastN(tin, tout, net, g)
        for w, win in enumerate(WINDOWS):
            pf = gate.pf(None, win)
            for f, floor in enumerate(FLOORS):
                add(out[:, s, w, f], live & (pf >= floor))
    return out, base


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--symbols", type=int, default=40)
    ap.add_argument("--days", type=float, default=10)
    ap.add_argument("--warmup-days", type=float, default=7)
    ap.add_argument("--end-offset-days", type=float, default=5)
    ap.add_argument("--signals", type=int, default=48)
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--out", default="lastn.json")
    a = ap.parse_args()
    syms = symbols_of(a.data, a.symbols)
    end = float(max(load(a.data, s)[-1, 0] for s in syms[:10])) // 3600 * 3600 - a.end_offset_days * 86400
    start = end - a.days * 86400
    p = {"start": start, "mid": (start + end) / 2, "end": end, "cost": 0.001, "sl_min": 0.005}
    pool_sigs = [n for n in core.SIGNALS if n.endswith(":s") or ":" not in n]
    sigs = pool_sigs[:: max(1, len(pool_sigs) // a.signals)][: a.signals]
    jobs = [(s, tf, p) for s in sigs for tf in (1, 5)]
    out = np.zeros((2, len(SCOPES), len(WINDOWS), len(FLOORS), 4))
    base = np.zeros((2, 4))
    t0 = time.time()
    core.kernel()
    with Pool(a.jobs, ts._init, (a.data, syms, start - a.warmup_days * 86400, end)) as pool:
        for i, (o, b) in enumerate(pool.imap_unordered(job, jobs)):
            out += o
            base += b
            if i % 16 == 0:
                print(f"{i}/{len(jobs)} {time.time() - t0:.0f}s", flush=True)
    pf = lambda x: round(float(core.pf_of(x[1], x[2])), 3)
    rows = []
    for s, scope in enumerate(SCOPES):
        for w, win in enumerate(WINDOWS):
            for f, floor in enumerate(FLOORS):
                c = out[:, s, w, f]
                rows.append({"scope": scope, "windows": win, "floor": floor, "trades": int(c[:, 0].sum()),
                             "share": round(float(c[:, 0].sum() / base[:, 0].sum()), 3), "pf": pf(c.sum(axis=0)),
                             "pfFirst": pf(c[0]), "pfSecond": pf(c[1]),
                             "win": round(float(c[:, 3].sum() / max(c[:, 0].sum(), 1)), 3)})
    base_row = {"trades": int(base[:, 0].sum()), "pf": pf(base.sum(axis=0)), "pfFirst": pf(base[0]), "pfSecond": pf(base[1])}
    with open(a.out, "w") as f:
        json.dump({"params": p, "symbols": len(syms), "signals": sigs, "base": base_row, "rows": rows}, f)
    print("base", base_row)
    good = [r for r in rows if r["share"] >= 0.02]
    for r in sorted(good, key=lambda r: -min(r["pfFirst"], r["pfSecond"]))[:15]:
        print(r)


if __name__ == "__main__":
    main()
