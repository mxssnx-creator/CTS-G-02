#!/usr/bin/env python3
"""Which indication configurations work with TP steps 1-6, checked on a later period they were not chosen on.

A CONFIG is (indication, timeframe, trend filter, TP step, stop ratio, hold, side, set filter). Every one
is counted in three periods before the last HOLDOUT days of the data:
  A, B   it must reach PF >= MIN_PF with MIN_N trades in both
  V      the check: what the configs chosen on A and B did afterwards
The last HOLDOUT days are left untouched for scripts/tradesim.py.

  python3 scripts/research_short.py DATA_DIR --symbols 80 --out research.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from multiprocessing import Pool

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server", "pulse"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import signal_ranges as ranges  # noqa: E402
import strategy_core as core  # noqa: E402
import tradesim as ts  # noqa: E402
from walkforward import load, symbols_of  # noqa: E402

STEPS = (1, 2, 3, 4, 5, 6)
RATIOS = (1.5, 3.0, 5.0)
HOLDS = (0.25, 1.0)
SIDES = ("long", "short")
MIN_PF, MIN_N, MIN_V = 1.05, 150, 50


def exits() -> list:
    out = []
    for s in STEPS:
        full = core.Exit(s, 1.0, 0.0).fracs(0.001, 0.005)[4]
        out += [(s, r, h, core.Exit(s, r, 0.0, hold=max(5, int(full * h)))) for r in RATIOS for h in HOLDS]
    return out


def job(args: tuple):
    """stats[exit, side, period, filter, (n, gain, loss, wins)] of one indication/timeframe/trend."""
    sig, tf, trend, p = args
    ex_list = exits()
    shape = (len(ex_list), len(SIDES), 3, len(ts.FILTERS))
    out = np.zeros((int(np.prod(shape[:3])), 1, len(ts.FILTERS), 6), np.float32)
    everything = ts._data[:]
    for at in range(0, len(everything), 10):                     # ten symbols at a time keeps memory small
        ts._data[:] = everything[at:at + 10]
        rows = ts.positions(sig, tf, trend, [e[3] for e in ex_list], p["cost"], p["sl_min"])
        if rows is None:
            continue
        ex, sym, dirs, tin, tout, net, _mark = rows
        ex = ex.astype(np.int64)
        side = (dirs < 0).astype(np.int64)
        fbits, _mult = ts.history((ex * 1000 + sym.astype(np.int64)) * 2 + side, tin, tout, net)
        period = np.searchsorted(p["edges"], tin, "right") - 1
        ok = np.isfinite(tout) & (period >= 0) & (period < 3) & (tout < p["edges"][-1])
        cell = np.where(ok, (ex * 2 + side) * 3 + period, -1)
        v = np.nan_to_num(net)
        core.kernel().ck_agg(len(cell), np.ascontiguousarray(cell, np.int32), np.ones(len(cell), np.uint64),
                             np.ascontiguousarray(fbits, np.uint16), np.ascontiguousarray(v, np.float64),
                             np.ones(len(cell)), 1, len(ts.FILTERS), out)
    ts._data[:] = everything
    return sig, tf, trend, out[:, 0, :, :4].reshape(shape + (4,)).astype(np.float32)


def pf(a: np.ndarray) -> np.ndarray:
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(a[..., 2] > 0, a[..., 1] / a[..., 2], np.where(a[..., 1] > 0, 99.0, 0.0))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--symbols", type=int, default=80)
    ap.add_argument("--holdout-days", type=float, default=10)
    ap.add_argument("--period-days", type=float, default=14)
    ap.add_argument("--cost", type=float, default=0.1)
    ap.add_argument("--sl-min", type=float, default=0.5)
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--out", default="research.json")
    a = ap.parse_args()
    syms = symbols_of(a.data, a.symbols)
    end = max(load(a.data, s)[-1, 0] for s in syms[:10]) // 3600 * 3600 - a.holdout_days * 86400
    edges = [end - (3 - k) * a.period_days * 86400 for k in range(4)]
    p = {"edges": edges, "cost": a.cost / 100, "sl_min": a.sl_min / 100}
    base = [n for n in core.SIGNALS if ":" not in n]
    sigs = ranges.signals_of("short") + base
    jobs = [(s, tf, tr, p) for s in sigs for tf in (1, 5, 15) for tr in (False, True)]
    ex_list = exits()
    total = np.zeros((len(STEPS), 3, 4))                          # per step: chosen configs, per period
    found: list = []
    tried = 0
    started = time.time()
    with Pool(a.jobs, _init_span, (a.data, syms, edges[0] - 6 * 86400, end)) as pool:
        for k, (sig, tf, trend, t) in enumerate(pool.imap_unordered(job, jobs)):
            tried += int((t[..., 0, :, 0] >= MIN_N).sum())
            good = ((t[:, :, 0, :, 0] >= MIN_N) & (t[:, :, 1, :, 0] >= MIN_N)
                    & (pf(t[:, :, 0]) >= MIN_PF) & (pf(t[:, :, 1]) >= MIN_PF))
            for e, side, f in zip(*np.nonzero(good)):
                step, ratio, hold, _ex = ex_list[e]
                stats = t[e, side, :, f]
                total[STEPS.index(step)] += stats
                found.append({"indication": sig, "tf": tf, "trend": bool(trend), "step": step, "slRatio": ratio,
                              "hold": hold, "side": SIDES[side], "filter": int(f),
                              "trades": [int(x) for x in stats[:, 0]], "pf": [round(float(pf(x)), 3) for x in stats]})
            if k % 100 == 0:
                print(f"{k}/{len(jobs)} {time.time() - started:.0f}s chosen so far {len(found)}", flush=True)
    steps = {str(s): {"configs": sum(c["step"] == s for c in found),
                      "stillAbove1": sum(c["step"] == s and c["trades"][2] >= MIN_V and c["pf"][2] >= 1 for c in found),
                      "pf": [round(float(pf(total[i, q])), 3) for q in range(3)],
                      "trades": [int(total[i, q, 0]) for q in range(3)]} for i, s in enumerate(STEPS)}
    with open(a.out, "w") as f:
        json.dump({"symbols": len(syms), "edges": edges, "periodDays": a.period_days, "costPct": a.cost,
                   "tried": tried, "filters": ts.FILTERS, "steps": steps, "configs": found}, f)
    print(f"tried {tried}, chosen on A and B: {len(found)}")
    for s, v in steps.items():
        print(f"TP step {s}: chosen {v['configs']}, of those above 1 afterwards {v['stillAbove1']}, pooled PF A/B/V {v['pf']}")
    print(f"done in {time.time() - started:.0f}s")


def _init_span(data_dir: str, syms: list, first: float, last: float) -> None:
    for sym in syms:
        b = load(data_dir, sym)
        ts._data.append(b[(b[:, 0] >= first) & (b[:, 0] < last)])


if __name__ == "__main__":
    main()
