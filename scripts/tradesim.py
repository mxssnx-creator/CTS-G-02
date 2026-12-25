#!/usr/bin/env python3
"""Trade simulation of every indication with staged evaluation and an automatic minimum PF.

Warm-up bars, then PRE days of prehistory, then SIM days of trading on 1m bars. Every 4 hours each
TP step (and each trailing step pair) chooses its own stage rule - Base/Main/Real, last-N windows
and PF floor - from the trades that SETTLED in the previous PRE days only.

  python3 scripts/tradesim.py DATA_DIR --symbols 80 --out sim.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import replace
from multiprocessing import Pool

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server", "pulse"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import signal_ranges as ranges  # noqa: E402
import strategy_core as core  # noqa: E402
from walkforward import load, symbols_of  # noqa: E402

STEPS = {"short": (1, 2, 3, 4, 6, 8), "medium": (9, 12, 16, 22), "long": (23, 28, 32)}
TRAILS = {"short": ((5, 5), (8, 5)), "medium": ((12, 5), (12, 8), (16, 8)), "long": ((22, 8),)}
RATIOS = (0.5, 1.0, 1.5)
TFS = {"short": (1, 5, 15), "medium": (5, 15, 60), "long": (5, 15, 60), "core": (1, 5, 15)}
UNITS = [f"TP {s}" for r in STEPS for s in STEPS[r]] + [f"Trail {a}-{g}" for r in TRAILS for a, g in TRAILS[r]]
RANGE_OF_UNIT = [r for r in STEPS for _ in STEPS[r]] + [r for r in TRAILS for _ in TRAILS[r]]
MAIN_N = ((10,), (10, 50))
REAL_N = (10,)
FLOORS = (1.0, 1.25, 1.5, 2.0, 3.0)
RULES = [("base", None, None)] + [("main", n, f) for n in MAIN_N for f in FLOORS] + [
    ("real", n, f) for n in MAIN_N for f in FLOORS]
# per set (one exit) on one symbol and side, from its own settled results
FILTERS = ("every signal", "pause 60 min after a loss", "only after a loss", "only after a win")
PAUSE_S = 3600
HOLDS = (0.25, 1.0, 3.0)              # max hold as a multiple of the step's own time limit
SIDES = ("long", "short")
BASE_UNITS = [f"TP {s}" for r in STEPS for s in STEPS[r]] + [f"Trail {a}-{g}" for r in TRAILS for a, g in TRAILS[r]]
UNITS = [f"{u} {side}" for u in BASE_UNITS for side in SIDES]
RANGE_OF_UNIT = [r for r in STEPS for _ in STEPS[r] for _ in SIDES] + [r for r in TRAILS for _ in TRAILS[r] for _ in SIDES]
BLOCK_S = 4 * 3600
LOOKBACK_D = (1, 2, 5)                # days of settled results a choice reads
RECALC_H = (4, 12, 24)                # how often the choice is made again
MIN_N = (50, 500)                     # settled trades a combination needs to be chosen
MAIN_VARIANT = (5, 4, 50)

_data: list = []


def exits_of(rng: str) -> list:
    """[(exit with its own hold limit, base unit number, hold number)]"""
    if rng == "core":
        rng = "short"
    kinds = [core.Exit(s, r, 0.0) for s in STEPS[rng] for r in RATIOS]
    kinds += [core.Exit(0, r, 0.0, arm_steps=a, give_steps=g) for a, g in TRAILS[rng] for r in RATIOS]
    out = []
    for ex in kinds:
        unit = BASE_UNITS.index(f"Trail {ex.arm_steps}-{ex.give_steps}" if ex.arm_steps else f"TP {ex.step}")
        full = ex.fracs(0.001, 0.005)[4]
        for h, factor in enumerate(HOLDS):
            out.append((replace(ex, hold=max(5, int(full * factor))), unit, h))
    return out


def _init(data_dir: str, syms: list, first: float) -> None:
    for sym in syms:
        b = load(data_dir, sym)
        _data.append(b[b[:, 0] >= first])


def positions(sig: str, tf: int, trend: bool, exits: list, cost: float, sl_min: float):
    """Every virtual position: (exit, symbol, direction, entry time, settle time, net, mark net)."""
    cols: list = []
    sg = core.Signal(sig, tf, trend)
    for sym, bars in enumerate(_data):
        idx, dirs = core.signal_events({}, bars, sg.sig, sg.tf, sg.trend)
        if not len(idx):
            continue
        o, h, l, c = (np.ascontiguousarray(bars[:, k]) for k in (core.O, core.H, core.L, core.C))
        t = bars[:, core.T]
        for ei, ex in enumerate(exits):
            ev, xi, ret, _why = core.run_exit(o, h, l, c, idx, dirs, ex, cost, sl_min)
            done = xi >= 0
            entry = o[np.minimum(idx[ev] + 1, len(o) - 1)]
            mark = np.where(done, ret, dirs[ev] * (c[-1] / entry - 1.0)) - cost
            cols.append((np.full(len(ev), ei), np.full(len(ev), sym), dirs[ev], t[idx[ev]] + 60.0,
                         np.where(done, t[np.maximum(xi, 0)] + 60.0, np.inf),
                         np.where(done, ret - cost, np.nan), mark))
    return [np.concatenate([c[k] for c in cols]) for k in range(7)] if cols else None


def history(group: np.ndarray, tin: np.ndarray, tout: np.ndarray, net: np.ndarray) -> tuple:
    """For each position, from the SETTLED results of its set on its symbol and side only:
    the filter bits and the Block volume (+0.5 per winning last-1..8 sum from two such counts, max 3x)."""
    done = np.isfinite(tout)
    skey = group[done] * 100_000_000 + (tout[done] // 60).astype(np.int64)
    order = np.argsort(skey, kind="stable")
    skey = skey[order]
    res, when = net[done][order], tout[done][order]
    cs = np.concatenate([[0.0], np.cumsum(res)])
    end = np.searchsorted(skey, group * 100_000_000 + (tin // 60).astype(np.int64), "right")
    first = np.searchsorted(skey, group * 100_000_000, "left")
    has = end > first
    last = np.where(has, res[np.maximum(end - 1, 0)] if len(res) else 0.0, 0.0)
    ago = np.where(has, tin - (when[np.maximum(end - 1, 0)] if len(when) else 0.0), np.inf)
    lost, won = has & (last <= 0), has & (last > 0)
    bits = (1 + 2 * ~(lost & (ago < PAUSE_S)) + 4 * lost + 8 * won).astype(np.uint8)
    level = np.zeros(len(tin), np.int8)
    for k in range(1, 9):
        level += ((end - first >= k) & (cs[end] - cs[np.maximum(end - k, 0)] > 1e-12)).astype(np.int8)
    return bits, np.where(level >= 2, np.minimum(3.0, 1.0 + 0.5 * level), 1.0)


def rule_bits(gate, n: int) -> np.ndarray:
    """One bit per rule that admits the row."""
    out = np.ones(n, np.uint64)                                  # rule 0: Base
    mains: dict = {}
    for i, (stage, win, floor) in enumerate(RULES[1:], 1):
        if win not in mains:
            mains[win] = gate.pf(None, win)
        m = mains[win] >= floor
        if stage == "real":
            m = m & (gate.pf(m, REAL_N) >= floor)
        out |= m.astype(np.uint64) << np.uint64(i)
    return out


def count(cells: int, cell: np.ndarray, rbits, fbits, net, w) -> np.ndarray:
    out = np.zeros((cells, len(RULES), len(FILTERS), 6))
    core.kernel().ck_agg(len(cell), np.ascontiguousarray(cell, np.int32), np.ascontiguousarray(rbits),
                         np.ascontiguousarray(fbits), np.ascontiguousarray(net, np.float64),
                         np.ascontiguousarray(w, np.float64), len(RULES), len(FILTERS), out)
    return out


def shapes(p: dict) -> tuple:
    tail = (len(RULES), len(FILTERS), 6)
    return ((len(UNITS), len(HOLDS), p["pre_bins"] + p["sim_bins"]) + tail,
            (len(UNITS), len(HOLDS), p["sim_bins"] * 4) + tail)


def job(args: tuple):
    """A chunk of signal groups -> (settled results by 4h bin, traded results by entry hour,
    and per indication its traded results by 4h block)."""
    groups, p = args
    s_shape, e_shape = shapes(p)
    nbin, nh = s_shape[2], e_shape[2]
    settled, traded, per_signal = np.zeros(s_shape), np.zeros(e_shape), {}
    for rng, sig in groups:
        mine = np.zeros(e_shape)
        for tf in TFS[rng]:
            for trend in (False, True):
                sets = exits_of(rng)
                rows = positions(sig, tf, trend, [s[0] for s in sets], p["cost"], p["sl_min"])
                if rows is None:
                    continue
                ex, sym, dirs, tin, tout, net, mark = rows
                ex = ex.astype(np.int64)
                side = (dirs < 0).astype(np.int64)
                unit = np.array([s[1] for s in sets])[ex] * 2 + side
                hold = np.array([s[2] for s in sets])[ex]
                uh = unit * len(HOLDS) + hold
                fbits, mult = history((ex * 1000 + sym.astype(np.int64)) * 2 + side, tin, tout, net)
                rbits = rule_bits(core.LastN(tin, tout, net, ex * 2 + side), len(tin))
                done = np.isfinite(tout) & (tout >= p["pre_start"])
                b = ((np.where(done, tout, p["pre_start"]) - p["pre_start"]) // BLOCK_S).astype(np.int64)
                settled += count(int(np.prod(s_shape[:3])), np.where(done & (b < nbin), uh * nbin + b, -1),
                                 rbits, fbits, np.nan_to_num(net), mult).reshape(s_shape)
                sim = (tin >= p["sim_start"]) & (tin < p["end"])
                h = ((np.where(sim, tin, p["sim_start"]) - p["sim_start"]) // 3600).astype(np.int64)
                mine += count(int(np.prod(e_shape[:3])), np.where(sim, uh * nh + h, -1),
                              rbits, fbits, mark, mult).reshape(e_shape)
        traded += mine
        name = f"{sig.rsplit(':', 1)[0]} ({rng})"
        four = mine.reshape(e_shape[:2] + (p["sim_bins"], 4) + e_shape[3:]).sum(axis=3)
        per_signal[name] = four.astype(np.float32)
    return settled, traded, per_signal, len(groups)


def pf_arr(gp: np.ndarray, gl: np.ndarray) -> np.ndarray:
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(gl > 0, gp / gl, np.where(gp > 0, 99.0, 0.0))


def choose(settled: np.ndarray, p: dict, lookback_d: int, recalc_h: int, min_n: int) -> np.ndarray:
    """[unit, block] -> (hold, rule, filter) as one number, from results settled before the choice.
    Also the PF it was chosen on. -1: nothing qualifies at all."""
    nb, look, every = p["sim_bins"], lookback_d * 6, recalc_h // 4
    out = np.full((len(UNITS), nb), -1, np.int32)
    seen = np.zeros((len(UNITS), nb))
    for b in range(0, nb, every):
        now = p["pre_bins"] + b
        past = settled[:, :, max(0, now - look):now].sum(axis=2)          # [unit, hold, rule, filter, 6]
        score = np.where(past[..., 0] >= min_n, pf_arr(past[..., 1], past[..., 2]), -1.0).reshape(len(UNITS), -1)
        best = score.argmax(axis=1)
        top = score[np.arange(len(UNITS)), best]
        out[:, b:b + every] = np.where(top >= 0, best, -1)[:, None]
        seen[:, b:b + every] = top[:, None]
    return out, seen


def pick(four: np.ndarray, choice: np.ndarray, seen: np.ndarray, performing: bool) -> np.ndarray:
    """four: [unit, hold, block, rule, filter, 6] -> results [unit, block, 6] of the chosen sets."""
    units, _h, blocks = four.shape[:3]
    flat = np.moveaxis(four, 1, 2).reshape(units, blocks, -1, 6)          # (hold, rule, filter)
    take = (choice >= 0) & ((seen >= 1.0) if performing else True)
    got = np.take_along_axis(flat, np.maximum(choice, 0)[:, :, None, None], axis=2)[:, :, 0]
    return got * take[:, :, None]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--symbols", type=int, default=80)
    ap.add_argument("--pre-days", type=int, default=5)
    ap.add_argument("--sim-days", type=int, default=5)
    ap.add_argument("--warmup-days", type=int, default=10)
    ap.add_argument("--cost", type=float, default=0.1, help="round trip, percent")
    ap.add_argument("--sl-min", type=float, default=0.5, help="stop floor, percent")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--out", default="sim.json")
    a = ap.parse_args()
    syms = symbols_of(a.data, a.symbols)
    end = float(max(load(a.data, s)[-1, 0] for s in syms[:10])) + 60
    end = end // 3600 * 3600                                       # whole hours
    sim_start = end - a.sim_days * 86400
    p = {"end": end, "sim_start": sim_start, "pre_start": sim_start - a.pre_days * 86400, "cost": a.cost / 100,
         "sl_min": a.sl_min / 100, "pre_bins": a.pre_days * 6, "sim_bins": a.sim_days * 6}
    first = p["pre_start"] - a.warmup_days * 86400
    base_sigs = [n for n in core.SIGNALS if ":" not in n]
    groups = [(r, s) for r in STEPS for s in ranges.signals_of(r)] + [("core", s) for s in base_sigs]
    chunks = [(groups[i::64], p) for i in range(64)]
    s_shape, e_shape = shapes(p)
    settled, traded, per_signal = np.zeros(s_shape), np.zeros(e_shape), {}
    started = time.time()
    core.kernel()
    done = 0
    with Pool(a.jobs, _init, (a.data, syms, first)) as pool:
        for s, e, sig, n in pool.imap_unordered(job, chunks):
            settled += s
            traded += e
            per_signal.update(sig)
            done += n
            print(f"{done}/{len(groups)} indication groups, {time.time() - started:.0f}s", flush=True)

    nb = p["sim_bins"]
    four = traded.reshape(e_shape[:2] + (nb, 4) + e_shape[3:]).sum(axis=3)
    cols = lambda a, w: np.stack([a[..., 0], a[..., 4 if w else 1], a[..., 5 if w else 2], a[..., 3]], axis=-1)
    choice, seen = choose(settled, p, *MAIN_VARIANT)
    base_choice = np.full_like(choice, HOLDS.index(1.0) * len(RULES) * len(FILTERS))
    modes = {"Base (all trades)": (base_choice, seen, False, False),
             "Auto PF": (choice, seen, False, False),
             "Auto PF, performing only": (choice, seen, True, False),
             "Performing only + Block": (choice, seen, True, True),
             "Auto PF + Block": (choice, seen, False, True)}
    by_block, by_hour, signals = [], [], {}
    for name, (ch, sn, perf, weighted) in modes.items():
        by_block.append(cols(pick(four, ch, sn, perf), weighted))
        hourly = np.zeros((len(UNITS), nb * 4, 6))
        for h in range(4):                                        # hour h of every block
            hourly[:, h::4] = pick(traded[:, :, h::4], ch, sn, perf)
        by_hour.append(cols(hourly, weighted).sum(axis=0))
    for name, arr in per_signal.items():
        signals[name] = [cols(pick(arr, ch, sn, perf), w).sum(axis=(0, 1)).tolist()
                         for ch, sn, perf, w in modes.values()]
    variants = []
    for look in LOOKBACK_D:
        if look > a.pre_days:
            continue
        for every in RECALC_H:
            for mn in MIN_N:
                ch, sn = choose(settled, p, look, every, mn)
                got = pick(four, ch, sn, True)
                tot, blk = got.sum(axis=(0, 1)), got.sum(axis=0)
                variants.append({"lookbackDays": look, "recalcHours": every, "minTrades": mn, "trades": int(tot[0]),
                                 "pf": round(core.pf_of(tot[1], tot[2]), 3), "pfBlock": round(core.pf_of(tot[4], tot[5]), 3),
                                 "blocksUp": int((blk[:, 1] > blk[:, 2]).sum()), "blocks": int((blk[:, 0] > 0).sum())})
    combos = [{"hold": HOLDS[h], "rule": r, "filter": f} for h in range(len(HOLDS)) for r in range(len(RULES))
              for f in range(len(FILTERS))]
    chosen = np.where((choice >= 0) & (seen >= 1.0), choice, -1)
    with open(a.out, "w") as f:
        json.dump({"params": p, "symbols": len(syms), "indications": len(groups), "costPct": a.cost,
                   "slMinPct": a.sl_min, "modes": list(modes), "units": UNITS, "rangeOfUnit": RANGE_OF_UNIT,
                   "rules": RULES, "filters": FILTERS, "holds": HOLDS, "combos": combos, "choice": chosen.tolist(),
                   "byBlock": np.array(by_block).tolist(), "byHour": np.array(by_hour).tolist(), "signals": signals,
                   "variants": variants, "runtimeS": round(time.time() - started)}, f)
    print(f"done in {time.time() - started:.0f}s")
    for m, name in enumerate(modes):
        n, gp, gl, wins = by_hour[m].sum(axis=0)
        h = by_hour[m]
        print(f"{name:28} trades {int(n):>10} PF {core.pf_of(gp, gl):.3f} win {wins / max(n, 1):.1%} "
              f"green hours {int((h[:, 1] > h[:, 2]).sum())}/{int((h[:, 0] > 0).sum())}")
    for v in sorted(variants, key=lambda v: -v["pf"])[:6]:
        print(v)


if __name__ == "__main__":
    main()
