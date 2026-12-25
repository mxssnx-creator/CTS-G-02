#!/usr/bin/env python3
"""Live side of strategy_core: history, continuous lane evaluation and entry signals.

No lane state is carried between evaluations: every pass recomputes all lanes from the
bar history, so a lane can never stay switched off by its own past (only by its current
windows). The same kernel, costs, windows and seat caps as scripts/walkforward.py.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

import strategy_core as core

DAY_MIN = 1440
MAX_GAP_S = 900  # a longer silence than this is a hole in the history, not a quiet market


def _nums(raw: Any, fallback: Sequence[float], cast: Callable = float) -> List:
    if isinstance(raw, str):
        raw = [x for x in raw.replace("[", "").replace("]", "").split(",") if x.strip()]
    try:
        out = [cast(x) for x in raw]
    except Exception:
        out = []
    return out or list(fallback)


def _num(ov: Dict[str, Any], key: str, fallback: float, lo: float, hi: float) -> float:
    try:
        v = float(ov.get(key, fallback))
    except Exception:
        v = fallback
    if v != v:
        v = fallback
    return max(lo, min(hi, v))


class CoreConfig:
    """Overlay keys, all prefixed `core`. Defaults are what the walk-forward study used."""

    def __init__(self, ov: Optional[Dict[str, Any]] = None):
        ov = ov or {}
        self.enabled = bool(ov.get("coreEnabled", False))
        self.only = bool(ov.get("coreOnly", True))                 # legacy entry paths off while the core runs
        self.cost = _num(ov, "positionCostPct", 0.1, 0.01, 1.0) / 100.0
        self.sl_min = _num(ov, "coreSlMinPct", 0.5, 0.1, 5.0) / 100.0
        self.tfs = [t for t in _nums(ov.get("coreTfs"), core.TIMEFRAMES, int) if t in core.TIMEFRAMES] or list(core.TIMEFRAMES)
        sigs = ov.get("coreSignals") or []
        if isinstance(sigs, str):
            sigs = [x.strip() for x in sigs.split(",") if x.strip()]
        self.sigs = [s for s in sigs if s in core.SIGNALS] or list(core.DEFAULT_SIGNALS)
        self.trends = (False, True) if ov.get("coreTrendVariants", True) else (False,)
        self.steps = sorted({max(1, min(40, x)) for x in _nums(ov.get("coreSteps"), (1, 2, 3, 4, 6, 9, 14, 20), int)})
        self.ratios = sorted({max(0.25, min(4.0, x)) for x in _nums(ov.get("coreSlRatios"), (1, 2, 3))})
        self.trails = sorted({max(0.0, min(0.9, x)) for x in _nums(ov.get("coreTrails"), (0, 0.5))})
        windows = [max(2, min(336, x)) for x in _nums(ov.get("coreWindowsH"), (72, 168), int)][:4]
        pick = lambda key, d, cast: (_nums(ov.get(key), d, cast) + [_nums(ov.get(key), d, cast)[-1]] * 4)[:len(windows)]
        self.gate = core.Gate(
            windows=tuple(windows),
            min_n=tuple(pick("coreWindowMinTrades", (30, 80), int)),
            min_pf=tuple(max(1.0, x) for x in pick("coreWindowMinPf", (1.2, 1.15), float)),
            min_t=_num(ov, "coreMinT", 2.0, 0.0, 6.0),
            top=int(_num(ov, "coreTopLanes", 12, 1, 100)),
            per_signal=int(_num(ov, "coreLanesPerSignal", 2, 1, 10)),
        )
        self.history_min = int(max(max(windows) / 24.0 + 1, _num(ov, "coreHistoryDays", 10, 3, 21)) * DAY_MIN)
        self.requalify_s = _num(ov, "coreRequalifyMin", 60, 10, 720) * 60.0
        self.max_open = int(_num(ov, "coreMaxOpen", 20, 1, 200))
        self.fast_max_open = int(_num(ov, "coreFastMaxOpen", 20, 1, 200))
        self.max_per_symbol = int(_num(ov, "coreMaxPerSymbol", 4, 1, 50))
        self.max_signal_age = _num(ov, "coreMaxSignalAgeS", 90, 10, 600)
        self.block = core.BlockCfg(
            enabled=bool(ov.get("coreBlockEnabled", False)),
            sources=tuple(x for x in (ov.get("coreBlockSources") or ("overall", "symbol", "direction", "indication"))
                          if x in core.BLOCK_SOURCES),
            max_n=int(_num(ov, "coreBlockCount", 8, 1, 12)),
            min_level=int(_num(ov, "coreBlockMinLevel", 2, 1, 12)),
            ratio=_num(ov, "coreBlockRatio", 0.5, 0.05, 3.0),
            max_mult=_num(ov, "coreBlockMaxMult", 3.0, 1.0, 8.0),
            steps=int(_num(ov, "coreBlockSteps", 7, 0, 16)),
            auto_n=int(_num(ov, "coreBlockAutoN", 30, 5, 200)),
            auto_min=int(_num(ov, "coreBlockAutoMin", 15, 1, 200)),
            auto_pf=_num(ov, "coreBlockAutoPf", 1.1, 0.0, 5.0),
        )
        # progressive 1m lanes: shortest targets, re-judged after every settled result
        self.fast = bool(ov.get("coreFastEnabled", False))
        self.fast_signals = core.signal_grid((1,), self.sigs, self.trends)
        steps = sorted({max(1, min(10, x)) for x in _nums(ov.get("coreFastSteps"), (1, 2, 3, 4), int)})
        self.fast_exits = core.exit_grid(steps, sorted({max(0.25, min(4.0, x)) for x in _nums(ov.get("coreFastSlRatios"), (1, 2, 3))}),
                                         sorted({max(0.0, min(0.9, x)) for x in _nums(ov.get("coreFastTrails"), (0, 0.5))}))
        ns = lambda key, d: tuple(sorted({int(max(0, min(200, x))) for x in _nums(ov.get(key), d, int)} - {0}))
        sit = str(ov.get("coreFastSituation") or "any")
        self.progress = core.Progress(
            lane_n=ns("coreFastLaneN", (10, 50)), sym_n=ns("coreFastSymbolN", (5,)),
            min_pf=_num(ov, "coreFastMinPf", 1.2, 1.0, 5.0),
            situation=sit if sit in core.SITUATIONS else "any",
            max_age_h=int(_num(ov, "coreFastHistoryH", 48, 12, 168)),
        )

    def signals(self) -> List[core.Signal]:
        return core.signal_grid(self.tfs, self.sigs, self.trends)

    def exits(self) -> List[core.Exit]:
        return core.exit_grid(self.steps, self.ratios, self.trails)


class CoreEngine:
    def __init__(self, state_path: str, log: Callable[[str], None] = print):
        self.path = state_path
        self.log = log
        self.cfg = CoreConfig()
        self.bars: Dict[str, np.ndarray] = {}
        self.lanes: List[core.Lane] = []
        self.lane_stats: List[Dict[str, Any]] = []
        self.last_requalify = 0.0
        self.requalify_ms = 0.0
        self.evaluated = 0
        self.total_lanes = 0
        self.qualified = 0
        self.settled = 0
        self.error = ""
        self.relations = core.BlockRelations(self.cfg.block)
        self.emitted: Dict[Tuple[str, str], float] = {}
        self._lock = threading.RLock()
        self._sig_key: Tuple = ()
        self._fast_key: Tuple = ()
        self.fast_stats: Dict[str, Any] = {}
        self._fast_bar = 0.0
        self._load_state()

    # ── config and state ──────────────────────────────────────────────────

    def load(self, ov: Dict[str, Any]) -> None:
        cfg = CoreConfig(ov)
        key = (tuple(cfg.tfs), tuple(cfg.sigs), cfg.trends, tuple(cfg.steps), tuple(cfg.ratios), tuple(cfg.trails),
               cfg.gate, cfg.cost, cfg.sl_min, cfg.enabled)
        fast_key = (cfg.fast, tuple(cfg.fast_exits), cfg.progress)
        with self._lock:
            self.cfg = cfg
            self.relations.cfg = cfg.block
            if key != self._sig_key:
                self._sig_key = key
                self.lanes, self.lane_stats = [], []
                self.last_requalify = 0.0
            if fast_key != self._fast_key:
                self._fast_key = fast_key
                self.fast_stats = {}

    def _load_state(self) -> None:
        try:
            with open(self.path) as f:
                self.relations.restore(json.load(f).get("block") or {})
        except FileNotFoundError:
            pass
        except Exception as exc:
            self.log(f"core state unreadable: {exc}")

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with self._lock:
            blob = {"block": self.relations.dump()}
        with open(tmp, "w") as f:
            json.dump(blob, f)
        os.replace(tmp, self.path)

    # ── history ───────────────────────────────────────────────────────────

    def ingest(self, symbol: str, rows: Sequence[Sequence[float]], now: Optional[float] = None) -> int:
        """Merge [t_seconds, o, h, l, c, v] rows of CLOSED minutes (newer value wins)."""
        if len(rows) == 0:
            return 0
        now = time.time() if now is None else now
        new = np.asarray(rows, dtype=np.float64)
        new = new[(new[:, core.T] + 60.0 <= now + 1e-6) & (new[:, core.C] > 0) & (new[:, core.O] > 0)]
        if len(new) == 0:
            return 0
        with self._lock:
            old = self.bars.get(symbol)
            merged = new if old is None else np.concatenate([old, new])
            order = np.argsort(merged[:, core.T], kind="stable")
            merged = merged[order]
            keep = np.append(merged[1:, core.T] != merged[:-1, core.T], True)
            merged = merged[keep][-self.cfg.history_min:]
            # never compute across a hole: keep the unbroken run up to now, so a gap shows up
            # as missing depth (and is fetched again) instead of as wrong indicators and fills
            holes = np.flatnonzero(np.diff(merged[:, core.T]) > MAX_GAP_S)
            if len(holes):
                merged = merged[holes[-1] + 1:]
            added = len(merged) - (0 if old is None else len(old))
            self.bars[symbol] = np.ascontiguousarray(merged)
        return added

    def depth(self, symbol: str) -> int:
        b = self.bars.get(symbol)
        return 0 if b is None else len(b)

    def last_t(self, symbol: str) -> float:
        b = self.bars.get(symbol)
        return 0.0 if b is None or not len(b) else float(b[-1, core.T])

    def keep(self, symbols: Sequence[str]) -> None:
        want = set(symbols)
        with self._lock:
            for s in [s for s in self.bars if s not in want]:
                del self.bars[s]

    # ── evaluation ────────────────────────────────────────────────────────

    def due(self, now: Optional[float] = None) -> bool:
        return self.cfg.enabled and (now or time.time()) - self.last_requalify >= self.cfg.requalify_s

    def requalify(self, now: Optional[float] = None, on_step: Optional[Callable[[], None]] = None) -> List[core.Lane]:
        """Recompute every lane from history and seat the ones whose windows all pass now."""
        t0 = time.time()
        now = t0 if now is None else now
        cfg = self.cfg
        signals, exits = cfg.signals(), cfg.exits()
        ne = len(exits)
        hours = max(cfg.gate.windows)
        origin = (now // 3600 - hours + 1) * 3600          # the current hour is the last bucket
        buckets = core.Buckets(len(signals) * ne, hours)
        with self._lock:
            items = [(s, b) for s, b in self.bars.items() if len(b) >= 2 * DAY_MIN]
        for sym, bars in items:
            o, h, l, c = (np.ascontiguousarray(bars[:, k]) for k in (core.O, core.H, core.L, core.C))
            hour_of = ((bars[:, core.T] - origin) // 3600).astype(np.int64)
            cache: Dict = {}
            for si, sg in enumerate(signals):
                idx, dirs = core.signal_events(cache, bars, sg.sig, sg.tf, sg.trend)
                for ei, ex in enumerate(exits):
                    _ev, xi, ret, _why = core.run_exit(o, h, l, c, idx, dirs, ex, cfg.cost, cfg.sl_min)
                    done = xi >= 0
                    buckets.add(si * ne + ei, hour_of[xi[done]], ret[done] - cfg.cost)
                if on_step:
                    on_step()
        order, tstat = core.qualify(buckets, hours, cfg.gate)
        seats = core.pick_lanes(order, ne, cfg.gate)
        lanes = [core.Lane(signals[li // ne], exits[li % ne]) for li in seats]
        rows = []
        for li, lane in zip(seats, lanes):
            windows = []
            for w in cfg.gate.windows:
                gp, gl = float(buckets.gp[li, -w:].sum()), float(buckets.gl[li, -w:].sum())
                n = int(buckets.n[li, -w:].sum())
                windows.append({"hours": w, "n": n, "pf": round(core.pf_of(gp, gl), 3),
                                "netPct": round((gp - gl) * 100, 2)})
            tp, sl, arm, give, hold = lane.exit.fracs(cfg.cost, cfg.sl_min)
            rows.append({"lane": lane.key, "family": lane.signal.family, "t": round(float(tstat[li]), 2),
                         "tpPct": round(tp * 100, 3), "slPct": round(sl * 100, 3), "trailArmPct": round(arm * 100, 3),
                         "trailGivePct": round(give * 100, 3), "holdMin": hold, "windows": windows})
        with self._lock:
            self.lanes, self.lane_stats = lanes, rows
            self.total_lanes = len(signals) * ne
            self.evaluated = len(items)
            self.qualified = int(len(order))
            self.settled = int(buckets.n.sum())
            self.last_requalify = now
            self.requalify_ms = (time.time() - t0) * 1000.0
        self.log(f"CORE eval symbols={len(items)} lanes={self.total_lanes} qualified={len(order)} "
                 f"seated={len(lanes)} settled={self.settled} in {self.requalify_ms / 1000:.1f}s")
        return lanes

    # ── signals ───────────────────────────────────────────────────────────

    def signals_now(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Entries due: a seated lane fired on the last CLOSED minute. Best seat first, one per symbol,
        and each (lane, symbol, bar) is returned once."""
        now = time.time() if now is None else now
        cfg = self.cfg
        with self._lock:
            lanes = list(self.lanes)
            items = list(self.bars.items())
        if not cfg.enabled or not lanes:
            return []
        out: List[Dict[str, Any]] = []
        for sym, bars in items:
            n = len(bars)
            if n < 2 * DAY_MIN:
                continue
            bar_t = float(bars[-1, core.T])
            if now - (bar_t + 60.0) > cfg.max_signal_age:
                continue
            cache: Dict = {}
            seen: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
            sides: set = set()
            for rank, lane in enumerate(lanes):
                sk = lane.signal.key
                got = seen.get(sk)
                if got is None:
                    got = seen[sk] = core.signal_events(cache, bars, lane.signal.sig, lane.signal.tf, lane.signal.trend)
                idx, dirs = got
                if not len(idx) or idx[-1] != n - 1:
                    continue
                key = (lane.key, sym)
                if self.emitted.get(key) == bar_t:
                    continue
                self.emitted[key] = bar_t
                tp, sl, arm, give, hold = lane.exit.fracs(cfg.cost, cfg.sl_min)
                if int(dirs[-1]) in sides:                  # best seat per symbol AND side
                    continue
                sides.add(int(dirs[-1]))
                out.append({"rank": rank, "symbol": sym, "dir": int(dirs[-1]), "lane": lane.key,
                            "indication": sk, "exit": lane.exit.key, "tp": tp, "sl": sl, "arm": arm,
                            "give": give, "holdS": hold * 60, "t": bar_t + 60.0})
                if len(sides) == 2:
                    break
        if len(self.emitted) > 20000:
            cut = now - 7200
            self.emitted = {k: v for k, v in self.emitted.items() if v >= cut}
        out.sort(key=lambda r: (r["rank"], r["symbol"]))
        return out

    # ── progressive 1m lanes ──────────────────────────────────────────────

    def fast_now(self, now: Optional[float] = None, on_step: Optional[Callable[[], None]] = None) -> List[Dict[str, Any]]:
        """Once per closed minute: rebuild every 1m lane's settled results and gate what fired on it.
        Same progress_table/progress_gate as the simulation."""
        t0 = time.time()
        now = t0 if now is None else now
        cfg = self.cfg
        if not (cfg.enabled and cfg.fast):
            return []
        with self._lock:
            items = [(s, b) for s, b in self.bars.items() if len(b) >= 2 * DAY_MIN]
        if not items:
            return []
        newest = max(float(b[-1, core.T]) for _, b in items)
        if newest <= self._fast_bar or now - (newest + 60.0) > cfg.max_signal_age:
            return []
        self._fast_bar = newest
        keep = (cfg.progress.max_age_h + 24) * 60
        names = [s for s, _ in items]
        rows = [(i, b[-keep:], {}) for i, (_s, b) in enumerate(items)]
        best: Dict[tuple, Dict[str, Any]] = {}
        settled = fired = passed = 0
        gp = gl = 0.0
        last_sig = None
        for sg in cfg.fast_signals:
            if sg.sig != last_sig:       # indicator memos are only shared by one signal's variants
                last_sig = sg.sig
                for _i, _b, cache in rows:
                    cache.clear()
            tb = core.progress_table(rows, sg, cfg.fast_exits, cfg.cost, cfg.sl_min)
            if not len(tb["ex"]):
                continue
            net = tb["net"][np.isfinite(tb["tout"])]
            settled += len(net)
            gp += float(net[net > 0].sum())
            gl += float(-net[net < 0].sum())
            pend = np.flatnonzero(tb["pending"])
            pend = pend[tb["tin"][pend] == newest + 60.0]
            fired += len(pend)
            ok, score = core.progress_gate(tb, cfg.progress, pend)
            for row, sc in zip(pend[ok], score[ok]):
                passed += 1
                sym = names[int(tb["sym"][row])]
                side = int(tb["dir"][row])
                if (sym, side) in best and best[(sym, side)]["score"] >= sc:
                    continue
                ex = cfg.fast_exits[int(tb["ex"][row])]
                tp, sl, arm, give, hold = ex.fracs(cfg.cost, cfg.sl_min)
                best[(sym, side)] = {"symbol": sym, "dir": int(tb["dir"][row]), "lane": f"{sg.key}|{ex.key}",
                             "indication": sg.key, "exit": ex.key, "tp": tp, "sl": sl, "arm": arm, "give": give,
                             "holdS": hold * 60, "t": newest + 60.0, "score": float(sc)}
            if on_step:
                on_step()
        with self._lock:
            self.fast_stats = {"lanes": len(cfg.fast_signals) * len(cfg.fast_exits), "symbols": len(items),
                               "settled": settled, "fired": fired, "passed": passed, "entries": len(best),
                               "pooledPf": round(core.pf_of(gp, gl), 3), "ms": round((time.time() - t0) * 1000.0),
                               "at": newest + 60.0}
        out = sorted(best.values(), key=lambda r: (-r["score"], r["symbol"]))
        for r in out:
            r["rank"] = 0
        return out

    # ── peak for trailing: from closed bars only, as the simulation does ──

    def peak_since(self, symbol: str, since: float, direction: int) -> float:
        b = self.bars.get(symbol)
        if b is None:
            return 0.0
        rows = b[b[:, core.T] >= since - 60.0]
        rows = rows[rows[:, core.T] + 60.0 > since]
        if not len(rows):
            return 0.0
        return float(rows[:, core.H].max() if direction > 0 else rows[:, core.L].min())

    # ── Block ─────────────────────────────────────────────────────────────

    def volume(self, symbol: str, direction: int, indication: str, exit_key: str) -> Tuple[float, Dict[str, int]]:
        with self._lock:
            return self.relations.volume(symbol, direction, indication, exit_key)

    def on_close(self, symbol: str, direction: int, indication: str, exit_key: str, net: float,
                 levels: Optional[Dict[str, int]] = None) -> None:
        with self._lock:
            self.relations.record(symbol, direction, indication, exit_key, net, levels)
        self.save()

    def snapshot(self) -> Dict[str, Any]:
        cfg = self.cfg
        with self._lock:
            return {
                "enabled": cfg.enabled, "only": cfg.only, "lanes": list(self.lane_stats),
                "totalLanes": self.total_lanes, "qualified": self.qualified, "seated": len(self.lanes),
                "symbols": self.evaluated, "symbolsLoaded": len(self.bars), "settled": self.settled,
                "lastEvalAt": self.last_requalify, "evalMs": round(self.requalify_ms, 1),
                "windowsH": list(cfg.gate.windows), "minPf": list(cfg.gate.min_pf),
                "minTrades": list(cfg.gate.min_n), "minT": cfg.gate.min_t, "costPct": round(cfg.cost * 100, 4),
                "steps": cfg.steps, "slRatios": cfg.ratios, "trails": cfg.trails, "maxOpen": cfg.max_open,
                "block": {"enabled": cfg.block.enabled, "sources": list(cfg.block.sources),
                          "ratio": cfg.block.ratio, "maxMult": cfg.block.max_mult,
                          "raised": {a: len(v) for (a, _), v in self.relations.raised.items()}},
                "fast": {"enabled": cfg.fast, "laneN": list(cfg.progress.lane_n), "symbolN": list(cfg.progress.sym_n),
                         "minPf": cfg.progress.min_pf, "situation": cfg.progress.situation,
                         "historyH": cfg.progress.max_age_h, **self.fast_stats},
                "error": self.error,
            }
