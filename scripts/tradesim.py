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
RATIOS = (1.5, 3.0, 5.0)          # stop as a multiple of the target; a config variant of every step
TFS = {"short": (1, 5, 15), "medium": (5, 15, 60), "long": (5, 15, 60), "core": (1, 5, 15), "engine": (1,)}
UNITS = [f"TP {s}" for r in STEPS for s in STEPS[r]] + [f"Trail {a}-{g}" for r in TRAILS for a, g in TRAILS[r]]
RANGE_OF_UNIT = [r for r in STEPS for _ in STEPS[r]] + [r for r in TRAILS for _ in TRAILS[r]]
# Stage rules, read from the set's closed results over all symbols (long and short apart). scripts/lastn_study.py
# found that only long windows with a high floor pick winners; short windows are kept for comparison.
REAL_N = (10,)
RULES = [("base", None, None)] + [("main", n, f) for n, floors in
         (((10, 50), (1.0, 3.0)), ((50, 200), (1.0, 3.0)), ((100,), (1.0, 5.0, 8.0)),
          # single windows: the short ones react fast, the long one is the most stable
          ((5,), (1.0, 1.5)), ((10,), (1.0, 1.5)), ((25,), (1.0, 1.5)), ((50,), (1.0, 1.5)), ((200,), (1.0, 1.5)))
         for f in floors] + [
         ("real", (10, 50), 1.0), ("real", (10, 50), 3.0), ("real", (50, 200), 3.0), ("real", (100,), 5.0)]
GATES = (("main", (50, 200), 3.0), ("main", (100,), 5.0), ("main", (100,), 8.0))   # also traded as fixed modes
# per set (one exit) on one symbol and side, from its own settled results
FILTERS = ("every signal", "pause 60 min after a loss", "only after a loss", "only after a win",
           "Axis last 4 positive", "Axis prev 12 positive", "Axis continuation (2 wins)", "Axis pause after 2 losses",
           "Axis pause after 3 losses",
           "Pause 2 after a losing last 4", "Pause 4 after a losing last 4", "Next 4 after a last 4 turns positive",
           "Next 8 after a last 4 turns positive", "Exec End: last full block of 4 positive",
           "Exec End: last full block of 8 positive", "Last 8 and last 24 positive")
PAUSE_S = 3600
# the config variants of every step: (stop ratio, hold as a multiple of the step's own limit, averaging down)
VARIANTS = [(r, h, False) for r in RATIOS for h in (0.25, 1.0)] + [(3.0, 1.0, True)]
HOLDS = tuple(f"SL {r:g}x, hold {h:g}x" + (", DCA" if d else "") for r, h, d in VARIANTS)
DCA_V = len(VARIANTS) - 1
BASE_V = HOLDS.index("SL 3x, hold 1x")
LEGACY = ("legacy:general", "legacy:indications")     # the engine's own two signal packs, 1-minute bars
SIDES = ("long", "short")
BASE_UNITS = [f"TP {s}" for r in STEPS for s in STEPS[r]] + [f"Trail {a}-{g}" for r in TRAILS for a, g in TRAILS[r]]
UNITS = [f"{u} {side}" for u in BASE_UNITS for side in SIDES]
RANGE_OF_UNIT = [r for r in STEPS for _ in STEPS[r] for _ in SIDES] + [r for r in TRAILS for _ in TRAILS[r] for _ in SIDES]
BLOCK_S = 4 * 3600
MAIN_STAGE = RULES.index(("main", (10, 50), 1.0))
LOOKBACK_H = (24, 48, 120)            # hours of settled results a choice reads
RECALC_H = (1, 4, 24)                 # how often the choice is made again
MIN_N = (50, 500)                     # settled trades a combination needs to be chosen
SCORES = ("pf", "hourly")             # best PF, or most positive hours among those with PF >= 1
LANES = (1, 3)                        # parallel lanes per TP step and side, each with a different filter
MAIN_VARIANT = (24, 1, 50, "hourly", 1)
_data: list = []


def disabled() -> dict:
    """server/pulse/disabled_configs.json. PULSE_ALL_SIGNALS=1 simulates everything anyway; PULSE_ALL_STEPS=1
    simulates every step and DCA but keeps the removed indications out."""
    if os.environ.get("PULSE_ALL_SIGNALS") or os.environ.get("PULSE_ALL_STEPS"):
        return {}
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server", "pulse", "disabled_configs.json")) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def exits_of(rng: str) -> list:
    """[(exit with its own stop and hold limit, base unit number, variant number)]"""
    if rng in ("core", "engine"):
        rng = "short"
    kinds = [(s, 0, 0) for s in STEPS[rng]] + [(0, a, g) for a, g in TRAILS[rng]]
    out = []
    off = disabled()
    for step, arm, give in kinds:
        if step in off.get("tpSteps", ()):
            continue
        unit = BASE_UNITS.index(f"Trail {arm}-{give}" if arm else f"TP {step}")
        for v, (ratio, factor, dca) in enumerate(VARIANTS):
            if dca and (arm or off.get("dca")):
                continue                                        # DCA has its own target, no trailing
            ex = core.Exit(step, ratio, 0.0, arm_steps=arm, give_steps=give)
            out.append((replace(ex, hold=max(5, int(ex.fracs(0.001, 0.005)[4] * factor))), unit, v))
    return out


_events: list = []                     # per symbol: {pack: (bar time, direction)} of the engine's own packs


def _init(data_dir: str, syms: list, first: float, last: float, events_dir: str = "") -> None:
    for sym in syms:
        b = load(data_dir, sym)
        _data.append(b[(b[:, 0] >= first) & (b[:, 0] < last)])
        if events_dir:
            z = np.load(os.path.join(events_dir, sym + ".npz"))
            _events.append({k: (z["t"], z[k]) for k in ("general", "indications")})


def signals(sym: int, bars: np.ndarray, sg) -> tuple:
    """core.signal_events, with the engine packs read from their precomputed per-bar directions."""
    if not sg.sig.startswith("legacy:"):
        return core.signal_events({}, bars, sg.sig, sg.tf, sg.trend)
    t, d = _events[sym][sg.sig.split(":", 1)[1]]
    ev = np.zeros(len(bars), np.int8)
    at = np.searchsorted(bars[:, core.T], t)
    ok = (at < len(bars)) & (bars[np.minimum(at, len(bars) - 1), core.T] == t)
    ev[at[ok]] = d[ok]
    series = core.Series(bars)
    series.memo("sig:" + sg.sig, lambda: ev)
    cache = {1: (series, np.arange(len(bars), dtype=np.int64))}
    return core.signal_events(cache, bars, sg.sig, 1, sg.trend)


def positions(sig: str, tf: int, trend: bool, exits: list, cost: float, sl_min: float, dca: list = None):
    """Every virtual position: (exit, symbol, direction, entry time, settle time, net, mark net).
    dca[i] True: exit i averages down; its results are per unit of the first position."""
    cols: list = []
    sg = core.Signal(sig, tf, trend)
    for sym, bars in enumerate(_data):
        if len(bars) < 500:                                       # not listed (long enough) in this span
            continue
        idx, dirs = signals(sym, bars, sg)
        if not len(idx):
            continue
        o, h, l, c = (np.ascontiguousarray(bars[:, k]) for k in (core.O, core.H, core.L, core.C))
        t = bars[:, core.T]
        for ei, ex in enumerate(exits):
            if dca and dca[ei]:
                ev, xi, ret, size = core.run_dca(o, h, l, c, idx, dirs, ex, cost, sl_min)
            else:
                ev, xi, ret, _why = core.run_exit(o, h, l, c, idx, dirs, ex, cost, sl_min)
                size = 1.0
            done = xi >= 0
            entry = o[np.minimum(idx[ev] + 1, len(o) - 1)]
            mark = np.where(done, ret, dirs[ev] * (c[-1] / entry - 1.0) * size) - cost * size
            cols.append((np.full(len(ev), ei), np.full(len(ev), sym), dirs[ev], t[idx[ev]] + 60.0,
                         np.where(done, t[np.maximum(xi, 0)] + 60.0, np.inf),
                         np.where(done, ret - cost * size, np.nan), mark))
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

    # last-N state after every settled result, inside its own set
    k = np.arange(len(skey))
    gfirst = np.searchsorted(skey, (skey // 100_000_000) * 100_000_000, "left")
    w4 = cs[k + 1] - cs[np.maximum(k - 3, 0)]
    full = k - gfirst >= 3
    bad = full & (w4 <= 1e-12)
    pos = full & (w4 > 1e-12)
    turned = pos.copy()
    turned[1:] &= ~(pos[:-1] & (k[1:] > gfirst[1:]))
    lastbad = np.maximum.accumulate(np.where(bad, k, -1)) if len(k) else k
    lastturn = np.maximum.accumulate(np.where(turned, k, -1)) if len(k) else k

    def since(marks: np.ndarray) -> np.ndarray:                   # results settled after the mark, -1: none in set
        at = marks[prev] if len(marks) else np.full(len(tin), -1)
        return np.where(has & (at >= first), end - 1 - at, -1)

    quiet = since(lastbad)                                        # results since the last losing last-4
    after = since(lastturn)                                       # results since the last-4 turned positive

    def exec_end(n: int) -> np.ndarray:                           # decided only when a block of n has executed
        blocks = have // n
        stop = first + blocks * n
        return (blocks > 0) & (cs[stop] - cs[np.maximum(stop - n, 0)] > 1e-12)

    masks = (np.ones(len(tin), bool), ~(lost & (ago < PAUSE_S)), lost, won, total(4) > 1e-12, total(12) > 1e-12,
             wins(2) == 2, wins(2) != 0, wins(3) != 0,
             (quiet < 0) | (quiet >= 2), (quiet < 0) | (quiet >= 4), (after >= 0) & (after < 4),
             (after >= 0) & (after < 8), exec_end(4), exec_end(8), (total(8) > 1e-12) & (total(24) > 1e-12))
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


def count(out: np.ndarray, cell: np.ndarray, rbits, fbits, net, w) -> None:
    """Add every row into out[cell, rule, filter] (float32, in place)."""
    core.kernel().ck_agg(len(cell), np.ascontiguousarray(cell, np.int32), np.ascontiguousarray(rbits),
                         np.ascontiguousarray(fbits, np.uint16), np.ascontiguousarray(net, np.float64),
                         np.ascontiguousarray(w, np.float64), len(RULES), len(FILTERS), out)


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
    settled, traded = np.zeros(s_shape, np.float32), np.zeros(e_shape, np.float32)
    per_signal: dict = {}
    mine = np.zeros(e_shape, np.float32)
    r_settled, r_traded = np.zeros((6, nbin, 6)), np.zeros((6, nh, 6))
    by_sym = np.zeros((len(_data), 2, 2, 4))      # [symbol, all | Main passed, half, (n, gain, loss, wins)]
    for rng, sig in groups:
        mine[:] = 0
        for tf in TFS[rng]:
            for trend in (False, True):
                configs = research.get((sig, tf, trend))
                if configs:
                    research_rows(sig, tf, trend, configs, p, r_settled, r_traded)
                sets = exits_of(rng)
                rows = positions(sig, tf, trend, [s[0] for s in sets], p["cost"], p["sl_min"], [s[2] == DCA_V for s in sets])
                if rows is None:
                    continue
                ex, sym, dirs, tin, tout, net, mark = rows
                ex = ex.astype(np.int64)
                side = (dirs < 0).astype(np.int64)
                unit = np.array([s[1] for s in sets])[ex] * 2 + side
                hold = np.array([s[2] for s in sets])[ex]
                uh = unit * len(HOLDS) + hold                  # hold: the variant number
                fbits, mult = history((ex * 1000 + sym.astype(np.int64)) * 2 + side, tin, tout, net)
                rbits = rule_bits(core.LastN(tin, tout, net, ex * 2 + side), len(tin))
                done = np.isfinite(tout) & (tout >= p["pre_start"])
                b = ((np.where(done, tout, p["pre_start"]) - p["pre_start"]) // 3600).astype(np.int64)
                count(settled, np.where(done & (b < nbin), uh * nbin + b, -1), rbits, fbits, np.nan_to_num(net), mult)
                sim = (tin >= p["sim_start"]) & (tin < p["end"])
                h = ((np.where(sim, tin, p["sim_start"]) - p["sim_start"]) // 3600).astype(np.int64)
                count(mine, np.where(sim, uh * nh + h, -1), rbits, fbits, mark, mult)
                passed = (rbits >> np.uint64(MAIN_STAGE)) & np.uint64(1) == 1
                for gate, keep in enumerate((sim, sim & passed)):
                    key = (sym.astype(np.int64) * 2 + (h >= nh // 2))[keep]
                    v = mark[keep]
                    for col, x in enumerate((np.ones(len(v)), np.maximum(v, 0), np.maximum(-v, 0), v > 0)):
                        by_sym[:, gate, :, col] += np.bincount(key, weights=x, minlength=len(_data) * 2).reshape(-1, 2)
        traded += mine
        name = f"{sig if rng == 'engine' else sig.rsplit(':', 1)[0]} ({rng})"
        # [all trades | only what passed the Main stage (last 10 and 50)][side][n, gain, loss, wins]
        total = mine.sum(axis=2, dtype=np.float64)
        per_signal[name] = [[total[side::2, :, rule, 0, :4].sum(axis=(0, 1)).tolist() for side in (0, 1)]
                            for rule in (0, MAIN_STAGE)]
    return settled, traded, per_signal, len(groups), r_settled, r_traded, by_sym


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

    def __call__(self, lookback_h: int, recalc_h: int, min_n: int, score: str, lanes: int = 1) -> tuple:
        """[unit, hour, lane] -> (variant, rule, filter) as one number; the PF it was chosen on; and
        whether Block volume improved that PF. Only results settled before the hour are read. Every
        further lane takes the best combination of a different set filter."""
        nh = self.p["sim_h"]
        out = np.full((len(UNITS), nh, lanes), -1, np.int32)
        seen, block = np.zeros((len(UNITS), nh, lanes)), np.zeros((len(UNITS), nh, lanes), bool)
        nf = len(FILTERS)
        u = np.arange(len(UNITS))
        for hour in range(0, nh, recalc_h):
            now = self.p["pre_h"] + hour
            lo = max(0, now - lookback_h)
            past = self.cum[:, :, now] - self.cum[:, :, lo]               # [unit, variant, rule, filter, 6]
            flat = pf_arr(past[..., 1], past[..., 2])
            value = flat
            if score == "hourly":
                share = (self.up[:, :, now] - self.up[:, :, lo]) / np.maximum(self.active[:, :, now]
                                                                            - self.active[:, :, lo], 1)
                value = np.where(flat >= 1.0, 100.0 + share * 100.0 + np.minimum(flat, 99.0) / 1000.0, flat)
            value = np.where(past[..., 0] >= min_n, value, -1.0).reshape(len(UNITS), -1, nf)
            row = value.argmax(axis=1)                                    # best (variant, rule) per filter
            top = np.take_along_axis(value, row[:, None, :], axis=1)[:, 0]
            order = np.argsort(-top, axis=1, kind="stable")[:, :lanes]
            best = np.take_along_axis(row, order, axis=1) * nf + order
            found = np.take_along_axis(top, order, axis=1) >= 0
            raised = pf_arr(past[..., 4], past[..., 5]).reshape(len(UNITS), -1)[u[:, None], best]
            chosen_pf = flat.reshape(len(UNITS), -1)[u[:, None], best]
            out[:, hour:hour + recalc_h] = np.where(found, best, -1)[:, None]
            seen[:, hour:hour + recalc_h] = np.where(found, chosen_pf, 0.0)[:, None]
            block[:, hour:hour + recalc_h] = (raised > chosen_pf)[:, None]
        return out, seen, block


def pick(traded: np.ndarray, choice: np.ndarray, seen: np.ndarray, performing: bool,
         block: np.ndarray = None) -> np.ndarray:
    """traded: [unit, variant, hour, rule, filter, 6] -> [unit, hour, (n, gain, loss, wins)] of the chosen
    lanes; where `block` is set the Block volume applies."""
    units, _v, hours = traded.shape[:3]
    flat = np.moveaxis(traded, 1, 2).reshape(units, hours, -1, 6)         # (variant, rule, filter)
    out = np.zeros((units, hours, 4))
    for lane in range(choice.shape[2]):
        ch = choice[:, :, lane]
        take = (ch >= 0) & ((seen[:, :, lane] >= 1.0) if performing else True)
        got = np.take_along_axis(flat, np.maximum(ch, 0)[:, :, None, None], axis=2)[:, :, 0] * take[:, :, None]
        one = got[..., [0, 1, 2, 3]].astype(np.float64)
        if block is not None:
            one[..., 1:3] = np.where(block[:, :, lane, None], got[..., [4, 5]], got[..., [1, 2]])
        out += one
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
    ap.add_argument("--engine-events", default="", help="scripts/engine_events.py output: general and indications packs")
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
        variant = (int(x[0]), int(x[1]), int(x[2]), x[3], int(x[4]) if len(x) > 4 else 1)
    research: dict = {}
    if a.research:
        for c in json.load(open(a.research))["configs"]:
            research.setdefault((c["indication"], c["tf"], c["trend"]), []).append(c)
    first = p["pre_start"] - a.warmup_days * 86400
    base_sigs = [n for n in core.SIGNALS if ":" not in n]
    groups = [(r, s) for r in STEPS for s in ranges.signals_of(r)] + [("core", s) for s in base_sigs]
    if a.engine_events:
        for s_ in LEGACY:
            core.SIGNALS[s_] = ("engine", None)
        groups += [("engine", s_) for s_ in LEGACY]
    parts = 24
    chunks = [(groups[i::parts], p, research) for i in range(parts)]
    s_shape, e_shape = shapes(p)
    settled, traded, per_signal = np.zeros(s_shape, np.float32), np.zeros(e_shape, np.float32), {}
    r_settled, r_traded = np.zeros((6, s_shape[2], 6)), np.zeros((6, e_shape[2], 6))
    by_sym = np.zeros((len(syms), 2, 2, 4))
    started = time.time()
    core.kernel()
    done = 0
    with Pool(a.jobs, _init, (a.data, syms, first, p["end"], a.engine_events)) as pool:
        for sv, ev, sig, n, rs, rt, bs in pool.imap_unordered(job, chunks):
            by_sym += bs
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
    base = np.full((len(UNITS), nh, 1), BASE_V * len(RULES) * len(FILTERS), np.int32)
    no = np.zeros_like(block)
    specs = {"Base (all trades)": (base, seen[:, :, :1], False, no[:, :, :1]),
             "Auto PF": (choice, seen, False, no),
             "Performing only": (choice, seen, True, no),
             "Performing only + Block auto": (choice, seen, True, block),
             "Performing only + Block always": (choice, seen, True, ~no)}
    for stage, win, floor in GATES:                                   # every variant behind one fixed last-N gate
        r = RULES.index((stage, win, floor))
        fixed = np.broadcast_to(np.arange(len(HOLDS)) * len(RULES) * len(FILTERS) + r * len(FILTERS),
                                (len(UNITS), nh, len(HOLDS))).astype(np.int32)
        specs[f"Gate: last {'/'.join(map(str, win))} PF ≥ {floor:g}"] = (fixed, np.zeros_like(fixed, float), False,
                                                                        np.zeros(fixed.shape, bool))
    by_block, by_hour, hourly_units = [], [], {}
    four4 = lambda x: x.reshape(x.shape[0], nb, 4, 4).sum(axis=2)          # [unit, hour, 4] -> [unit, block, 4]
    for name, (ch, sn, perf, blk) in specs.items():
        got = pick(traded, ch, sn, perf, blk)
        hourly_units[name] = got
        by_block.append(four4(got))
        by_hour.append(got.sum(axis=0))
    signals_out = per_signal
    # every config variant on its own, all trades (no selection)
    by_variant = {name: traded[:, h, :, 0, 0][..., [0, 1, 2, 3]].sum(axis=1).tolist() for h, name in enumerate(HOLDS)}
    # every stage rule and every last-N filter on its own: [unit, rule, filter, (n, gain, loss, wins)], all variants
    by_stage = traded[..., [0, 1, 2, 3]].sum(axis=(1, 2), dtype=np.float64)
    # every lane of the chosen selection on its own, and every stage rule x filter x variant of every step
    by_lane = [pick(traded, choice[:, :, i:i + 1], seen[:, :, i:i + 1], True).sum(axis=1).tolist()
               for i in range(choice.shape[2])]
    by_lane_block = [pick(traded, choice[:, :, i:i + 1], seen[:, :, i:i + 1], True, block[:, :, i:i + 1]).sum(axis=1).tolist()
                     for i in range(choice.shape[2])]
    by_full = traded[..., [0, 1, 2, 3]].sum(axis=2, dtype=np.float64)     # [unit, variant, rule, filter, 4]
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
                    for lanes in LANES:
                        ch, sn, blk = chooser(look, every, mn, score, lanes)
                        got = pick(traded, ch, sn, True)
                        tot, hours = got.sum(axis=(0, 1)), got.sum(axis=0)
                        raised = pick(traded, ch, sn, True, blk).sum(axis=(0, 1))
                        variants.append({"lookbackH": look, "recalcH": every, "minTrades": mn, "score": score, "lanes": lanes,
                                         "trades": int(tot[0]), "pf": float(round(core.pf_of(tot[1], tot[2]), 3)),
                                         "gp": float(tot[1]), "gl": float(tot[2]), "gpBlock": float(raised[1]),
                                         "glBlock": float(raised[2]),
                                         "pfBlock": float(round(core.pf_of(raised[1], raised[2]), 3)),
                                         "hoursUp": int((hours[:, 1] > hours[:, 2]).sum()),
                                         "hours": int((hours[:, 0] > 0).sum())})
    combos = [{"hold": HOLDS[h], "rule": r, "filter": f} for h in range(len(HOLDS)) for r in range(len(RULES))
              for f in range(len(FILTERS))]
    chosen = np.where((choice >= 0) & (seen >= 1.0), choice, -1).transpose(2, 0, 1)   # [lane, unit, hour]
    with open(a.out, "w") as f:
        json.dump({"params": p, "symbols": len(syms), "indications": len(groups), "costPct": a.cost,
                   "slMinPct": a.sl_min, "modes": list(specs), "units": UNITS, "rangeOfUnit": RANGE_OF_UNIT,
                   "rules": RULES, "filters": FILTERS, "holds": HOLDS, "combos": combos, "choice": chosen.tolist(),
                   "byBlock": np.array(by_block).tolist(), "byHour": np.array(by_hour).tolist(), "signals": signals_out,
                   "research": res_modes, "variant": list(variant), "byVariant": by_variant, "byStage": by_stage.tolist(), "byLane": by_lane, "byLaneBlock": by_lane_block, "byFull": np.round(by_full, 5).tolist(),
                   "symbolNames": list(syms), "bySymbol": by_sym.tolist(),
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
