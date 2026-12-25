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
MAIN_N = ((5,), (10,), (10, 50))
REAL_N = (10,)
FLOORS = (1.0, 1.5, 3.0)
RULES = [("base", None, None)] + [("main", n, f) for n in MAIN_N for f in FLOORS] + [
    ("real", n, f) for n in MAIN_N for f in FLOORS]
# per set (one exit) on one symbol and side, from its own settled results
FILTERS = ("every signal", "pause 60 min after a loss", "only after a loss", "only after a win",
           "Axis last 4 positive", "Axis prev 12 positive", "Axis continuation (2 wins)", "Axis pause after 2 losses",
           "Axis pause after 3 losses")
PAUSE_S = 3600
HOLDS = (0.25, 1.0)              # max hold as a multiple of the step's own time limit
SIDES = ("long", "short")
BASE_UNITS = [f"TP {s}" for r in STEPS for s in STEPS[r]] + [f"Trail {a}-{g}" for r in TRAILS for a, g in TRAILS[r]]
UNITS = [f"{u} {side}" for u in BASE_UNITS for side in SIDES]
RANGE_OF_UNIT = [r for r in STEPS for _ in STEPS[r] for _ in SIDES] + [r for r in TRAILS for _ in TRAILS[r] for _ in SIDES]
BLOCK_S = 4 * 3600
LOOKBACK_H = (24, 48, 120)            # hours of settled results a choice reads
RECALC_H = (1, 4, 24)                 # how often the choice is made again
MIN_N = (50, 500)                     # settled trades a combination needs to be chosen
SCORES = ("pf", "hourly")             # best PF, or most positive hours among those with PF >= 1
MAIN_VARIANT = (24, 1, 50, "hourly")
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


def _init(data_dir: str, syms: list, first: float, last: float) -> None:
    for sym in syms:
        b = load(data_dir, sym)
        _data.append(b[(b[:, 0] >= first) & (b[:, 0] < last)])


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
    cw = np.concatenate([[0], np.cumsum(res > 0)])
    end = np.searchsorted(skey, group * 100_000_000 + (tin // 60).astype(np.int64), "right")
    first = np.searchsorted(skey, group * 100_000_000, "left")
    have = end - first
    has = have > 0
    prev = np.maximum(end - 1, 0)
    last = np.where(has, res[prev] if len(res) else 0.0, 0.0)
    ago = np.where(has, tin - (when[prev] if len(when) else 0.0), np.inf)
    lost, won = has & (last <= 0), has & (last > 0)

    def total(k: int) -> np.ndarray:                              # sum of the last k settled results
        return np.where(have >= k, cs[end] - cs[np.maximum(end - k, 0)], -np.inf)

    def wins(k: int) -> np.ndarray:                               # wins among them, -1 while fewer than k
        return np.where(have >= k, cw[end] - cw[np.maximum(end - k, 0)], -1)

    masks = (np.ones(len(tin), bool), ~(lost & (ago < PAUSE_S)), lost, won, total(4) > 1e-12, total(12) > 1e-12,
             wins(2) == 2, wins(2) != 0, wins(3) != 0)
    bits = np.zeros(len(tin), np.uint16)
    for i, m in enumerate(masks):
        bits |= m.astype(np.uint16) << np.uint16(i)
    level = np.zeros(len(tin), np.int8)
    for k in range(1, 9):
        level += (total(k) > 1e-12).astype(np.int8)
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
                         np.ascontiguousarray(fbits, np.uint16), np.ascontiguousarray(net, np.float64),
                         np.ascontiguousarray(w, np.float64), len(RULES), len(FILTERS), out)
    return out


def shapes(p: dict) -> tuple:
    tail = (len(RULES), len(FILTERS), 6)
    return ((len(UNITS), len(HOLDS), p["pre_h"] + p["sim_h"]) + tail,
            (len(UNITS), len(HOLDS), p["sim_h"]) + tail)


def research_rows(sig: str, tf: int, trend: bool, configs: list, p: dict, settled: np.ndarray, traded: np.ndarray):
    """The fixed short-TP set of scripts/research_short.py: [step, hour, 6], settled and by entry hour."""
    exits, keys = [], []
    for c in configs:
        key = (c["step"], c["slRatio"], c["hold"])
        if key not in keys:
            keys.append(key)
            full = core.Exit(c["step"], 1.0, 0.0).fracs(0.001, 0.005)[4]
            exits.append(core.Exit(c["step"], c["slRatio"], 0.0, hold=max(5, int(full * c["hold"]))))
    rows = positions(sig, tf, trend, exits, p["cost"], p["sl_min"])
    if rows is None:
        return
    ex, sym, dirs, tin, tout, net, mark = rows
    ex = ex.astype(np.int64)
    side = (dirs < 0).astype(np.int64)
    fbits, mult = history((ex * 1000 + sym.astype(np.int64)) * 2 + side, tin, tout, net)
    nh = settled.shape[1]
    for c in configs:
        e = keys.index((c["step"], c["slRatio"], c["hold"]))
        mine = (ex == e) & (side == SIDES.index(c["side"])) & ((fbits >> np.uint16(c["filter"])) & 1 == 1)
        row = c["step"] - 1
        for rows_, when, value, out, first in (
                (mine & np.isfinite(tout) & (tout >= p["pre_start"]), tout, net, settled, p["pre_start"]),
                (mine & (tin >= p["sim_start"]) & (tin < p["end"]), tin, mark, traded, p["sim_start"])):
            if not rows_.any():
                continue
            h = ((when[rows_] - first) // 3600).astype(np.int64)
            keep = h < out.shape[1]
            h, v, w = h[keep], value[rows_][keep], mult[rows_][keep]
            g, l = np.maximum(v, 0), np.maximum(-v, 0)
            for col, x in enumerate((np.ones(len(v)), g, l, (v > 0).astype(float), g * w, l * w)):
                out[row, :, col] += np.bincount(h, weights=x, minlength=out.shape[1])


def job(args: tuple):
    """A chunk of signal groups -> settled and traded results by hour, per indication by 4h block,
    and the research set."""
    groups, p, research = args
    s_shape, e_shape = shapes(p)
    nbin, nh = s_shape[2], e_shape[2]
    settled, traded, per_signal = np.zeros(s_shape), np.zeros(e_shape), {}
    r_settled, r_traded = np.zeros((6, nbin, 6)), np.zeros((6, nh, 6))
    for rng, sig in groups:
        mine = np.zeros(e_shape)
        for tf in TFS[rng]:
            for trend in (False, True):
                configs = research.get((sig, tf, trend))
                if configs:
                    research_rows(sig, tf, trend, configs, p, r_settled, r_traded)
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
                b = ((np.where(done, tout, p["pre_start"]) - p["pre_start"]) // 3600).astype(np.int64)
                settled += count(int(np.prod(s_shape[:3])), np.where(done & (b < nbin), uh * nbin + b, -1),
                                 rbits, fbits, np.nan_to_num(net), mult).reshape(s_shape)
                sim = (tin >= p["sim_start"]) & (tin < p["end"])
                h = ((np.where(sim, tin, p["sim_start"]) - p["sim_start"]) // 3600).astype(np.int64)
                mine += count(int(np.prod(e_shape[:3])), np.where(sim, uh * nh + h, -1),
                              rbits, fbits, mark, mult).reshape(e_shape)
        traded += mine
        name = f"{sig.rsplit(':', 1)[0]} ({rng})"
        four = mine.reshape(e_shape[:2] + (nh // 4, 4) + e_shape[3:]).sum(axis=3)
        per_signal[name] = four.astype(np.float32)
    return settled, traded, per_signal, len(groups), r_settled, r_traded


def pf_arr(gp: np.ndarray, gl: np.ndarray) -> np.ndarray:
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(gl > 0, gp / gl, np.where(gp > 0, 99.0, 0.0))


class Choice:
    """Running totals of the settled results, so that any lookback at any hour costs one subtraction."""

    def __init__(self, settled: np.ndarray, p: dict):
        shape = list(settled.shape)
        shape[2] += 1
        self.p = p
        self.cum = np.zeros(shape, np.float32)
        np.cumsum(settled, axis=2, out=self.cum[:, :, 1:], dtype=np.float32)
        self.up = np.zeros(shape[:-1], np.int16)
        np.cumsum(settled[..., 1] > settled[..., 2], axis=2, out=self.up[:, :, 1:], dtype=np.int16)
        self.active = np.zeros(shape[:-1], np.int16)
        np.cumsum(settled[..., 0] > 0, axis=2, out=self.active[:, :, 1:], dtype=np.int16)

    def __call__(self, lookback_h: int, recalc_h: int, min_n: int, score: str) -> tuple:
        """[unit, hour] -> (hold, rule, filter) as one number; the PF it was chosen on; and whether
        Block volume improved that PF. Only results settled before the hour are read."""
        nh = self.p["sim_h"]
        out = np.full((len(UNITS), nh), -1, np.int32)
        seen, block = np.zeros((len(UNITS), nh)), np.zeros((len(UNITS), nh), bool)
        for hour in range(0, nh, recalc_h):
            now = self.p["pre_h"] + hour
            lo = max(0, now - lookback_h)
            past = self.cum[:, :, now] - self.cum[:, :, lo]               # [unit, hold, rule, filter, 6]
            flat = pf_arr(past[..., 1], past[..., 2])
            value = flat
            if score == "hourly":
                share = (self.up[:, :, now] - self.up[:, :, lo]) / np.maximum(self.active[:, :, now]
                                                                            - self.active[:, :, lo], 1)
                value = np.where(flat >= 1.0, 100.0 + share * 100.0 + np.minimum(flat, 99.0) / 1000.0, flat)
            value = np.where(past[..., 0] >= min_n, value, -1.0).reshape(len(UNITS), -1)
            best = value.argmax(axis=1)
            u = np.arange(len(UNITS))
            found = value[u, best] >= 0
            raised = pf_arr(past[..., 4], past[..., 5]).reshape(len(UNITS), -1)[u, best]
            chosen_pf = flat.reshape(len(UNITS), -1)[u, best]
            out[:, hour:hour + recalc_h] = np.where(found, best, -1)[:, None]
            seen[:, hour:hour + recalc_h] = np.where(found, chosen_pf, 0.0)[:, None]
            block[:, hour:hour + recalc_h] = (raised > chosen_pf)[:, None]
        return out, seen, block


def pick(traded: np.ndarray, choice: np.ndarray, seen: np.ndarray, performing: bool,
         block: np.ndarray = None) -> np.ndarray:
    """traded: [unit, hold, hour, rule, filter, 6] -> [unit, hour, (n, gain, loss, wins)] of the chosen
    sets; where `block` is set the Block volume applies."""
    units, _h, hours = traded.shape[:3]
    flat = np.moveaxis(traded, 1, 2).reshape(units, hours, -1, 6)         # (hold, rule, filter)
    take = (choice >= 0) & ((seen >= 1.0) if performing else True)
    got = np.take_along_axis(flat, np.maximum(choice, 0)[:, :, None, None], axis=2)[:, :, 0] * take[:, :, None]
    out = got[..., [0, 1, 2, 3]].astype(np.float64)
    if block is not None:
        out[..., 1:3] = np.where(block[:, :, None], got[..., [4, 5]], got[..., [1, 2]])
    return out


def research_gate(settled: np.ndarray, p: dict, lookback_h: int, recalc_h: int) -> np.ndarray:
    """[step, hour] -> True while that step's research set had PF >= 1 over the lookback."""
    out = np.zeros((6, p["sim_h"]), bool)
    for hour in range(0, p["sim_h"], recalc_h):
        now = p["pre_h"] + hour
        past = settled[:, max(0, now - lookback_h):now].sum(axis=1)
        out[:, hour:hour + recalc_h] = ((past[:, 0] >= 20) & (pf_arr(past[:, 1], past[:, 2]) >= 1.0))[:, None]
    return out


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
    ap.add_argument("--end-offset-days", type=float, default=0, help="stop this long before the data ends")
    ap.add_argument("--research", help="research_short.py result: its short-TP set is traded as its own mode")
    ap.add_argument("--variant", help="lookbackH,recalcH,minN,score of the main tables")
    a = ap.parse_args()
    syms = symbols_of(a.data, a.symbols)
    end = float(max(load(a.data, s)[-1, 0] for s in syms[:10])) + 60
    end = end // 3600 * 3600 - a.end_offset_days * 86400           # whole hours
    sim_start = end - a.sim_days * 86400
    p = {"end": end, "sim_start": sim_start, "pre_start": sim_start - a.pre_days * 86400, "cost": a.cost / 100,
         "sl_min": a.sl_min / 100, "pre_h": a.pre_days * 24, "sim_h": a.sim_days * 24}
    variant = MAIN_VARIANT
    if a.variant:
        x = a.variant.split(",")
        variant = (int(x[0]), int(x[1]), int(x[2]), x[3])
    research: dict = {}
    if a.research:
        for c in json.load(open(a.research))["configs"]:
            research.setdefault((c["indication"], c["tf"], c["trend"]), []).append(c)
    first = p["pre_start"] - a.warmup_days * 86400
    base_sigs = [n for n in core.SIGNALS if ":" not in n]
    groups = [(r, s) for r in STEPS for s in ranges.signals_of(r)] + [("core", s) for s in base_sigs]
    parts = 24
    chunks = [(groups[i::parts], p, research) for i in range(parts)]
    s_shape, e_shape = shapes(p)
    settled, traded, per_signal = np.zeros(s_shape, np.float32), np.zeros(e_shape, np.float32), {}
    r_settled, r_traded = np.zeros((6, s_shape[2], 6)), np.zeros((6, e_shape[2], 6))
    started = time.time()
    core.kernel()
    done = 0
    with Pool(a.jobs, _init, (a.data, syms, first, p["end"])) as pool:
        for sv, ev, sig, n, rs, rt in pool.imap_unordered(job, chunks):
            settled += sv
            traded += ev
            r_settled += rs
            r_traded += rt
            per_signal.update(sig)
            done += n
            print(f"{done}/{len(groups)} indication groups, {time.time() - started:.0f}s", flush=True)

    nh, nb = p["sim_h"], p["sim_h"] // 4
    chooser = Choice(settled, p)
    choice, seen, block = chooser(*variant)
    base = np.full_like(choice, HOLDS.index(1.0) * len(RULES) * len(FILTERS))
    no = np.zeros_like(block)
    specs = {"Base (all trades)": (base, seen, False, no),
             "Auto PF": (choice, seen, False, no),
             "Performing only": (choice, seen, True, no),
             "Performing only + Block auto": (choice, seen, True, block),
             "Performing only + Block always": (choice, seen, True, ~no)}
    by_block, by_hour, hourly_units = [], [], {}
    four4 = lambda x: x.reshape(x.shape[0], nb, 4, 4).sum(axis=2)          # [unit, hour, 4] -> [unit, block, 4]
    for name, (ch, sn, perf, blk) in specs.items():
        got = pick(traded, ch, sn, perf, blk)
        hourly_units[name] = got
        by_block.append(four4(got))
        by_hour.append(got.sum(axis=0))
    # per indication the choice is made every 4 h at most: its results are kept by 4 h block only
    ch4, sn4, blk4 = chooser(variant[0], max(4, variant[1]), variant[2], variant[3])
    starts = np.arange(0, nh, 4)
    by4 = [(base, seen, False, no), (ch4, sn4, False, no), (ch4, sn4, True, no), (ch4, sn4, True, blk4),
           (ch4, sn4, True, ~no)]
    signals = {name: [pick(arr, ch[:, starts], sn[:, starts], perf, blk[:, starts]).sum(axis=(0, 1)).tolist()
                      for ch, sn, perf, blk in by4] for name, arr in per_signal.items()}
    res_modes = {}
    if research:
        gate = research_gate(r_settled, p, variant[0], variant[1])
        flat = r_traded[..., [0, 1, 2, 3]]
        res_modes = {"Research set TP 1-6": flat.tolist(),
                     "Research set TP 1-6, performing only": (flat * gate[:, :, None]).tolist()}
    variants = []
    for look in LOOKBACK_H:
        if look > p["pre_h"]:
            continue
        for every in RECALC_H:
            for mn in MIN_N:
                for score in SCORES:
                    ch, sn, blk = chooser(look, every, mn, score)
                    got = pick(traded, ch, sn, True)
                    tot, hours = got.sum(axis=(0, 1)), got.sum(axis=0)
                    raised = pick(traded, ch, sn, True, blk).sum(axis=(0, 1))
                    variants.append({"lookbackH": look, "recalcH": every, "minTrades": mn, "score": score,
                                     "trades": int(tot[0]), "pf": float(round(core.pf_of(tot[1], tot[2]), 3)),
                                     "pfBlock": float(round(core.pf_of(raised[1], raised[2]), 3)),
                                     "hoursUp": int((hours[:, 1] > hours[:, 2]).sum()),
                                     "hours": int((hours[:, 0] > 0).sum())})
    combos = [{"hold": HOLDS[h], "rule": r, "filter": f} for h in range(len(HOLDS)) for r in range(len(RULES))
              for f in range(len(FILTERS))]
    chosen = np.where((choice >= 0) & (seen >= 1.0), choice, -1)
    with open(a.out, "w") as f:
        json.dump({"params": p, "symbols": len(syms), "indications": len(groups), "costPct": a.cost,
                   "slMinPct": a.sl_min, "modes": list(specs), "units": UNITS, "rangeOfUnit": RANGE_OF_UNIT,
                   "rules": RULES, "filters": FILTERS, "holds": HOLDS, "combos": combos, "choice": chosen.tolist(),
                   "byBlock": np.array(by_block).tolist(), "byHour": np.array(by_hour).tolist(), "signals": signals,
                   "research": res_modes, "variant": list(variant),
                   "variants": variants, "runtimeS": round(time.time() - started)}, f)
    print(f"done in {time.time() - started:.0f}s, variant {variant}")
    for name, h in list(zip(specs, by_hour)) + [(k, np.array(v).sum(axis=0)) for k, v in res_modes.items()]:
        n, gp, gl, wins = h.sum(axis=0)
        print(f"{name:40} trades {int(n):>10} PF {core.pf_of(gp, gl):.3f} win {wins / max(n, 1):.1%} "
              f"green hours {int((h[:, 1] > h[:, 2]).sum())}/{int((h[:, 0] > 0).sum())}")
    for v in sorted(variants, key=lambda v: -v["pf"])[:6]:
        print(v)


if __name__ == "__main__":
    main()
