#!/usr/bin/env python3
"""Which indications perform at all? Every indication, all timeframes, with and without trend filter,
every config variant, over a span that lies BEFORE the days that are simulated afterwards.

An indication stays if, behind at least one last-N stage (read from closed results only), its profit
factor after cost is at least 1.0 in BOTH halves of the span with at least MIN_TRADES trades.
The rest goes to server/pulse/removed_indications.json and is no longer registered.

  PULSE_ALL_SIGNALS=1 python3 scripts/pretest.py DATA_DIR --symbols 30 --days 10 --end-offset-days 30 \
      --engine-events EVENTS_DIR --write
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from multiprocessing import Pool

import numpy as np

os.environ["PULSE_ALL_SIGNALS"] = "1"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tradesim as ts  # noqa: E402
from walkforward import load, symbols_of  # noqa: E402
core = ts.core

GATES = (("every signal", None, 0.0), ("last 10/50 PF>=1", (10, 50), 1.0), ("last 50/200 PF>=1", (50, 200), 1.0),
         ("last 100 PF>=5", (100,), 5.0), ("last 100 PF>=8", (100,), 8.0))
MIN_TRADES = 200
REMOVED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server", "pulse", "removed_indications.json")


def job(args: tuple) -> tuple:
    """(name, [gate, half, (n, gain, loss, wins)]) of one indication."""
    rng, sig, p = args
    out = np.zeros((len(GATES), 2, 4))
    sets = ts.exits_of(rng)
    for tf in ts.TFS[rng]:
        for trend in (False, True):
            rows = ts.positions(sig, tf, trend, [s[0] for s in sets], p["cost"], p["sl_min"],
                                [s[2] == ts.DCA_V for s in sets])
            if rows is None:
                continue
            ex, _sym, dirs, tin, tout, net, mark = rows
            ex = ex.astype(np.int64)
            gate = core.LastN(tin, tout, net, ex * 2 + (dirs < 0))
            half = np.where(tin < p["mid"], 0, 1)
            live = (tin >= p["start"]) & (tin < p["end"])
            seen: dict = {}
            for g, (_name, win, floor) in enumerate(GATES):
                if win is None:
                    keep = live
                else:
                    pf = seen.get(win)
                    if pf is None:
                        pf = seen[win] = gate.pf(None, win)
                    keep = live & (pf >= floor)
                for h in (0, 1):
                    v = mark[keep & (half == h)]
                    out[g, h] += (len(v), v[v > 0].sum(), -v[v < 0].sum(), (v > 0).sum())
    return sig, out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--symbols", type=int, default=30)
    ap.add_argument("--days", type=float, default=10)
    ap.add_argument("--warmup-days", type=float, default=10)
    ap.add_argument("--end-offset-days", type=float, default=30)
    ap.add_argument("--engine-events", default="")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--out", default="pretest.json")
    ap.add_argument("--write", action="store_true", help="write server/pulse/removed_indications.json")
    a = ap.parse_args()
    syms = symbols_of(a.data, a.symbols)
    end = float(max(load(a.data, s)[-1, 0] for s in syms[:10])) // 3600 * 3600 - a.end_offset_days * 86400
    start = end - a.days * 86400
    p = {"start": start, "mid": (start + end) / 2, "end": end, "cost": 0.001, "sl_min": 0.005}
    groups = [(r, s) for r in ts.STEPS for s in ts.ranges.signals_of(r)] + [("core", n) for n in core.SIGNALS if ":" not in n]
    if a.engine_events:
        for s_ in ts.LEGACY:
            core.SIGNALS[s_] = ("engine", None)
        groups += [("engine", s_) for s_ in ts.LEGACY]
    t0, got = time.time(), {}
    core.kernel()
    with Pool(a.jobs, ts._init, (a.data, syms, start - a.warmup_days * 86400, end, a.engine_events)) as pool:
        for sig, out in pool.imap_unordered(job, [(r, s, p) for r, s in groups]):
            got[sig] = out
            if len(got) % 50 == 0:
                print(f"{len(got)}/{len(groups)} {time.time() - t0:.0f}s", flush=True)
    pf = lambda x: float(core.pf_of(x[1], x[2]))
    rows = []
    for sig, out in got.items():
        passing = [(min(pf(out[g, 0]), pf(out[g, 1])), g) for g in range(len(GATES))
                   if out[g, :, 0].sum() >= MIN_TRADES and out[g, :, 0].min() > 0
                   and pf(out[g, 0]) >= 1.0 and pf(out[g, 1]) >= 1.0]
        best = max(passing) if passing else None
        rows.append({"indication": sig, "keep": bool(best), "gate": GATES[best[1]][0] if best else None,
                     "gates": [{"trades": int(out[g, :, 0].sum()), "pf": round(pf(out[g].sum(axis=0)), 3),
                                "pfFirst": round(pf(out[g, 0]), 3), "pfSecond": round(pf(out[g, 1]), 3)}
                               for g in range(len(GATES))]})
    removed = sorted(r["indication"] for r in rows if not r["keep"])
    info = {"start": start, "end": end, "symbols": len(syms), "gates": [g[0] for g in GATES],
            "tested": len(rows), "kept": len(rows) - len(removed)}
    with open(a.out, "w") as f:
        json.dump(dict(info, rows=rows), f)
    print(info)
    if a.write:
        day = lambda t: time.strftime("%Y-%m-%d", time.gmtime(t))
        with open(REMOVED, "w") as f:
            json.dump({"note": f"Removed by scripts/pretest.py: {a.days:g} days {day(start)}..{day(end)}, "
                               f"{len(syms)} symbols, no last-N stage reached PF 1.0 in both halves",
                       "removed": [s for s in removed if not s.startswith("legacy:")]}, f, indent=0)


if __name__ == "__main__":
    main()
