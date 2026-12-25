#!/usr/bin/env python3
"""Checks for strategy_core / core_live: kernel exit rules, no look-ahead, live = simulation, Block."""
from __future__ import annotations

import os
import sys
import tempfile

import numpy as np

os.environ["PULSE_ALL_SIGNALS"] = "1"   # the tests cover every indication, removed ones too
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server", "pulse"))
import strategy_core as core  # noqa: E402
import signal_ranges  # noqa: E402,F401  (registers the ranged signals)
from core_live import CoreConfig, CoreEngine  # noqa: E402

FAILS = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print("OK " if ok else "FAIL", name, detail)
    if not ok:
        FAILS.append(name)


def arr(rows):
    return tuple(np.ascontiguousarray([r[k] for r in rows], dtype=np.float64) for k in range(4))


def walk(n=6000, seed=7):
    rng = np.random.default_rng(seed)
    c = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.0015, n)))
    o = np.concatenate([[100.0], c[:-1]])
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.0007, n)))
    low = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.0007, n)))
    t = 1_700_000_040 // 60 * 60 + np.arange(n) * 60.0
    return np.column_stack([t, o, h, low, c, rng.uniform(1, 10, n)])


def one(rows, d=1, step=1, ratio=2.0, trail=0.0, cost=0.001):
    o, h, low, c = arr(rows)
    ex = core.Exit(step, ratio, trail, hold=100)
    return core.run_exit(o, h, low, c, np.array([0], np.int32), np.array([d], np.int8), ex, cost, 0.0)


# kernel: entry at the next open, TP = cost + step x cost, stop first inside a bar
flat = (100.0, 100.0, 100.0, 100.0)
_e, x, r, why = one([flat, flat, (100, 100.25, 99.9, 100.1)])
check("tp-step1", why[0] == 2 and x[0] == 2 and abs(r[0] - 0.002) < 1e-9, f"{r} {why}")
_e, x, r, why = one([flat, flat, (100, 100.5, 99.0, 100.1)])
check("stop-wins-same-bar", why[0] == 1 and r[0] < 0, f"{r} {why}")
_e, x, r, why = one([flat, flat, (99.0, 99.0, 98.9, 98.9)])
check("gap-fills-at-open", abs(r[0] + 0.01) < 1e-9, f"{r}")
_e, x, r, why = one([flat, flat, (100, 100.15, 99.95, 100.1), (100.14, 100.14, 100.0, 100.05)], trail=0.5)
check("trail-after-arm", why[0] == 3 and x[0] == 3 and abs(r[0] - (100.15 * (1 - 0.00025) / 100 - 1)) < 1e-9, f"{r} {why} {x}")
check("trail-exit-net-positive", all(e[2] - e[3] > 0.0015 for e in (core.Exit(k, 1, t).fracs(0.0015, 0.005)
                                                             for k in (1, 2, 3, 20) for t in (0.3, 0.5, 0.9))))
_e, x, r, why = one([flat, flat, (100, 100.15, 99.95, 100.1)], trail=0.5)
check("trail-not-on-own-high", x[0] == -1, f"{x} {why}")
_e, x, r, why = one([flat, flat, (100, 100.1, 99.7, 99.8)], d=-1)
check("short-tp", why[0] == 2 and r[0] > 0, f"{r} {why}")

# no look-ahead: events on a prefix equal the events of the full series
bars = walk()
bad = []
for sg in core.signal_grid(sigs=list(core.SIGNALS)):
    full_i, full_d = core.signal_events({}, bars, sg.sig, sg.tf, sg.trend)
    for cut in (4000, 5003):
        pre_i, pre_d = core.signal_events({}, bars[:cut], sg.sig, sg.tf, sg.trend)
        want = full_i < cut
        if not (np.array_equal(pre_i, full_i[want]) and np.array_equal(pre_d, full_d[want])):
            bad.append((sg.key, cut))
            break
check("signals-causal", not bad, f"{len(core.signal_grid(sigs=list(core.SIGNALS)))} signals {bad[:4]}")

# live = simulation: signals_now emits exactly the simulated events, minute by minute
with tempfile.TemporaryDirectory() as td:
    eng = CoreEngine(os.path.join(td, "s.json"), log=lambda m: None)
    eng.load({"coreEnabled": True})
    lane = core.Lane(core.Signal("ema-9-21", 5, False), core.Exit(2, 2.0, 0.5))
    idx, dirs = core.signal_events({}, bars, "ema-9-21", 5, False)
    sim = {int(i): int(d) for i, d in zip(idx, dirs) if i >= 4000}
    live = {}
    eng.ingest("T-USDT", bars[:4000], now=bars[3999, 0] + 60)
    eng.lanes = [lane]
    for i in range(4000, 4400):
        now = bars[i, 0] + 61
        eng.ingest("T-USDT", bars[i:i + 1], now=now)
        eng.lanes = [lane]
        for s in eng.signals_now(now):
            live[i] = s["dir"]
        assert not eng.signals_now(now), "a signal is returned once"
    want = {i: d for i, d in sim.items() if i < 4400}
    check("live-equals-sim", live == want and bool(want), f"live={len(live)} sim={len(want)}")
    check("stale-bar-no-signal", not eng.signals_now(bars[4399, 0] + 3600))
    eng.ingest("T-USDT", bars[4400:4401], now=bars[4400, 0] + 10)
    check("open-bar-ignored", eng.last_t("T-USDT") == bars[4399, 0])
    gap = CoreEngine(os.path.join(tempfile.mkdtemp(), "s.json"))
    gap.load({"coreEnabled": True})
    gap.ingest("G-USDT", np.concatenate([bars[:1000], bars[1440:2440]]), now=bars[2440, 0])
    check("history-hole-not-bridged", gap.depth("G-USDT") == 1000 and gap.bars["G-USDT"][0, 0] == bars[1440, 0])
    gap.ingest("G-USDT", bars[900:1500], now=bars[2440, 0])
    check("history-hole-refilled", gap.depth("G-USDT") == 1540)
    lanes = eng.requalify(now=bars[4399, 0] + 60)
    snap = eng.snapshot()
    check("requalify-runs", snap["totalLanes"] == len(core.signal_grid()) * len(CoreConfig().exits()) and snap["settled"] > 0,
          f"lanes={snap['totalLanes']} settled={snap['settled']} seated={len(lanes)}")

# windows: every window must pass; a lane comes back as soon as its windows pass again
b = core.Buckets(1, 48)
gate = core.Gate(windows=(12, 48), min_n=(4, 8), min_pf=(1.2, 1.2), min_t=0.0)
b.add(0, np.arange(0, 36).astype(np.int64), np.full(36, -0.002))
check("gate-rejects-loser", len(core.qualify(b, 36, gate)[0]) == 0)
b.add(0, np.repeat(np.arange(36, 48), 8).astype(np.int64), np.full(96, 0.004))
check("gate-reopens", list(core.qualify(b, 48, gate)[0]) == [0])

# Block: relations are independent, stack up to the cap, and only settled results count
cfg = core.BlockCfg(sources=("symbol", "direction"), ratio=0.5, max_mult=3.0, steps=0, min_level=2, auto_min=10 ** 9)
rel = core.BlockRelations(cfg)
check("block-cold", rel.volume("A", 1, "i", "e")[0] == 1.0)
for _ in range(3):
    rel.record("B", 1, "j", "f", 0.01)
v, lv = rel.volume("A", 1, "i", "e")
check("block-direction-only", set(lv) == {"direction"} and lv["direction"] == 3 and v == 2.5, f"{v} {lv}")
for _ in range(8):
    rel.record("A", 1, "i", "e", 0.01)
v, lv = rel.volume("A", 1, "i", "e")
check("block-cap", v == 3.0 and set(lv) == {"symbol", "direction"}, f"{v} {lv}")
check("block-side-independent", rel.volume("A", -1, "i", "e")[0] == 1.0)
rel2 = core.BlockRelations(cfg)
rel2.restore(rel.dump())
check("block-persist", rel2.volume("A", 1, "i", "e") == (v, lv))
auto = core.BlockRelations(core.BlockCfg(sources=("direction",), auto_min=3, auto_pf=1.1, steps=0))
for _ in range(4):
    auto.record("A", 1, "i", "e", 0.01)
for _ in range(3):
    auto.record("A", 1, "i", "e", -0.02, {"direction": 2})
for _ in range(8):
    auto.record("A", 1, "i", "e", 0.01)
check("block-auto-stops-raising", auto.volume("A", 1, "i", "e")[0] == 1.0, str(auto.volume("A", 1, "i", "e")))

# progressive 1m lanes: only settled results are read, and live picks what the simulation picks
prog = core.Progress(lane_n=(5, 10), sym_n=(3,), min_pf=1.0, max_age_h=48)
exits = core.exit_grid((1, 2), (1,), (0,))
sg = core.Signal("streak-4", 1, False)
series = {s: walk(n=5000, seed=k) for k, s in enumerate(("A-USDT", "B-USDT", "C-USDT"))}
full = core.progress_table([(k, b, {}) for k, b in enumerate(series.values())], sg, exits, 0.0005, 0.005)
ok, _sc = core.progress_gate(full, prog)
gated = {(int(full["sym"][i]), int(full["ex"][i]), full["tin"][i]) for i in np.flatnonzero(ok)}
wrong, seen = 0, 0
times = sorted({t for _s, _e, t in gated if t > series["A-USDT"][3000, 0]})[:25]
for tin in times:
    cut = [(k, b[b[:, 0] < tin], {}) for k, b in enumerate(series.values())]
    tb = core.progress_table(cut, sg, exits, 0.0005, 0.005)
    pend = np.flatnonzero(tb["pending"])
    pend = pend[tb["tin"][pend] == tin]
    pok, _ = core.progress_gate(tb, prog, pend)
    live = {(int(tb["sym"][i]), int(tb["ex"][i]), tin) for i in pend[pok]}
    want = {g for g in gated if g[2] == tin}
    seen += len(want)
    wrong += live != want
check("fast-live-equals-sim", wrong == 0 and seen > 0, f"minutes={len(times)} entries={seen} differing={wrong}")
one_tb = {"ex": np.zeros(3), "sym": np.zeros(3), "tin": np.array([60.0, 120.0, 9000.0]),
          "tout": np.array([600.0, np.inf, np.inf]), "net": np.array([0.01, np.nan, np.nan]),
          "ls": np.zeros(3), "ws": np.zeros(3), "dir": np.ones(3)}
g1 = core.Progress(lane_n=(1,), sym_n=(), min_pf=1.0, max_age_h=2)
check("fast-settled-only-and-age", list(core.progress_gate(one_tb, g1)[0]) == [False, False, False])
g2 = core.Progress(lane_n=(1,), sym_n=(), min_pf=1.0, max_age_h=3)
check("fast-settled-result-opens", list(core.progress_gate(one_tb, g2)[0]) == [False, False, True])

perm = list(enumerate(series.values()))[::-1]           # same data, other load order
rev = core.progress_table([(k, b, {}) for k, b in perm], sg, exits, 0.0005, 0.005)
rok, _ = core.progress_gate(rev, prog)
check("fast-load-order-independent",
      {(int(rev["sym"][i]), int(rev["ex"][i]), rev["tin"][i]) for i in np.flatnonzero(rok)} == gated)

# ── core positions: independent orders, exits never touch each other ──────────
import time as _time
from collections import deque as _deque
from unittest.mock import MagicMock
import pulse_trader as pt
import tempfile

# the desk under test must never touch a running engine's book, trade log or journal
_TMP = tempfile.mkdtemp(prefix="core-test-")
pt.DIR = _TMP
for _n in [n for n in dir(pt) if n.endswith("_PATH") or n == "STOP_ALL"]:
    setattr(pt, _n, os.path.join(_TMP, os.path.basename(str(getattr(pt, _n)))))


class FakeApi:
    def __init__(self):
        self.orders, self.markets, self.cancelled, self.n, self.path_cd = {}, [], [], 0, {}

    def post(self, path, body):
        self.n += 1
        oid = str(1000 + self.n)
        if body["type"] == "MARKET":
            self.markets.append(body)
            return {"code": 0, "data": {"order": {"orderId": oid, "avgPrice": "101"}}}
        self.orders[oid] = {**body, "orderId": oid, "status": "NEW"}
        return {"code": 0, "data": {"order": {"orderId": oid}}}

    def get(self, path, q=None):
        if path.endswith("openOrders"):
            return {"code": 0, "data": {"orders": [o for o in self.orders.values() if o["status"] == "NEW"]}}
        o = self.orders.get(str((q or {}).get("orderId")))
        return {"code": 0, "data": {"order": o}} if o else {"code": 1, "msg": "order not exist"}

    def delete(self, path, q):
        o = self.orders.get(str(q.get("orderId")))
        if not o or o["status"] != "NEW":
            return {"code": 1, "msg": "order not exist"}
        o["status"] = "CANCELED"
        self.cancelled.append(o["orderId"])
        return {"code": 0, "data": {}}


class Desk(pt.Pulse):
    def __init__(self):
        self.api, self.open, self.closed, self.ctrl_skip, self._oo_cache = FakeApi(), {}, _deque(), {}, {}
        self.contracts, self.px, self.seen_fill_cids, self.cooldown = {}, {"T-USDT": 100.0}, set(), {}
        self.position_cost_pct, self.control_orders, self.halted = 0.1, True, False
        self.wins = self.losses = self.consec_loss = self.errors = 0
        self.core = MagicMock()
        self.core.cfg.cost, self.core.cfg.max_per_symbol, self.core.cfg.enabled, self.core.cfg.only = 0.001, 3, True, True
        self.booked = []
        self.core.on_close = lambda *a: self.booked.append(a)

    def __getattr__(self, name):              # everything unrelated to orders and books is inert
        m = MagicMock()
        object.__setattr__(self, name, m)
        return m

    def clamp_ctrl_price(self, pos, kind, price):
        return price


def _pos(desk, lane, qty):
    p = pt.Position(symbol="T-USDT", side="LONG", qty=qty, entry=100.0, opened_at=_time.time(), sl=99.0, tp=101.0,
                    peak=100.0, notional=qty * 100.0, sl_pct=0.01, tp_pct=0.01, client_id=f"Gx-{lane}", ours=True)
    p.core_lane = p.key = lane
    p.key = f"T-USDT#{lane}#LONG"
    p.core_ind, p.core_exit = lane, "x"
    desk.open[p.key] = p
    desk.core_protect(p)
    return p


desk = Desk()
a, b = _pos(desk, "a", 1.0), _pos(desk, "b", 2.0)
orders = desk.api.orders
check("core-orders-per-position",
      len(orders) == 4 and all("closePosition" not in o and float(o["quantity"]) in (1.0, 2.0) for o in orders.values()),
      f"{[(o['type'], o['quantity']) for o in orders.values()]}")
orders[a.tp_oid].update(status="FILLED", avgPrice="101")
a_sl = a.sl_oid
desk._oo_cache.clear()
desk.core_check_fills()
want = 1.0 * 100.0 * (0.01 - 0.001)
check("core-exchange-fill-booked", list(desk.open) == [b.key] and len(desk.closed) == 1
      and abs(desk.closed[0].pnl - want) < 1e-9 and abs(desk.booked[0][4] - (0.01 - 0.001)) < 1e-12,
      f"pnl={desk.closed[0].pnl if desk.closed else None} want={want}")
check("core-other-position-untouched", orders[b.sl_oid]["status"] == orders[b.tp_oid]["status"] == "NEW"
      and desk.api.cancelled == [a_sl] and not desk.api.markets, f"cancelled={desk.api.cancelled}")
desk.close_pos(b, 101.0, "hold")
check("core-market-close-own-quantity", len(desk.api.markets) == 1 and float(desk.api.markets[0]["quantity"]) == 2.0
      and "closePosition" not in desk.api.markets[0] and not desk.open and len(desk.closed) == 2,
      f"{desk.api.markets}")
c = _pos(desk, "c", 1.0)
desk.api.orders[c.sl_oid].update(status="FILLED", avgPrice="99")
desk.close_pos(c, 99.0, "hold")
check("core-close-no-symbol-cooldown", "T-USDT" not in desk.cooldown, f"{desk.cooldown}")
check("core-no-market-after-fill", len(desk.api.markets) == 1 and not desk.open
      and abs(desk.closed[-1].pnl - 100.0 * (-0.01 - 0.001)) < 1e-9, f"markets={len(desk.api.markets)}")
d, e = _pos(desk, "d", 1.0), _pos(desk, "e", 1.0)
_sig = lambda lane, d=1: {"symbol": "T-USDT", "lane": lane, "dir": d}
check("core-slot-per-lane", desk.core_slot(_sig("d")) is None and desk.core_slot(_sig("f")) == "T-USDT#f#LONG"
      and _pos(desk, "f", 1.0) and desk.core_slot(_sig("g")) is None, "")
check("core-slot-short-independent", desk.core_slot(_sig("d", -1)) == "T-USDT#d#SHORT"
      and desk.core_slot(_sig("g", -1)) == "T-USDT#g#SHORT", "")
_o = np.full(60, 100.0); _h = _o + 0.1; _l = _o - 0.1
_ev, _xi, _ret, _w = core.run_exit(_o, _h, _l, _o.copy(), np.array([1, 3, 5, 7], np.int32),
                                   np.array([1, -1, 1, -1], np.int8), core.Exit(20, 2.0, 0.0), 0.001, 0.005)
check("exit-long-short-independent", list(_ev) == [0, 1], f"events taken={list(_ev)}")

desk = Desk()
old = _pos(desk, "old", 1.0)
old.close_position, was = True, (old.sl_oid, old.tp_oid)
desk.core_check_fills()
check("core-old-controls-replaced", not old.close_position and desk.api.cancelled == list(was)
      and old.sl_oid not in was and old.tp_oid not in was and old.controls_ok and not desk.api.markets, f"{desk.api.cancelled}")

desk = Desk()
kept = _pos(desk, "kept", 1.0)
desk.api.post("x", {"type": "STOP_MARKET", "symbol": "T-USDT", "clientOrderID": pt.TAG.lower() + "u1"})
desk.api.post("x", {"type": "STOP_MARKET", "symbol": "T-USDT", "clientOrderID": "someone-else"})
desk.core_sweep_orphans()
first = list(desk.api.cancelled)
desk._oo_cache.clear()
desk.core_sweep_orphans()
check("core-orphans-own-only-second-look", not first and desk.api.cancelled == ["1003"]
      and desk.api.orders["1004"]["status"] == "NEW" and desk.api.orders[kept.sl_oid]["status"] == "NEW", f"{desk.api.cancelled}")

desk = Desk()
filled, unknown = _pos(desk, "g1", 1.0), _pos(desk, "g2", 1.0)
desk.api.orders[filled.tp_oid].update(status="FILLED", avgPrice="101")
desk.book_gone(filled)
desk.book_gone(unknown)                                   # no fill to be found: booked at the mark (100)
check("core-gone-position-is-booked", not desk.open and [c.reason for c in desk.closed][-2:] == ["tp", "exchange-closed"]
      and abs(desk.closed[-1].pnl - 100.0 * -0.001) < 1e-9 and not desk.api.markets, f"{[(c.reason, c.pnl) for c in desk.closed]}")

# ── stage gates against a naive recount ───────────────────────────────────────
_rs = np.random.default_rng(11)
_n = 1500
_tin = _rs.permutation(_n * 3)[:_n].astype(float)
_tout = _tin + _rs.permutation(_n) + _rs.permutation(_n) / (2 * _n) + 0.25   # distinct settle times
assert len(set(_tout)) == _n
_tout[_rs.random(_n) < 0.05] = np.inf                     # still open
_net = np.where(np.isfinite(_tout), _rs.normal(0, 0.01, _n), np.nan)
_grp = _rs.integers(0, 5, _n)


def _naive(source, windows):
    out = np.full(_n, -1.0)
    for i in range(_n):
        past = np.flatnonzero((_grp == _grp[i]) & source & (_tout <= _tin[i]))
        past = past[np.argsort(_tout[past])]
        vals = []
        for w in windows:
            if len(past) < w:
                break
            v = _net[past[-w:]]
            loss = -v[v < 0].sum()
            vals.append(v[v > 0].sum() / loss if loss else 99.0)
        if len(vals) == len(windows):
            out[i] = min(vals)
    return out


_gate = core.LastN(_tin, _tout, _net, _grp)
_all = np.ones(_n, bool)
_main = _gate.pf(None, (10, 25))
_admit = _main >= 1.12
for _name, _got, _want in (("main", _main, _naive(_all, (10, 25))),
                           ("real", _gate.pf(_admit, (10,)), _naive(_admit, (10,)))):
    check(f"stage-gate-{_name}", bool((np.abs(np.minimum(_got, 99) - np.minimum(_want, 99)) < 1e-6).all()),
          f"differing={int((np.abs(np.minimum(_got, 99) - np.minimum(_want, 99)) >= 1e-6).sum())}")

print(f"core-test {'FAIL ' + str(FAILS) if FAILS else 'all passed'}")
raise SystemExit(1 if FAILS else 0)
