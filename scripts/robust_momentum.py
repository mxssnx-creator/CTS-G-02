#!/usr/bin/env python3
"""Stress tests for the cross-sectional momentum found by scripts/research_sources.py.

  python3 scripts/robust_momentum.py DATA_DIR --out robust.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import warnings

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import research_sources as rs  # noqa: E402

BASE = {"lookback": 336, "every": 24, "frac": 0.2}


def weights(mom: np.ndarray, pool: np.ndarray, every: int, frac: float, phase: int = 0) -> np.ndarray:
    w = np.zeros_like(mom)
    cur = np.zeros(mom.shape[1])
    for i in range(len(mom)):
        if i % every == phase:
            ok = np.flatnonzero(pool[i] & np.isfinite(mom[i]))
            cur = np.zeros(mom.shape[1])
            k = int(len(ok) * frac)
            if k >= 3:
                order = ok[np.argsort(mom[i, ok], kind="stable")]
                cur[order[-k:]] = 0.5 / k
                cur[order[:k]] = -0.5 / k
        w[i] = cur
    return w


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--out", default="robust.json")
    a = ap.parse_args()
    t, names, o, h, l, c, v, fund = rs.load(a.data, 24 * 90)
    ts = lambda s: time.mktime(time.strptime(s + " UTC", "%Y-%m-%d %Z")) - time.timezone
    cut = [np.searchsorted(t, ts("2026-03-01")), np.searchsorted(t, ts("2026-09-01"))]
    spans = {"train": slice(744, cut[0]), "valid": slice(cut[0], cut[1]), "test": slice(cut[1], len(t) - 1)}
    hold = np.zeros_like(o)
    with np.errstate(invalid="ignore"):
        hold[:-1] = o[1:] / o[:-1] - 1.0
    hold = np.clip(np.nan_to_num(hold), -0.9, 3.0)
    live = np.isfinite(c) & (np.nan_to_num(rs.rolling(np.nan_to_num(c), 720, "min")) > 0)
    week = np.where(live, rs.rolling(np.nan_to_num(c * v), 168, "mean"), np.nan)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        liquid = live & (week >= np.nanpercentile(week, 20, axis=1)[:, None])
    order = np.argsort(np.argsort(-np.nan_to_num(week), axis=1), axis=1)     # 0 = most traded that hour
    early = np.isfinite(c[: 24 * 30]).all(axis=0)                           # listed for the whole sample
    rows = []

    def run(label: str, pool: np.ndarray = liquid, lookback: int = BASE["lookback"], every: int = BASE["every"],
            frac: float = BASE["frac"], cost: float = 0.001, delay: int = 0, phase: int = 0, leg: str = "both") -> None:
        w = weights(rs.past_return(c, lookback), pool, every, frac, phase)
        if delay:
            w = np.vstack([np.zeros((delay, w.shape[1])), w[:-delay]])
        if leg != "both":
            w = np.where(w > 0, w, 0) if leg == "long" else np.where(w < 0, w, 0)
        r, turn = rs.backtest(w, hold, fund, cost)
        rows.append({"name": label, **{k: rs.stats(r[s], turn[s]) for k, s in spans.items()}})

    run("base: 14 days, daily, top/bottom 20%")
    run("long leg only", leg="long")
    run("short leg only", leg="short")
    mkt = np.where(liquid, hold, np.nan)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        m = np.nan_to_num(np.nanmean(mkt, axis=1))
    m = np.concatenate([m[1:], [0.0]])
    rows.append({"name": "reference: market (equal weight long)", **{k: rs.stats(m[s], m[s] * 0) for k, s in spans.items()}})
    run("only symbols listed for all 2 years", liquid & early[None, :])
    for n in (20, 40, 80):
        run(f"only the {n} most traded at that hour", liquid & (order < n))
    for cost in (0.002, 0.004):
        run(f"round-trip cost {cost * 100:g}%", cost=cost)
    for delay in (1, 4, 24):
        run(f"entries {delay} h late", delay=delay)
    for phase in (6, 12, 18):
        run(f"rebalanced at hour {phase}", phase=phase)
    for lb in (168, 240, 504, 720):
        run(f"lookback {lb // 24} days", lookback=lb)
    for every in (48, 72, 168):
        run(f"rebalanced every {every // 24} days", every=every)
    for frac in (0.05, 0.1, 0.3):
        run(f"top/bottom {frac:.0%}", frac=frac)
    # without the coins that earned the most
    w = weights(rs.past_return(c, BASE["lookback"]), liquid, BASE["every"], BASE["frac"])
    contrib = (np.vstack([np.zeros((1, w.shape[1])), w[:-1]]) * hold).sum(axis=0)
    for n in (5, 10):
        keep = np.ones(len(names), bool)
        keep[np.argsort(-contrib)[:n]] = False
        run(f"without the {n} best-earning coins (hindsight removal)", liquid & keep[None, :])
    # by month
    r, _ = rs.backtest(w, hold, fund, 0.001)
    month = {}
    for i in range(744, len(t) - 1):
        key = time.strftime("%Y-%m", time.gmtime(t[i]))
        month[key] = month.get(key, 0.0) + float(r[i])
    with open(a.out, "w") as f:
        json.dump({"rows": rows, "monthsPct": {k: round(x * 100, 2) for k, x in month.items()},
                   "symbols": len(names), "earlySymbols": int(early.sum())}, f)
    print(f"{'test':52} {'train':>14} {'valid':>14} {'test':>14}   (net % / sharpe)")
    for x in rows:
        print(f"{x["name"]:52} " + " ".join(f"{x[k]['netPct']:>7}/{x[k]['sharpe']:>5}" for k in spans))
    print(month and {k: round(x * 100, 1) for k, x in month.items()})


if __name__ == "__main__":
    main()
