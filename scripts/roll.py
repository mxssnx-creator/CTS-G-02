#!/usr/bin/env python3
"""Rolling "keep only what performs" test over ranged signal sets.

Each day, the sets whose results SETTLED in the previous W days clear a PF bar are kept, and only
the trades they OPEN that day are scored. Nothing is scored on the days it was chosen on.

  python3 scripts/roll.py DATA_DIR --symbols 80 --ranges medium,long --out roll.json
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
from walkforward import load, symbols_of  # noqa: E402

WINDOWS = (7, 14, 21)                 # days of settled results the choice reads
BARS = (1.0, 1.12, 1.25, 1.5)         # PF a set needs over that window
MIN_N = (20, 60)                      # settled results it needs in that window

_data: list = []


def _init(data_dir: str, syms: list) -> None:
    for sym in syms:
        _data.append(load(data_dir, sym))


def job(args: tuple):
    """Daily (count, gain, loss) per set of one signal: by settle day (choosing) and entry day (scoring)."""
    rng, sig, tf, trend, cost, sl_min, t0, days = args
    exits = ranges.RANGE_CFG[rng].exits()
    tb = core.progress_table([(i, b, {}) for i, b in enumerate(_data)], core.Signal(sig, tf, trend), exits,
                             cost, sl_min)
    size = len(exits) * days
    out = np.zeros((2, len(exits), days, 3), np.float32)
    if len(tb["ex"]):
        done = np.isfinite(tb["tout"]) & np.isfinite(tb["net"])
        ex, net = tb["ex"][done].astype(np.int64), tb["net"][done]
        for k, stamp in enumerate((tb["tout"][done], tb["tin"][done])):
            day = ((stamp - t0) // 86400).astype(np.int64)
            ok = (day >= 0) & (day < days)
            key = ex[ok] * days + day[ok]
            for c, w in enumerate((None, np.maximum(net[ok], 0), np.maximum(-net[ok], 0))):
                out[k, :, :, c] = np.bincount(key, weights=w, minlength=size).reshape(len(exits), days)
    names = [f"{sig}@{tf}m{'+t' if trend else ''}|{e.key}" for e in exits]
    return rng, names, out


def roll(by_settle: np.ndarray, by_entry: np.ndarray, window: int, bar: float, min_n: int, start: int) -> dict:
    days = by_settle.shape[1]
    daily, kept = [], []
    for d in range(start, days):
        past = by_settle[:, d - window:d].sum(axis=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            pf = np.where(past[:, 2] > 0, past[:, 1] / past[:, 2], np.where(past[:, 1] > 0, 99.0, 0.0))
        pick = (past[:, 0] >= min_n) & (pf >= bar)
        daily.append(by_entry[pick, d].sum(axis=0))
        kept.append(int(pick.sum()))
    tot = np.array(daily).reshape(-1, 3)
    n, gp, gl = (float(x) for x in tot.sum(axis=0))
    half = len(tot) // 2
    part = lambda a: round(core.pf_of(float(a[:, 1].sum()), float(a[:, 2].sum())), 3)
    return {"window_d": window, "bar": bar, "min_n": min_n, "trades": int(n), "pf": round(core.pf_of(gp, gl), 3),
            "pf_first": part(tot[:half]), "pf_second": part(tot[half:]),
            "days_green": int((tot[:, 1] > tot[:, 2]).sum()), "days_red": int((tot[:, 1] < tot[:, 2]).sum()),
            "avg_sets": round(float(np.mean(kept)), 1) if kept else 0}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--symbols", type=int, default=80)
    ap.add_argument("--cost", type=float, default=0.1)
    ap.add_argument("--sl-min", type=float, default=0.5)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--ranges", default="medium,long")
    ap.add_argument("--out", default="roll.json")
    a = ap.parse_args()
    syms = symbols_of(a.data, a.symbols)
    ends = [load(a.data, s) for s in syms[:10]]
    t1 = max(b[-1, 0] for b in ends)
    t0 = min(b[0, 0] for b in ends)
    days = int((t1 - t0) // 86400) + 1
    args = [(rng, sig, tf, tr, a.cost / 100, a.sl_min / 100, t0, days)
            for rng in a.ranges.split(",") for sig in ranges.signals_of(rng)
            for tf in ranges.RANGE_CFG[rng].tfs for tr in (False, True)]
    names: dict = {}
    parts: dict = {}
    started = time.time()
    with Pool(a.jobs, _init, (a.data, syms)) as pool:
        for rng, nm, out in pool.imap(job, args):
            names.setdefault(rng, []).extend(nm)
            parts.setdefault(rng, []).append(out)
    windows = [w for w in WINDOWS if w <= days - 8] or [max(3, days // 2)]
    start = max(windows) + 1          # every variant is scored on the same days
    report = {"symbols": len(syms), "days_total": days, "days_scored": days - start, "cost_pct": a.cost, "ranges": {}}
    for rng, chunks in parts.items():
        all_ = np.concatenate(chunks, axis=1)
        rows = [roll(all_[0], all_[1], w, bar, mn, start) for w in windows for bar in BARS for mn in MIN_N]
        every = all_[1][:, start:days].sum(axis=(0, 1))
        report["ranges"][rng] = {"sets": all_.shape[1],
                                 "all_sets_pf": round(core.pf_of(float(every[1]), float(every[2])), 3),
                                 "variants": rows}
    np.savez_compressed(os.path.splitext(a.out)[0] + ".npz", **{r: np.concatenate(c, axis=1) for r, c in parts.items()},
                        **{r + "_names": np.array(n) for r, n in names.items()})
    with open(a.out, "w") as f:
        json.dump(report, f, indent=1)
    print(f"done in {time.time() - started:.0f}s: {report['symbols']} symbols, {report['days_scored']} scored days")
    for rng, v in report["ranges"].items():
        print(rng, "sets", v["sets"], "all-sets PF", v["all_sets_pf"])
        for r in sorted(v["variants"], key=lambda r: -r["pf"])[:8]:
            print("  ", r)


if __name__ == "__main__":
    main()
