#!/usr/bin/env python3
"""New strategy sources on long hourly history (scripts/history_long.py), with a fixed three-way split.

  train  : every variant is scored here, the best per source are picked here
  valid  : a pick must also be positive here
  test   : the survivors are looked at once

Portfolio backtest: weights decided on a closed hour are held from the next hour's open. Every change of
weight pays half the round-trip cost per unit traded; funding is paid or received where it is known.

  python3 scripts/research_sources.py DATA_DIR --out sources.json
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import time
import warnings

import numpy as np

H_YEAR = 24 * 365


def load(data: str, min_bars: int):
    names, series = [], []
    for fn in sorted(glob.glob(os.path.join(data, "*-USDT.npy"))):
        a = np.load(fn)
        if len(a) >= min_bars:
            names.append(os.path.basename(fn)[:-4])
            series.append(a)
    t = np.unique(np.concatenate([a[:, 0] for a in series]))
    n, m = len(t), len(names)
    o, h, l, c, v = (np.full((n, m), np.nan) for _ in range(5))
    fund = np.zeros((n, m))
    for j, (name, a) in enumerate(zip(names, series)):
        i = np.searchsorted(t, a[:, 0])
        o[i, j], h[i, j], l[i, j], c[i, j], v[i, j] = a[:, 1], a[:, 2], a[:, 3], a[:, 4], a[:, 5]
        fn = os.path.join(data, name + ".funding.npy")
        if os.path.exists(fn):
            f = np.load(fn)
            k = np.searchsorted(t, f[:, 0])
            ok = k < n
            np.add.at(fund[:, j], k[ok], f[ok, 1])
    return t, names, o, h, l, c, v, fund


def rolling(x: np.ndarray, w: int, how: str) -> np.ndarray:
    out = np.full_like(x, np.nan)
    view = np.lib.stride_tricks.sliding_window_view(x, w, axis=0)
    for s in range(0, len(view), 2000):                           # in blocks: keeps memory small
        part = view[s:s + 2000]
        out[w - 1 + s:w - 1 + s + len(part)] = getattr(np, how)(part, axis=-1)
    return out


def past_return(c: np.ndarray, n: int, skip: int = 0) -> np.ndarray:
    out = np.full_like(c, np.nan)
    out[n + skip:] = c[n:len(c) - skip] / c[:len(c) - n - skip] - 1.0
    return out


def ranks_ls(score: np.ndarray, live: np.ndarray, frac: float, every: int) -> np.ndarray:
    """Long the top `frac`, short the bottom `frac` by score, each side half of the capital; rebalanced
    every `every` hours."""
    w = np.zeros_like(score)
    cur = np.zeros(score.shape[1])
    for i in range(len(score)):
        if i % every == 0:
            ok = np.flatnonzero(live[i] & np.isfinite(score[i]))
            cur = np.zeros(score.shape[1])
            k = int(len(ok) * frac)
            if k >= 3:
                order = ok[np.argsort(score[i, ok], kind="stable")]
                cur[order[-k:]] = 0.5 / k
                cur[order[:k]] = -0.5 / k
        w[i] = cur
    return w


def directional(sig: np.ndarray, live: np.ndarray, every: int) -> np.ndarray:
    """Equal weight per symbol in the direction of the signal, rebalanced every `every` hours."""
    w = np.where(live & np.isfinite(sig), np.nan_to_num(sig), 0.0) / np.maximum(live.sum(axis=1), 1)[:, None]
    at = (np.arange(len(sig)) // every) * every
    return w[at]


def channel(c: np.ndarray, h: np.ndarray, l: np.ndarray, n: int, live: np.ndarray) -> np.ndarray:
    """Breakout: long after a close above the prior n-hour high, out below the prior n/2 low; short mirrored."""
    hi, lo = rolling(h, n, "max"), rolling(l, n, "min")
    hx, lx = rolling(h, max(2, n // 2), "max"), rolling(l, max(2, n // 2), "min")
    pos = np.zeros(c.shape[1])
    out = np.zeros_like(c)
    for i in range(1, len(c)):
        pos = np.where((pos > 0) & (c[i] < lx[i - 1]), 0, pos)
        pos = np.where((pos < 0) & (c[i] > hx[i - 1]), 0, pos)
        pos = np.where(c[i] > hi[i - 1], 1, pos)
        pos = np.where(c[i] < lo[i - 1], -1, pos)
        out[i] = pos
    return out / np.maximum(live.sum(axis=1), 1)[:, None]


def variants(t, names, o, h, l, c, v, fund):
    """(source, parameters, weights) one at a time."""
    live = np.isfinite(c) & (np.nan_to_num(rolling(np.nan_to_num(c), 720, "min")) > 0)     # 30 days listed
    dollar = np.nan_to_num(c * v)
    week = np.where(live, rolling(dollar, 168, "mean"), np.nan)
    with np.errstate(invalid="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        liquid = live & (week >= np.nanpercentile(week, 20, axis=1)[:, None])     # that hour's own cross-section
    r1 = past_return(c, 1)
    vol = rolling(np.nan_to_num(r1), 168, "std")
    for L in (24, 72, 168, 336, 720):
        mom = past_return(c, L)
        for every in (24, 72, 168):
            yield "time-series momentum", {"lookback": L, "rebalance": every}, directional(np.sign(mom), liquid, every)
            for frac in (0.1, 0.2):
                yield "cross-section momentum", {"lookback": L, "rebalance": every, "frac": frac}, ranks_ls(
                    mom, liquid, frac, every)
                yield "risk-adjusted momentum", {"lookback": L, "rebalance": every, "frac": frac}, ranks_ls(
                    mom / (vol * np.sqrt(L)), liquid, frac, every)
    for L in (1, 4, 12, 24):
        rev = -past_return(c, L)
        for every in (1, 4, 12, 24):
            yield "cross-section reversal", {"lookback": L, "rebalance": every, "frac": 0.1}, ranks_ls(rev, liquid, 0.1, every)
    for n in (48, 120, 240, 480):
        yield "channel breakout", {"hours": n}, channel(c, h, l, n, liquid)
    f8 = rolling(fund, 72, "sum")
    for every in (8, 24, 72, 168):
        for frac in (0.1, 0.2):
            yield "funding carry", {"rebalance": every, "frac": frac}, ranks_ls(-f8, liquid & (f8 != 0), frac, every)
    for L in (168, 720):
        for every in (24, 168):
            yield "low volatility", {"lookback": L, "rebalance": every, "frac": 0.2}, ranks_ls(
                -rolling(np.nan_to_num(r1), L, "std"), liquid, 0.2, every)
    for every in (4, 24, 72):
        surge = rolling(dollar, 24, "mean") / np.maximum(rolling(dollar, 336, "mean"), 1e-12)
        yield "volume surge momentum", {"rebalance": every, "frac": 0.1}, ranks_ls(
            past_return(c, 24) * np.clip(surge - 1.0, 0, None), liquid, 0.1, every)
    btc = names.index("BTC-USDT")
    for L in (1, 4, 24, 168):
        lead = np.repeat(np.sign(past_return(c, L))[:, [btc]], c.shape[1], axis=1)
        for every in (1, 4, 24):
            yield "bitcoin leads", {"lookback": L, "rebalance": every}, directional(lead, liquid, every)


def backtest(w: np.ndarray, hold: np.ndarray, fund: np.ndarray, cost: float) -> tuple:
    """Hourly net return of weights decided at close i, held over hour i+1 (open to next open)."""
    pos = np.zeros_like(w)
    pos[1:] = w[:-1]
    gross = (pos * hold).sum(axis=1) - (pos * fund).sum(axis=1)
    turn = np.abs(np.diff(pos, axis=0, prepend=np.zeros((1, w.shape[1])))).sum(axis=1)
    return gross - turn * cost / 2.0, turn


def stats(r: np.ndarray, turn: np.ndarray) -> dict:
    day = r[: len(r) // 24 * 24].reshape(-1, 24).sum(axis=1)
    gp, gl = float(day[day > 0].sum()), float(-day[day < 0].sum())
    eq = np.cumsum(r)
    return {"netPct": round(float(r.sum()) * 100, 2), "sharpe": round(float(day.mean() / day.std() * np.sqrt(365)), 2)
            if day.std() > 0 else 0.0, "dayPF": round(gp / gl, 3) if gl > 0 else 0.0,
            "maxDDPct": round(float((np.maximum.accumulate(eq) - eq).max()) * 100, 2),
            "turnPerDay": round(float(turn.mean()) * 24, 3), "daysUp": int((day > 0).sum()), "days": len(day)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--cost", type=float, default=0.1, help="round trip, percent")
    ap.add_argument("--valid-from", default="2026-03-01")
    ap.add_argument("--test-from", default="2026-09-01")
    ap.add_argument("--out", default="sources.json")
    a = ap.parse_args()
    t, names, o, h, l, c, v, fund = load(a.data, 24 * 90)
    ts = lambda s: time.mktime(time.strptime(s + " UTC", "%Y-%m-%d %Z")) - time.timezone
    cut = [np.searchsorted(t, ts(a.valid_from)), np.searchsorted(t, ts(a.test_from))]
    spans = {"train": slice(744, cut[0]), "valid": slice(cut[0], cut[1]), "test": slice(cut[1], len(t) - 1)}
    hold = np.zeros_like(o)
    with np.errstate(invalid="ignore"):
        hold[:-1] = o[1:] / o[:-1] - 1.0                           # open i to open i+1
    hold = np.clip(np.nan_to_num(hold), -0.9, 3.0)
    print(f"{len(names)} symbols, {len(t)} hours", flush=True)
    rows, series, t0 = [], [], time.time()
    for source, par, w in variants(t, names, o, h, l, c, v, fund):
        r, turn = backtest(w, hold, fund, a.cost / 100)
        rows.append({"source": source, "params": par, **{k: stats(r[s], turn[s]) for k, s in spans.items()}})
        series.append(r.astype(np.float32))
        if len(rows) % 25 == 0:
            print(f"{len(rows)} variants {time.time() - t0:.0f}s", flush=True)
    picks = []
    for source in dict.fromkeys(x["source"] for x in rows):
        best = max((i for i, x in enumerate(rows) if x["source"] == source), key=lambda i: rows[i]["train"]["sharpe"])
        tr, va = rows[best]["train"], rows[best]["valid"]
        picks.append({"index": best, "passes": bool(tr["sharpe"] >= 0.5 and va["sharpe"] >= 0.5), **rows[best]})
    kept = [p for p in picks if p["passes"]]
    combo = None
    if kept:
        mix = np.mean([series[p["index"]] for p in kept], axis=0).astype(float)
        combo = {k: stats(mix[s], np.zeros(len(mix[s]))) for k, s in spans.items()}
        daily = {k: mix[s][: len(mix[s]) // 24 * 24].reshape(-1, 24).sum(axis=1).round(6).tolist() for k, s in spans.items()}
        combo["daily"] = daily
    with open(a.out, "w") as f:
        json.dump({"symbols": names, "costPct": a.cost, "from": float(t[744]), "validFrom": float(t[cut[0]]),
                   "testFrom": float(t[cut[1]]), "to": float(t[-1]), "tried": len(rows), "picks": picks,
                   "combo": combo, "rows": rows}, f)
    print(f"tried {len(rows)}")
    for p in picks:
        print(f"{p['source']:24} {p['params']} train {p['train']['sharpe']:>5} valid {p['valid']['sharpe']:>5} "
              f"test {p['test']['sharpe']:>5} net test {p['test']['netPct']:>7} {'KEPT' if p['passes'] else ''}")
    if combo:
        print("equal-weight mix of kept:", {k: combo[k] for k in ("train", "valid", "test")})


if __name__ == "__main__":
    main()
