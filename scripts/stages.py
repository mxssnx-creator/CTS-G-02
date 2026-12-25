#!/usr/bin/env python3
"""Staged evaluation (Base -> Main -> Real) of every ranged signal set on recorded 1m bars.

A SET is (signal, timeframe, trend filter, exit): one TP step of one range. It holds its own
virtual position per symbol. Main and Real admit an entry only from results that had already
settled, so every stage PF is measured forward.

  python3 scripts/stages.py DATA_DIR --symbols 80 --out stages.json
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

MAIN_N = ((10,), (25,), (50,), (10, 50))
REAL_N = ((10,), (25,), (10, 25))
STAGES = ("base", "main", "real")
FLOORS = (1.0, 1.12, 1.25, 1.5, 2.0, 3.0)
MIN_SET_TRADES = 10                    # a set's own PF is reported from this many stage trades

_data: list = []


def _init(data_dir: str, syms: list) -> None:
    for sym in syms:
        _data.append(load(data_dir, sym))


def job(args: tuple) -> dict:
    rng, sig, tf, trend, cost, sl_min, t_from, t_mid = args
    cfg = ranges.RANGE_CFG[rng]
    exits = cfg.exits()
    items = [(i, bars, {}) for i, bars in enumerate(_data)]
    tb = core.progress_table(items, core.Signal(sig, tf, trend), exits, cost, sl_min)
    out: dict = {}
    if not len(tb["ex"]):
        return out
    keep = tb["pending"] == 0
    tin, tout, net, ex = (tb[k][keep] for k in ("tin", "tout", "net", "ex"))
    ex = ex.astype(np.int64)
    count = np.isfinite(net) & (tin >= t_from)        # scored rows: after the warmup, closed
    half = (tin >= t_mid).astype(np.int64)
    hour = ((np.where(np.isfinite(tout), tout, t_from) - t_from) // 3600).astype(np.int64)
    step = np.array([e.step for e in exits])
    everything = np.ones(len(tin), bool)
    gate = core.LastN(tin, tout, net, ex)
    for mi, mn in enumerate(MAIN_N):
        mpf = gate.pf(None, mn)
        for fi, floor in enumerate(FLOORS):
            main = mpf >= floor
            rpf = [gate.pf(main, rn) for rn in REAL_N]
            for ri in range(len(REAL_N)):
                for si, mask in enumerate((everything, main, main & (rpf[ri] >= floor))):
                    if (si == 0 and (mi or ri or fi)) or (si == 1 and ri):
                        continue
                    m = mask & count
                    if not m.any():
                        continue
                    key = (rng, STAGES[si], mi if si else 0, ri if si == 2 else 0, fi if si else 0)
                    e, v, h = ex[m], net[m], half[m]
                    gp, gl = np.maximum(v, 0), np.maximum(-v, 0)
                    size = len(exits)
                    cnt = np.stack([np.bincount(e[h == k], minlength=size) for k in (0, 1)], axis=1)
                    g2 = np.stack([np.bincount(e[h == k], weights=gp[h == k], minlength=size) for k in (0, 1)], axis=1)
                    l2 = np.stack([np.bincount(e[h == k], weights=gl[h == k], minlength=size) for k in (0, 1)], axis=1)
                    if si:                       # one bincount for every set x hour
                        width = int(hour.max()) + 1
                        table = np.bincount(e * width + hour[m], weights=v, minlength=size * width).reshape(size, width)
                    for x in np.flatnonzero(cnt.sum(axis=1)):
                        rec = out.setdefault((key, int(step[x])), {"half": np.zeros((2, 3)), "sets": [], "hours": {}})
                        rec["half"] += np.stack([cnt[x], g2[x], l2[x]], axis=1)
                        rec["sets"].append((f"{sig}@{tf}m{'+t' if trend else ''}|{exits[x].key}",
                                            *cnt[x].tolist(), *g2[x].tolist(), *l2[x].tolist()))
                        if si:
                            for i in np.flatnonzero(table[x]):
                                rec["hours"][int(i)] = rec["hours"].get(int(i), 0.0) + float(table[x, i])
    return out


def summary(rows: list) -> dict:
    """Merge per-step records: pooled PF, per-set average, halves, hours."""
    half = sum((r["half"] for r in rows), np.zeros((2, 3)))
    n, gp, gl = (float(half[:, k].sum()) for k in range(3))
    sets = [s for r in rows for s in r["sets"] if s[1] + s[2] >= MIN_SET_TRADES]
    pfs = np.array([core.pf_of(s[3] + s[4], s[5] + s[6]) for s in sets])
    hours: dict = {}
    for r in rows:
        for h, v in r["hours"].items():
            hours[h] = hours.get(h, 0.0) + v
    return {"trades": int(n), "pf": round(core.pf_of(gp, gl), 3), "net": round(gp - gl, 3),
            "pf_week12": round(core.pf_of(half[0][1], half[0][2]), 3),
            "pf_week34": round(core.pf_of(half[1][1], half[1][2]), 3),
            "sets": len(sets), "sets_pf_gt1": int((pfs > 1).sum()),
            "avg_set_pf": round(float(np.minimum(pfs, 10).mean()), 3) if len(pfs) else 0.0,
            "median_set_pf": round(float(np.median(pfs)), 3) if len(pfs) else 0.0,
            "green_hours": sum(v > 0 for v in hours.values()), "red_hours": sum(v < 0 for v in hours.values())}


def forward_picks(sets: list, min_n: int = 20) -> list:
    """"Keep only what performs": sets chosen on weeks 1-2 (PF >= bar), scored on weeks 3-4."""
    out = []
    for bar in (1.0, 1.12, 1.25, 1.5, 2.0):
        picked = [s for s in sets if s[1] >= min_n and core.pf_of(s[3], s[5]) >= bar]
        later = [s for s in picked if s[2] >= MIN_SET_TRADES]
        out.append({"picked_on_pf": bar, "sets": len(picked), "later_trades": int(sum(s[2] for s in later)),
                    "later_pf": round(core.pf_of(sum(s[4] for s in later), sum(s[6] for s in later)), 3),
                    "later_sets": len(later),
                    "later_sets_pf_gt1": sum(core.pf_of(s[4], s[6]) > 1 for s in later),
                    "names": [s[0] for s in sorted(picked, key=lambda s: -core.pf_of(s[3], s[5]))[:40]]})
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--symbols", type=int, default=80)
    ap.add_argument("--cost", type=float, default=0.1, help="round trip, percent")
    ap.add_argument("--sl-min", type=float, default=0.5, help="stop floor, percent")
    ap.add_argument("--warmup-days", type=float, default=4)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--ranges", default=",".join(ranges.RANGES))
    ap.add_argument("--out", default="stages.json")
    a = ap.parse_args()
    syms = symbols_of(a.data, a.symbols)
    ends = [load(a.data, s) for s in syms[:5]]
    t0, t1 = min(b[0, 0] for b in ends), max(b[-1, 0] for b in ends)
    t_from = t0 + a.warmup_days * 86400
    args = [(rng, sig, tf, tr, a.cost / 100, a.sl_min / 100, t_from, (t_from + t1) / 2)
            for rng in a.ranges.split(",") for sig in ranges.signals_of(rng)
            for tf in ranges.RANGE_CFG[rng].tfs for tr in (False, True)]
    total: dict = {}
    started = time.time()
    with Pool(a.jobs, _init, (a.data, syms)) as pool:
        for k, out in enumerate(pool.imap_unordered(job, args)):
            for key, v in out.items():
                s = total.get(key)
                if s is None:
                    total[key] = v
                    continue
                s["half"] += v["half"]
                s["sets"] += v["sets"]
                for h, x in v["hours"].items():
                    s["hours"][h] = s["hours"].get(h, 0.0) + x
            if k % 50 == 0:
                print(f"{k}/{len(args)} sets groups, {time.time() - started:.0f}s", flush=True)
    report = {"symbols": len(syms), "days": round((t1 - t_from) / 86400, 1), "cost_pct": a.cost, "variants": [],
              "picks": {}}
    keys = sorted({k for k, _step in total})
    for key in keys:
        rng, stage, mi, ri, fi = key
        steps = sorted(st for k, st in total if k == key)
        row = {"range": rng, "stage": stage, "floor": FLOORS[fi] if stage != "base" else None,
               "main_n": list(MAIN_N[mi]) if stage != "base" else None,
               "real_n": list(REAL_N[ri]) if stage == "real" else None,
               **summary([total[(key, st)] for st in steps]),
               "steps": {st: summary([total[(key, st)]]) for st in steps}}
        report["variants"].append(row)
        if stage == "base":
            report["picks"][rng] = forward_picks([s for st in steps for s in total[(key, st)]["sets"]])
    with open(a.out, "w") as f:
        json.dump(report, f, indent=1)
    print(f"done in {time.time() - started:.0f}s -> {a.out}")


if __name__ == "__main__":
    main()
