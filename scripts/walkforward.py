#!/usr/bin/env python3
"""Causal walk-forward trade simulation on recorded 1m bars (strategy_core lanes).

Every rebalance step the lanes are re-qualified from results that SETTLED before that
moment, then only the next step is traded. Nothing is scored on data it was chosen on.

  python3 scripts/walkforward.py fetch   DATA_DIR --symbols 80 --days 28
  python3 scripts/walkforward.py run     DATA_DIR --symbols 80 --out report.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import Pool
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server", "pulse"))
import strategy_core as core  # noqa: E402
from core_live import CoreConfig  # noqa: E402

API = "https://open-api.bingx.com"


def _get(url: str) -> Any:
    for k in range(6):
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                body = json.loads(r.read())
            if body.get("code") == 0:
                return body.get("data")
        except Exception:
            pass
        time.sleep(1 + 2 * k)
    return None


def fetch(data_dir: str, n_symbols: int, days: int) -> None:
    os.makedirs(data_dir, exist_ok=True)
    listed = {c["symbol"] for c in _get(API + "/openApi/swap/v2/quote/contracts")
              if c.get("symbol", "").endswith("-USDT") and str(c.get("status")) == "1"}
    tickers = _get(API + "/openApi/swap/v2/quote/ticker")
    rows = [t for t in tickers if t["symbol"] in listed and not re.match(r"^(NC|USDC|FDUSD|TUSD|DAI|EUR)", t["symbol"])]
    rows.sort(key=lambda t: -float(t.get("quoteVolume") or 0))
    syms = [t["symbol"] for t in rows[:n_symbols]]
    now = int(time.time() // 60 * 60) * 1000
    start = now - days * 86_400_000

    def one(sym: str) -> None:
        fn = os.path.join(data_dir, sym + ".npy")
        if os.path.exists(fn):
            return
        got: Dict[int, Tuple[float, ...]] = {}
        end = now
        while end > start:
            data = _get(f"{API}/openApi/swap/v3/quote/klines?symbol={sym}&interval=1m&limit=1440&endTime={end}")
            if not data:
                break
            for r in data:
                got[int(r["time"])] = (int(r["time"]) / 1000, float(r["open"]), float(r["high"]),
                                       float(r["low"]), float(r["close"]), float(r["volume"]))
            first = min(int(r["time"]) for r in data)
            if first >= end:
                break
            end = first - 1
            time.sleep(0.25)
        arr = np.array([got[k] for k in sorted(got) if start <= k < now], dtype=np.float64)
        if len(arr):
            np.save(fn, arr)

    with ThreadPoolExecutor(5) as ex:
        list(ex.map(one, syms))
    with open(os.path.join(data_dir, "universe.json"), "w") as f:
        json.dump(syms, f)


# ── simulation ────────────────────────────────────────────────────────────────

class Cfg:
    """Grid and costs. Defaults come from core_live.CoreConfig, so the simulation runs the live settings."""

    def __init__(self, a: argparse.Namespace):
        ov: Dict[str, Any] = {}
        if a.overlay:
            with open(a.overlay) as f:
                ov = json.load(f)
        for key, val in (("positionCostPct", a.cost), ("coreSlMinPct", a.sl_min), ("coreTfs", a.tfs),
                         ("coreSteps", a.steps), ("coreSlRatios", a.ratios), ("coreTrails", a.trails),
                         ("coreSignals", a.sigs), ("coreMaxOpen", a.max_open)):
            if val not in (None, ""):
                ov[key] = val
        live = CoreConfig(ov)
        self.data = a.data
        self.live = live
        self.cost, self.sl_min = live.cost, live.sl_min
        self.tfs, self.steps, self.ratios, self.trails = live.tfs, live.steps, live.ratios, live.trails
        self.signals = live.signals()
        self.exits = live.exits()
        self.t0 = 0.0
        self.hours = 0


def load(data_dir: str, sym: str) -> np.ndarray:
    return np.load(os.path.join(data_dir, sym + ".npy"))


def symbols_of(data_dir: str, n: int) -> List[str]:
    uni = os.path.join(data_dir, "universe.json")
    if os.path.exists(uni):
        with open(uni) as f:
            names = json.load(f)
    else:
        names = sorted(x[:-4] for x in os.listdir(data_dir) if x.endswith(".npy"))
    names = [s for s in names if os.path.exists(os.path.join(data_dir, s + ".npy"))]
    out = [s for s in names if len(load(data_dir, s)) >= 5000]
    return out[:n]


def lane_trades(cfg: Cfg, bars: np.ndarray, cache: Dict, si: int, exits: Sequence[int]):
    """Yield (exit_no, entry_1m, exit_1m, net, direction) for one signal on one symbol."""
    sg = cfg.signals[si]
    idx, dirs = core.signal_events(cache, bars, sg.sig, sg.tf, sg.trend)
    o, h, l, c = (np.ascontiguousarray(bars[:, k]) for k in (core.O, core.H, core.L, core.C))
    for ei in exits:
        ev, xi, ret, _why = core.run_exit(o, h, l, c, idx, dirs, cfg.exits[ei], cfg.cost, cfg.sl_min)
        done = xi >= 0
        ev, xi, ret = ev[done], xi[done], ret[done]
        yield ei, idx[ev] + 1, xi, ret - cfg.cost, dirs[ev]


def bucket_worker(job: Tuple[Cfg, List[str]]) -> core.Buckets:
    cfg, syms = job
    ne = len(cfg.exits)
    b = core.Buckets(len(cfg.signals) * ne, cfg.hours)
    for sym in syms:
        bars = load(cfg.data, sym)
        hour_of = ((bars[:, core.T] - cfg.t0) // 3600).astype(np.int64)
        cache: Dict = {}
        for si in range(len(cfg.signals)):
            for ei, _a, xi, net, _d in lane_trades(cfg, bars, cache, si, range(ne)):
                b.add(si * ne + ei, hour_of[xi], net)
    return b


def trade_worker(job: Tuple[Cfg, str, Dict[int, List[int]]]) -> List[Tuple[int, str, float, float, float, int]]:
    cfg, sym, want = job
    bars = load(cfg.data, sym)
    t = bars[:, core.T]
    ne = len(cfg.exits)
    cache: Dict = {}
    out = []
    for si, exits in want.items():
        for ei, a, xi, net, d in lane_trades(cfg, bars, cache, si, exits):
            for k in range(len(a)):
                out.append((si * ne + ei, sym, float(t[a[k]]), float(t[xi[k]]) + 60.0, float(net[k]), int(d[k])))
    return out


def stats(trades: Sequence[Tuple], t_from: float, t_to: float, key: int = 4) -> Dict[str, Any]:
    """trades rows: (lane, sym, entry_t, exit_t, net, dir[, volume])."""
    vol = [r[6] if len(r) > 6 else 1.0 for r in trades]
    net = np.array([r[4] * v for r, v in zip(trades, vol)])
    hours = int((t_to - t_from) // 3600)
    hourly = np.zeros(max(1, hours))
    cnt = np.zeros(max(1, hours))
    for r, x in zip(trades, net):
        h = min(hours - 1, max(0, int((r[3] - t_from) // 3600)))
        hourly[h] += x
        cnt[h] += 1
    eq = np.cumsum(net[np.argsort([r[3] for r in trades], kind="stable")]) if len(net) else np.zeros(1)
    dd = float(np.max(np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:] - eq)) if len(net) else 0.0
    gp = float(net[net > 0].sum())
    gl = float(-net[net < 0].sum())
    days = np.add.reduceat(hourly, np.arange(0, len(hourly), 24))
    return {
        "trades": len(trades),
        "perHour": round(len(trades) / max(1, hours), 1),
        "pf": round(core.pf_of(gp, gl), 3),
        "winRate": round(float((net > 0).mean()) * 100, 1) if len(net) else 0.0,
        "netPct": round(float(net.sum()) * 100, 2),
        "avgNetPct": round(float(net.mean()) * 100, 4) if len(net) else 0.0,
        "maxDrawdownPct": round(dd * 100, 2),
        "hours": hours,
        "greenHours": int(((hourly > 0) & (cnt > 0)).sum()),
        "redHours": int(((hourly < 0) & (cnt > 0)).sum()),
        "idleHours": int((cnt == 0).sum()),
        "worstHourPct": round(float(hourly.min()) * 100, 2),
        "greenDays": int((days > 0).sum()),
        "days": len(days),
    }


class Sim:
    """Buckets once, then any number of walk-forward portfolio runs over them."""

    def __init__(self, cfg: Cfg, symbols: List[str], jobs: int = 4):
        self.cfg, self.symbols, self.jobs = cfg, symbols, jobs
        firsts, lasts = [], []
        for s in symbols:
            b = load(cfg.data, s)
            firsts.append(b[0, core.T])
            lasts.append(b[-1, core.T])
        cfg.t0 = float(min(firsts) // 3600 * 3600)
        cfg.hours = int((max(lasts) - cfg.t0) // 3600) + 1
        chunks = [symbols[i::jobs * 2] for i in range(jobs * 2)]
        with Pool(jobs) as pool:
            total: Optional[core.Buckets] = None
            for b in pool.imap_unordered(bucket_worker, [(cfg, ch) for ch in chunks if ch]):
                if total is None:
                    total = b
                else:
                    total.merge(b)
        assert total is not None
        self.buckets = total
        self.cache: Dict[Tuple[int, str], List] = {}

    def trades_for(self, lanes: Sequence[int]) -> Dict[int, List]:
        ne = len(self.cfg.exits)
        need = [li for li in lanes if (li, "") not in self.cache]
        if need:
            want: Dict[int, List[int]] = {}
            for li in need:
                want.setdefault(li // ne, []).append(li % ne)
            for li in need:
                self.cache[(li, "")] = []
            with Pool(self.jobs) as pool:
                for rows in pool.imap_unordered(trade_worker, [(self.cfg, s, want) for s in self.symbols], chunksize=2):
                    for r in rows:
                        self.cache[(r[0], "")].append(r)
        return {li: self.cache[(li, "")] for li in lanes}

    def _portfolio(self, cands, max_open, per_symbol_side, guard_h, guard_pf, guard_min, block):
        """Chronological fills. The guard and Block read only results settled before the entry.

        guard: every candidate is followed on paper; real entries happen only while the paper
        book's own last guard_h hours hold PF >= guard_pf. Paper continues while flat, so the
        guard re-opens by itself."""
        import heapq
        ne = len(self.cfg.exits) if block else 0
        open_until: Dict[Tuple[str, int], float] = {}
        paper_until: Dict[Tuple[str, int], float] = {}
        pending: List[Tuple[float, int, Tuple, bool, Dict]] = []
        paper: List[Tuple[float, float]] = []
        rel = core.BlockRelations(block) if block else None
        live: List[float] = []
        taken: List[Tuple] = []
        seq = 0
        head = 0
        for t_in, _rank, r in cands:
            while pending and pending[0][0] <= t_in:
                _x, _s, row, was_taken, levels = heapq.heappop(pending)
                paper.append((row[3], row[4]))
                if rel is not None and was_taken:
                    sg = self.cfg.signals[row[0] // ne]
                    rel.record(row[1], row[5], sg.key, self.cfg.exits[row[0] % ne].key, row[4], levels)
            key = (r[1], r[5] if per_symbol_side else 0)
            if paper_until.get(key, 0) > t_in:
                continue
            paper_until[key] = r[3]
            allowed = open_until.get(key, 0) <= t_in
            if allowed and guard_h:
                while head < len(paper) and paper[head][0] < t_in - guard_h * 3600:
                    head += 1
                window = paper[head:]
                gp = sum(x for _, x in window if x > 0)
                gl = -sum(x for _, x in window if x < 0)
                allowed = len(window) >= guard_min and core.pf_of(gp, gl) >= guard_pf
            if allowed and max_open:
                live = [x for x in live if x > t_in]
                allowed = len(live) < max_open
            levels: Dict = {}
            if allowed:
                live.append(r[3])
                open_until[key] = r[3]
                if rel is not None:
                    sg = self.cfg.signals[r[0] // ne]
                    vol, levels = rel.volume(r[1], r[5], sg.key, self.cfg.exits[r[0] % ne].key)
                    taken.append(r + (vol,))
                else:
                    taken.append(r)
            seq += 1
            heapq.heappush(pending, (r[3], seq, r, allowed, levels))
        return taken

    def run(self, gate: core.Gate, step_h: int = 4, warmup_h: int = 168, max_open: int = 0,
            per_symbol_side: bool = False, start_h: Optional[int] = None, end_h: Optional[int] = None,
            mask: Optional[np.ndarray] = None, guard_h: int = 0, guard_pf: float = 1.0,
            guard_min: int = 30, block: Optional[core.BlockCfg] = None) -> Dict[str, Any]:
        cfg = self.cfg
        ne = len(cfg.exits)
        start = warmup_h if start_h is None else start_h
        end = cfg.hours if end_h is None else end_h
        plan: List[Tuple[int, List[int]]] = []
        for h in range(start, end, step_h):
            order, _ = core.qualify(self.buckets, h, gate)
            if mask is not None:
                order = order[mask[order]]
            plan.append((h, core.pick_lanes(order, ne, gate)))
        union = sorted({li for _, lanes in plan for li in lanes})
        by_lane = self.trades_for(union)
        cands: List[Tuple[float, int, Tuple]] = []
        for h, lanes in plan:
            a, b = cfg.t0 + h * 3600, cfg.t0 + min(end, h + step_h) * 3600
            for rank, li in enumerate(lanes):
                for r in by_lane[li]:
                    if a <= r[2] < b:
                        cands.append((r[2], rank, r))
        cands.sort(key=lambda x: (x[0], x[1], x[2][1]))
        taken = self._portfolio(cands, max_open, per_symbol_side, guard_h, guard_pf, guard_min, block)
        return {
            "plan": plan,
            "trades": taken,
            "stats": stats(taken, cfg.t0 + start * 3600, cfg.t0 + end * 3600),
            "lanesUsed": len(union),
            "idleSteps": sum(1 for _, lanes in plan if not lanes),
        }


def fast_worker(job: Tuple[Cfg, List[str], int]) -> Tuple[List[Tuple], int, float, float]:
    """One 1m signal over all symbols: the best gated candidate per (symbol, minute)."""
    cfg, symbols, si = job
    live = cfg.live
    items = [(i, load(cfg.data, s), {}) for i, s in enumerate(symbols)]
    tb = core.progress_table(items, live.fast_signals[si], live.fast_exits, cfg.cost, cfg.sl_min)
    if not len(tb["ex"]):
        return [], 0, 0.0, 0.0
    rows = np.flatnonzero(~tb["pending"].astype(bool))
    done = tb["net"][rows][np.isfinite(tb["tout"][rows])]
    ok, score = core.progress_gate(tb, live.progress, rows)
    ok &= np.isfinite(tb["tout"][rows])
    out = [(float(tb["tin"][r]), -float(sc), (si * len(live.fast_exits) + int(tb["ex"][r]), symbols[int(tb["sym"][r])],
            float(tb["tin"][r]), float(tb["tout"][r]), float(tb["net"][r]), int(tb["dir"][r])))
           for r, sc in zip(rows[ok], score[ok])]
    return out, len(done), float(done[done > 0].sum()), float(-done[done < 0].sum())


def fast_run(cfg: Cfg, symbols: List[str], jobs: int = 4, warmup_h: int = 48) -> Dict[str, Any]:
    """Progressive 1m lanes over the whole history, filled chronologically like the live engine."""
    best: Dict[Tuple[float, str], Tuple] = {}
    settled, gp, gl = 0, 0.0, 0.0
    with Pool(jobs) as pool:
        for out, n, g, l in pool.imap(fast_worker, [(cfg, symbols, i) for i in range(len(cfg.live.fast_signals))]):
            settled, gp, gl = settled + n, gp + g, gl + l
            for c in out:
                key = (c[0], c[2][1])
                if key not in best or c[1] < best[key][1]:
                    best[key] = c
    t0 = float(min(load(cfg.data, s)[0, core.T] for s in symbols) // 3600 * 3600)
    t1 = float(max(load(cfg.data, s)[-1, core.T] for s in symbols))
    start = t0 + warmup_h * 3600
    cands = sorted((c for c in best.values() if c[0] >= start), key=lambda c: (c[0], c[1], c[2][1]))
    taken = Sim._portfolio(None, cands, cfg.live.max_open, False, 0, 1.0, 30, None)
    weeks = [stats([r for r in taken if a <= r[2] < a + 604800], a, min(t1, a + 604800))
             for a in np.arange(start, t1 - 86400, 604800)]
    return {"lanes": len(cfg.live.fast_signals) * len(cfg.live.fast_exits), "settled": settled,
            "allLanesPf": round(core.pf_of(gp, gl), 3), "gated": len(best),
            "stats": stats(taken, start, t1), "weeks": weeks, "trades": taken}


def lane_name(cfg: Cfg, li: int) -> str:
    ne = len(cfg.exits)
    return f"{cfg.signals[li // ne].key}|{cfg.exits[li % ne].key}"


def base_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=("fetch", "run"))
    p.add_argument("data")
    p.add_argument("--symbols", type=int, default=80)
    p.add_argument("--days", type=int, default=28)
    p.add_argument("--overlay", default="", help="overlay JSON whose core* keys to simulate")
    p.add_argument("--cost", type=float, help="round-trip cost, percent")
    p.add_argument("--sl-min", type=float, help="minimum stop distance, percent")
    p.add_argument("--tfs", default="")
    p.add_argument("--steps", default="")
    p.add_argument("--ratios", default="")
    p.add_argument("--trails", default="")
    p.add_argument("--sigs", default="")
    p.add_argument("--max-open", type=int)
    p.add_argument("--fast", action="store_true", help="progressive 1m lanes (coreFast* keys)")
    p.add_argument("--step-hours", type=int, default=1)
    p.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    p.add_argument("--out", default="")
    return p


def main() -> None:
    a = base_parser().parse_args()
    if a.cmd == "fetch":
        fetch(a.data, a.symbols, a.days)
        return
    cfg = Cfg(a)
    live = cfg.live
    syms = symbols_of(a.data, a.symbols)
    t = time.time()
    if a.fast:
        res = fast_run(cfg, syms, a.jobs)
        res.pop("trades")
        print(f"{len(syms)} symbols, {res['lanes']} 1m lanes, {time.time() - t:.0f}s")
        print(json.dumps(res))
        if a.out:
            with open(a.out, "w") as f:
                json.dump({"symbols": syms, **res}, f, indent=1)
        return
    sim = Sim(cfg, syms, a.jobs)
    print(f"{len(syms)} symbols, {cfg.hours} h, {len(cfg.signals) * len(cfg.exits)} lanes, buckets {time.time() - t:.0f}s")
    warm = max(live.gate.windows)
    res = sim.run(live.gate, step_h=a.step_hours, warmup_h=warm, max_open=live.max_open,
                  block=live.block if live.block.enabled else None)
    print(json.dumps(res["stats"]))
    if a.out:
        with open(a.out, "w") as f:
            json.dump({"symbols": syms, "stats": res["stats"],
                       "lastLanes": [lane_name(cfg, li) for li in res["plan"][-1][1]]}, f, indent=1)


if __name__ == "__main__":
    main()
