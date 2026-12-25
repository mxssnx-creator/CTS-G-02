#!/usr/bin/env python3
"""Which signal configurations perform, and at which stage floor.

A UNIT is (range, signal, timeframe, trend filter, TP step), pooled over its stop and trailing
variants and all symbols. Every unit is run through the stages (Base, Main, Real) at every window
and floor. The data is cut into three periods of equal length:

  P1  a unit must reach PF >= 1 here            (choose its stage rule)
  P2  and again here                             (confirm it)
  P3  never used for any choice                  (what the kept units really did)

  python3 scripts/select_signals.py DATA_DIR --symbols 80 --out select.json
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
from stages import FLOORS, MAIN_N, REAL_N, _data, _init  # noqa: E402
from walkforward import load, symbols_of  # noqa: E402

MIN_TRADES = (100, 100)                # stage trades a unit needs in P1 and in P2
RULES = [("base", 0, 0, 0)] + [("main", m, 0, f) for m in range(len(MAIN_N)) for f in range(len(FLOORS))] + [
    ("real", m, r, f) for m in range(len(MAIN_N)) for r in range(len(REAL_N)) for f in range(len(FLOORS))]


def job(args: tuple):
    """(unit names, array[unit, rule, period, (n, gain, loss)]) for one signal/timeframe/trend."""
    rng, sig, tf, trend, cost, sl_min, t_from, width = args
    exits = ranges.RANGE_CFG[rng].exits()
    steps = sorted({e.step for e in exits})
    names = [(rng, sig, tf, trend, s) for s in steps]
    out = np.zeros((len(steps), len(RULES), 3, 3))
    tb = core.progress_table([(i, b, {}) for i, b in enumerate(_data)], core.Signal(sig, tf, trend), exits,
                             cost, sl_min)
    if not len(tb["ex"]):
        return names, out
    keep = tb["pending"] == 0
    tin, tout, net, ex = (tb[k][keep] for k in ("tin", "tout", "net", "ex"))
    ex = ex.astype(np.int64)
    count = np.isfinite(net) & (tin >= t_from)
    unit = np.searchsorted(steps, np.array([e.step for e in exits]))[ex]
    period = np.clip(((tin - t_from) // width).astype(np.int64), 0, 2)
    key = unit * 3 + period
    gp, gl = np.maximum(np.nan_to_num(net), 0), np.maximum(-np.nan_to_num(net), 0)
    gate = core.LastN(tin, tout, net, ex)
    size = len(steps) * 3

    def add(rule: int, mask: np.ndarray) -> None:
        m = mask & count
        if m.any():
            for c, w in enumerate((None, gp[m], gl[m])):
                out[:, rule, :, c] = np.bincount(key[m], weights=w, minlength=size).reshape(len(steps), 3)

    add(0, np.ones(len(tin), bool))
    for mi, mn in enumerate(MAIN_N):
        mpf = gate.pf(None, mn)
        for fi, floor in enumerate(FLOORS):
            main = mpf >= floor
            add(RULES.index(("main", mi, 0, fi)), main)
            for ri, rn in enumerate(REAL_N):
                add(RULES.index(("real", mi, ri, fi)), main & (gate.pf(main, rn) >= floor))
    return names, out


def pf(a: np.ndarray) -> np.ndarray:
    """PF of [..., (n, gain, loss)]; 0 when there is nothing, 99 when there is no loss."""
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(a[..., 2] > 0, a[..., 1] / a[..., 2], np.where(a[..., 1] > 0, 99.0, 0.0))


def rule_of(i: int) -> dict:
    stage, m, r, f = RULES[i]
    return {"stage": stage, "mainN": list(MAIN_N[m]) if stage != "base" else None,
            "realN": list(REAL_N[r]) if stage == "real" else None, "floor": FLOORS[f] if stage != "base" else None}


def choose(units: list, table: np.ndarray) -> tuple:
    """Keep a unit's best rule by P1+P2 among those that clear PF 1 in both; report it on P3."""
    p1, p2 = table[:, :, 0], table[:, :, 1]
    ok = (p1[..., 0] >= MIN_TRADES[0]) & (p2[..., 0] >= MIN_TRADES[1]) & (pf(p1) >= 1.0) & (pf(p2) >= 1.0)
    score = np.where(ok, np.minimum(pf(p1), pf(p2)), -1.0)
    best = score.argmax(axis=1)
    kept = [i for i in range(len(units)) if score[i, best[i]] >= 0]
    rows = []
    for i in kept:
        t = table[i, best[i]]
        rng, sig, tf, trend, step = units[i]
        rows.append({"range": rng, "signal": sig, "tf": tf, "trend": trend, "step": step, **rule_of(int(best[i])),
                     "trades": [int(t[k, 0]) for k in range(3)], "pf": [round(float(pf(t[k])), 3) for k in range(3)]})
    total = table[kept, best[kept]].sum(axis=0) if kept else np.zeros((3, 3))
    return rows, total


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--symbols", type=int, default=80)
    ap.add_argument("--cost", type=float, default=0.1, help="round trip, percent")
    ap.add_argument("--sl-min", type=float, default=0.5, help="stop floor, percent")
    ap.add_argument("--warmup-days", type=float, default=4)
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--out", default="select.json")
    a = ap.parse_args()
    syms = symbols_of(a.data, a.symbols)
    ends = [load(a.data, s) for s in syms[:10]]
    t0, t1 = min(b[0, 0] for b in ends), max(b[-1, 0] for b in ends)
    t_from = t0 + a.warmup_days * 86400
    width = (t1 - t_from) / 3
    args = [(rng, sig, tf, tr, a.cost / 100, a.sl_min / 100, t_from, width)
            for rng in ranges.RANGES for sig in ranges.signals_of(rng)
            for tf in ranges.RANGE_CFG[rng].tfs for tr in (False, True)]
    units: list = []
    parts: list = []
    started = time.time()
    with Pool(a.jobs, _init, (a.data, syms)) as pool:
        for k, (names, out) in enumerate(pool.imap(job, args)):
            units += names
            parts.append(out)
            if k % 100 == 0:
                print(f"{k}/{len(args)} {time.time() - started:.0f}s", flush=True)
    table = np.concatenate(parts)
    np.savez_compressed(os.path.splitext(a.out)[0] + ".npz", table=table, units=json.dumps(units))
    report = {"symbols": len(syms), "daysPerPeriod": round(width / 86400, 1), "costPct": a.cost, "ranges": {}}
    for rng in ranges.RANGES:
        idx = [i for i, u in enumerate(units) if u[0] == rng]
        rows, total = choose([units[i] for i in idx], table[idx])
        report["ranges"][rng] = {"units": len(idx), "kept": len(rows), "keptPf": [round(float(x), 3) for x in pf(total)],
                                 "keptP3Above1": sum(r["pf"][2] > 1 for r in rows), "rows": rows}
    with open(a.out, "w") as f:
        json.dump(report, f, indent=1)
    for rng, v in report["ranges"].items():
        print(rng, "units", v["units"], "kept", v["kept"], "PF P1/P2/P3", v["keptPf"], "kept units above 1 in P3:",
              v["keptP3Above1"])
    print(f"done in {time.time() - started:.0f}s")


if __name__ == "__main__":
    main()
