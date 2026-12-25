#!/usr/bin/env python3
"""Lane core: the one implementation of signals, exits and lane evaluation.

The walk-forward simulator (scripts/walkforward.py) and the live engine (core_live.py)
both import this module, so a lane that validates in the simulation is computed by the
same code when it trades.

A LANE is (indication, timeframe, trend filter, exit). Every lane keeps being evaluated on
virtual closes whether or not it is allowed to trade, so a lane that was switched off can
re-qualify on its own results: nothing is blocked permanently.

Causality: indication bar i reads bars 0..i only; a higher-timeframe bar is used only after
it has closed; the entry is the NEXT 1m bar's open; inside a bar the stop wins.
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
T, O, H, L, C, V = range(6)
TIMEFRAMES = (1, 5, 15, 60)

# ── kernel ────────────────────────────────────────────────────────────────────

_lib = None
_lib_lock = threading.Lock()

_EMA_C = r"""
void ck_ema(const double *x, int n, double a, double *out){
    if (n <= 0) return;
    double e = x[0];
    for (int i = 0; i < n; i++) { e = x[i] * a + e * (1.0 - a); out[i] = e; }
}
"""


def kernel() -> ctypes.CDLL:
    """Build core_kernel.c once (cached by source mtime) and load it."""
    global _lib
    with _lib_lock:
        if _lib is not None:
            return _lib
        src = os.path.join(HERE, "core_kernel.c")
        stamp = int(os.path.getmtime(src))
        out = os.path.join(tempfile.gettempdir(), f"cts_core_kernel_{os.getuid()}_{stamp}.so")
        if not os.path.exists(out):
            with tempfile.TemporaryDirectory() as td:
                ema_c = os.path.join(td, "ema.c")
                with open(ema_c, "w") as f:
                    f.write(_EMA_C)
                tmp = f"{out}.{os.getpid()}"
                subprocess.run(["gcc", "-O2", "-shared", "-fPIC", "-o", tmp, src, ema_c], check=True)
                os.replace(tmp, out)
        lib = ctypes.CDLL(out)
        d = np.ctypeslib.ndpointer(np.float64, flags="C_CONTIGUOUS")
        i32 = np.ctypeslib.ndpointer(np.int32, flags="C_CONTIGUOUS")
        i8 = np.ctypeslib.ndpointer(np.int8, flags="C_CONTIGUOUS")
        lib.ck_run.restype = ctypes.c_int
        lib.ck_run.argtypes = [d, d, d, d, ctypes.c_int, i32, i8, ctypes.c_int,
                               ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_int,
                               i32, i32, d, i8]
        i64 = np.ctypeslib.ndpointer(np.int64, flags="C_CONTIGUOUS")
        lib.ck_run_dca.restype = ctypes.c_int
        lib.ck_run_dca.argtypes = [d, d, d, d, ctypes.c_int, i32, i8, ctypes.c_int, ctypes.c_double, ctypes.c_double,
                                   ctypes.c_int, d, d, ctypes.c_int, i32, i32, d, d]
        lib.ck_lastn.restype = None
        lib.ck_lastn.argtypes = [ctypes.c_int, i64, d, i32, d, d, ctypes.c_int, i64, d, ctypes.c_int, i32, d]
        u64 = np.ctypeslib.ndpointer(np.uint64, flags="C_CONTIGUOUS")
        u16 = np.ctypeslib.ndpointer(np.uint16, flags="C_CONTIGUOUS")
        lib.ck_agg.restype = None
        lib.ck_agg.argtypes = [ctypes.c_int, i32, u64, u16, d, d, ctypes.c_int, ctypes.c_int,
                               np.ctypeslib.ndpointer(np.float32, flags="C_CONTIGUOUS,WRITEABLE")]
        lib.ck_ema.restype = None
        lib.ck_ema.argtypes = [d, ctypes.c_int, ctypes.c_double, d]
        _lib = lib
        return lib


# ── series ────────────────────────────────────────────────────────────────────

def ema(x: np.ndarray, period: int) -> np.ndarray:
    x = np.ascontiguousarray(x, dtype=np.float64)
    out = np.empty_like(x)
    kernel().ck_ema(x, len(x), 2.0 / (period + 1), out)
    return out


def wilder(x: np.ndarray, period: int) -> np.ndarray:
    x = np.ascontiguousarray(x, dtype=np.float64)
    out = np.empty_like(x)
    kernel().ck_ema(x, len(x), 1.0 / period, out)
    return out


def sma(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        cs = np.cumsum(np.insert(x, 0, 0.0))
        out[n - 1:] = (cs[n:] - cs[:-n]) / n
    return out


def rolling_std(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        out[n - 1:] = np.lib.stride_tricks.sliding_window_view(x, n).std(axis=1)
    return out


def rolling_max(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        out[n - 1:] = np.lib.stride_tricks.sliding_window_view(x, n).max(axis=1)
    return out


def rolling_min(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        out[n - 1:] = np.lib.stride_tricks.sliding_window_view(x, n).min(axis=1)
    return out


def shift(x: np.ndarray, k: int = 1) -> np.ndarray:
    out = np.full(len(x), np.nan)
    out[k:] = x[:-k]
    return out


class Series:
    """One symbol on one timeframe, with memoised indicators."""

    def __init__(self, bars: np.ndarray):
        self.t, self.o, self.h, self.l, self.c, self.v = (np.ascontiguousarray(bars[:, k], dtype=np.float64) for k in range(6))
        self.n = len(bars)
        self._m: Dict[str, np.ndarray] = {}

    def memo(self, key: str, fn: Callable[[], np.ndarray]) -> np.ndarray:
        got = self._m.get(key)
        if got is None:
            got = self._m[key] = fn()
        return got

    def ema(self, p: int) -> np.ndarray:
        return self.memo(f"ema{p}", lambda: ema(self.c, p))

    def atr(self, p: int = 14) -> np.ndarray:
        def f() -> np.ndarray:
            pc = shift(self.c)
            pc[0] = self.c[0]
            tr = np.maximum(self.h - self.l, np.maximum(np.abs(self.h - pc), np.abs(self.l - pc)))
            return wilder(tr, p)
        return self.memo(f"atr{p}", f)

    def rsi(self, p: int) -> np.ndarray:
        def f() -> np.ndarray:
            d = np.diff(self.c, prepend=self.c[0])
            up = wilder(np.maximum(d, 0.0), p)
            dn = wilder(np.maximum(-d, 0.0), p)
            with np.errstate(divide="ignore", invalid="ignore"):
                r = 100.0 - 100.0 / (1.0 + up / dn)
            r[dn == 0] = 100.0
            r[(dn == 0) & (up == 0)] = 50.0
            return r
        return self.memo(f"rsi{p}", f)

    def vwap(self, n: int) -> np.ndarray:
        def f() -> np.ndarray:
            tp = (self.h + self.l + self.c) / 3.0
            num = sma(tp * self.v, n)
            den = sma(self.v, n)
            with np.errstate(divide="ignore", invalid="ignore"):
                return np.where(den > 0, num / den, np.nan)
        return self.memo(f"vwap{n}", f)


def resample(bars: np.ndarray, tf: int) -> Tuple[np.ndarray, np.ndarray]:
    """Aligned tf-minute bars from 1m bars, complete buckets only.
    Returns (bars, last_1m_index_of_each_bucket)."""
    if tf == 1:
        return bars, np.arange(len(bars), dtype=np.int64)
    minute = (bars[:, T] // 60).astype(np.int64)
    key = minute // tf
    start = np.flatnonzero(np.diff(key, prepend=key[0] - 1))
    end = np.append(start[1:], len(bars)) - 1
    done = minute[end] % tf == tf - 1          # the bucket's last minute has printed
    out = np.empty((len(start), 6))
    out[:, T] = key[start] * tf * 60
    out[:, O] = bars[start, O]
    out[:, H] = np.maximum.reduceat(bars[:, H], start)
    out[:, L] = np.minimum.reduceat(bars[:, L], start)
    out[:, C] = bars[end, C]
    out[:, V] = np.add.reduceat(bars[:, V], start)
    return out[done], end[done]


# ── indications ───────────────────────────────────────────────────────────────
# Each returns int8 events: +1 long / -1 short on the firing bar, 0 otherwise.

def _ev(long: np.ndarray, short: np.ndarray) -> np.ndarray:
    out = np.zeros(len(long), dtype=np.int8)
    out[long] = 1
    out[short] = -1
    out[long & short] = 0
    return out


def _onset(x: np.ndarray) -> np.ndarray:
    out = x.copy()
    out[1:][x[1:] == x[:-1]] = 0
    return out


def sig_rsi2(s: Series, lo: float) -> np.ndarray:
    r = s.rsi(2)
    return _onset(_ev(r < lo, r > 100 - lo))


def sig_bbx(s: Series, m: float) -> np.ndarray:
    mid = s.memo("sma20", lambda: sma(s.c, 20))
    sd = s.memo("std20", lambda: rolling_std(s.c, 20))
    up, lo = mid + m * sd, mid - m * sd
    pc = shift(s.c)
    return _ev((pc < shift(lo)) & (s.c > pc), (pc > shift(up)) & (s.c < pc))


def sig_spike(s: Series, x: float) -> np.ndarray:
    rng = s.h - s.l
    avg = shift(s.memo("rsma20", lambda: sma(rng, 20)))
    big = (rng >= x * avg) & (rng > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        pos = (s.c - s.l) / rng
    return _ev(big & (s.c < s.o) & (pos > 0.6), big & (s.c > s.o) & (pos < 0.4))


def sig_streak(s: Series, n: int) -> np.ndarray:
    d = np.sign(np.diff(s.c, prepend=s.c[0]))
    up = sma((d > 0).astype(float), n)
    dn = sma((d < 0).astype(float), n)
    return _onset(_ev(dn > 1 - 0.5 / n, up > 1 - 0.5 / n))


def sig_vwapd(s: Series, d: float) -> np.ndarray:
    vw = s.vwap(60)
    a = s.atr(14)
    return _onset(_ev(s.c < vw - d * a, s.c > vw + d * a))


def sig_sweep(s: Series, n: int) -> np.ndarray:
    """Liquidity sweep reclaim: the bar trades through the prior n-bar extreme and closes back inside."""
    lo = shift(s.memo(f"min{n}", lambda: rolling_min(s.l, n)))
    hi = shift(s.memo(f"max{n}", lambda: rolling_max(s.h, n)))
    return _ev((s.l < lo) & (s.c > lo) & (s.c > s.o), (s.h > hi) & (s.c < hi) & (s.c < s.o))


def sig_emax(s: Series, fast: int, slow: int) -> np.ndarray:
    d = s.ema(fast) - s.ema(slow)
    pd = shift(d)
    out = _ev((d > 0) & (pd <= 0), (d < 0) & (pd >= 0))
    out[:slow] = 0
    return out


def sig_brk(s: Series, mult: float) -> np.ndarray:
    move = s.c - shift(s.c)
    a = shift(s.atr(14))
    return _ev(move > mult * a, move < -mult * a)


def sig_macd0(s: Series) -> np.ndarray:
    return sig_emax(s, 12, 26)


def sig_rsimom(s: Series, p: int, band: float) -> np.ndarray:
    r = s.rsi(p)
    pr = shift(r)
    out = _ev((r > 50 + band) & (pr <= 50 + band), (r < 50 - band) & (pr >= 50 - band))
    out[: p * 3] = 0
    return out


def sig_donch(s: Series, n: int) -> np.ndarray:
    hi = shift(s.memo(f"max{n}", lambda: rolling_max(s.h, n)))
    lo = shift(s.memo(f"min{n}", lambda: rolling_min(s.l, n)))
    return _onset(_ev(s.c > hi, s.c < lo))


SIGNALS: Dict[str, Tuple[str, Callable[[Series], np.ndarray]]] = {
    # id: (family, fn)
    "rsi2-5": ("fade", lambda s: sig_rsi2(s, 5)),
    "rsi2-10": ("fade", lambda s: sig_rsi2(s, 10)),
    "bbx-2": ("fade", lambda s: sig_bbx(s, 2.0)),
    "bbx-2.5": ("fade", lambda s: sig_bbx(s, 2.5)),
    "spike-2.5": ("fade", lambda s: sig_spike(s, 2.5)),
    "spike-3.5": ("fade", lambda s: sig_spike(s, 3.5)),
    "streak-4": ("fade", lambda s: sig_streak(s, 4)),
    "streak-6": ("fade", lambda s: sig_streak(s, 6)),
    "vwapd-2": ("fade", lambda s: sig_vwapd(s, 2.0)),
    "vwapd-3": ("fade", lambda s: sig_vwapd(s, 3.0)),
    "sweep-20": ("fade", lambda s: sig_sweep(s, 20)),
    "sweep-60": ("fade", lambda s: sig_sweep(s, 60)),
    "ema-9-21": ("follow", lambda s: sig_emax(s, 9, 21)),
    "ema-50-100": ("follow", lambda s: sig_emax(s, 50, 100)),
    "break-atr-2": ("follow", lambda s: sig_brk(s, 2.0)),
    "macd-zero": ("follow", sig_macd0),
    "rsi-mom-14": ("follow", lambda s: sig_rsimom(s, 14, 10)),
    "donch-55": ("follow", lambda s: sig_donch(s, 55)),
}


# ── indications ported from cts-a-o (its "states"; here an entry is the bar a state begins) ──

def wma(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        w = np.arange(1, n + 1, dtype=np.float64)
        out[n - 1:] = np.lib.stride_tricks.sliding_window_view(x, n) @ w / w.sum()
    return out


def _state(long: np.ndarray, short: np.ndarray) -> np.ndarray:
    return _onset(_ev(long, short))


def sig_rsistate(s: Series, p: int, up: float, dn: float) -> np.ndarray:
    r = s.rsi(p)
    out = _state(r > up, r < dn)
    out[: p * 3] = 0
    return out


def sig_vwapside(s: Series, n: int) -> np.ndarray:
    vw = s.vwap(n)
    return _state(s.c > vw, s.c < vw)


def sig_swing(s: Series, n: int) -> np.ndarray:
    hi = s.memo(f"max{n}", lambda: rolling_max(s.h, n))
    lo = s.memo(f"min{n}", lambda: rolling_min(s.l, n))
    q = (hi - lo) * 0.25
    return _state(s.c > hi - q, s.c < lo + q)


def sig_emastoch(s: Series) -> np.ndarray:
    hi, lo = rolling_max(s.h, 14), rolling_min(s.l, 14)
    with np.errstate(divide="ignore", invalid="ignore"):
        k = np.where(hi > lo, (s.c - lo) / (hi - lo) * 100.0, np.nan)
    e, slow = s.ema(21), s.ema(55)
    out = _state((e > slow) & (k < 25), (e < slow) & (k > 75))
    out[:55] = 0
    return out


def sig_zscore(s: Series, p: int, t: float) -> np.ndarray:
    mean, sd = sma(s.c, p), rolling_std(s.c, p)
    with np.errstate(divide="ignore", invalid="ignore"):
        z = np.where(sd > 0, (s.c - mean) / sd, np.nan)
    return _state(z < -t, z > t)


def sig_ichi(s: Series, t: int, k: int, b: int, cloud: bool) -> np.ndarray:
    mid = lambda n: (rolling_max(s.h, n) + rolling_min(s.l, n)) / 2.0
    ten, kij = mid(t), mid(k)
    if not cloud:
        return _state(ten > kij, ten < kij)
    a, sb = shift((ten + kij) / 2.0, k), shift(mid(b), k)   # spans computed k bars ago: causal
    return _state((s.c > np.maximum(a, sb)) & (ten > kij), (s.c < np.minimum(a, sb)) & (ten < kij))


def sig_hma(s: Series, p: int) -> np.ndarray:
    d = 2.0 * wma(s.c, max(1, round(p / 2))) - wma(s.c, p)
    root = max(1, round(p ** 0.5))
    h = np.full(s.n, np.nan)
    ok = np.flatnonzero(np.isfinite(d))
    if len(ok):
        h[ok[0]:] = wma(d[ok[0]:], root)
    slope = h - shift(h)
    return _state(slope > 0, slope < 0)


def sig_connors(s: Series) -> np.ndarray:
    """Connors RSI: mean of RSI(3), RSI(2) of the up/down streak and the 100-bar rank of the last change."""
    d = np.sign(np.diff(s.c, prepend=s.c[0]))
    idx = np.arange(s.n)
    start = np.maximum.accumulate(np.where(np.diff(d, prepend=d[0] + 1) != 0, idx, 0))
    streak = d * (idx - start + 1)
    st = Series(np.column_stack([s.t, streak, streak, streak, streak, s.v]))
    roc = np.diff(s.c, prepend=s.c[0]) / s.c
    rank = np.full(s.n, np.nan)
    if s.n > 100:
        win = np.lib.stride_tricks.sliding_window_view(roc, 101)
        rank[100:] = (win[:, :-1] < win[:, -1:]).mean(axis=1) * 100.0
    crsi = (s.rsi(3) + st.rsi(2) + rank) / 3.0
    return _state(crsi < 10, crsi > 90)


DEFAULT_SIGNALS: Tuple[str, ...] = tuple(SIGNALS)
SIGNALS.update({
    "rsi-mom-14-25": ("follow", lambda s: sig_rsistate(s, 14, 75, 25)),
    "rsi-mom-21-20": ("follow", lambda s: sig_rsistate(s, 21, 80, 20)),
    "rsi-mid-60-40": ("follow", lambda s: sig_rsistate(s, 14, 60, 40)),
    "dir-vwap-60": ("follow", lambda s: sig_vwapside(s, 60)),
    "move-swing-8": ("follow", lambda s: sig_swing(s, 8)),
    "ema-stoch": ("follow", sig_emastoch),
    "z-50-2.5": ("fade", lambda s: sig_zscore(s, 50, 2.5)),
    "ichi-tk-9": ("follow", lambda s: sig_ichi(s, 9, 26, 52, False)),
    "ichi-cloud-9": ("follow", lambda s: sig_ichi(s, 9, 26, 52, True)),
    "hma-55": ("follow", lambda s: sig_hma(s, 55)),
    "connors": ("fade", sig_connors),
})

# ── short-horizon indications (lowest TP steps) ──

def sig_ibs(s: Series, lo: float) -> np.ndarray:
    """Internal bar strength fade: a close at one end of an outsized bar."""
    rng = s.h - s.l
    wide = rng > s.atr(14)
    with np.errstate(divide="ignore", invalid="ignore"):
        pos = np.where(rng > 0, (s.c - s.l) / rng, 0.5)
    return _onset(_ev(wide & (pos < lo), wide & (pos > 1 - lo)))


def sig_pullback(s: Series, fast: int, slow: int) -> np.ndarray:
    """Trend pullback: the bar dips through the fast EMA and closes back on the trend side."""
    f, sl = s.ema(fast), s.ema(slow)
    out = _onset(_ev((f > sl) & (s.l < f) & (s.c > f), (f < sl) & (s.h > f) & (s.c < f)))
    out[:slow] = 0
    return out


SIGNALS.update({
    "rsi3-15": ("fade", lambda s: _onset(_ev(s.rsi(3) < 15, s.rsi(3) > 85))),
    "bbx-1.5": ("fade", lambda s: sig_bbx(s, 1.5)),
    "z-20-2": ("fade", lambda s: sig_zscore(s, 20, 2.0)),
    "vwapd-1": ("fade", lambda s: sig_vwapd(s, 1.0)),
    "streak-3": ("fade", lambda s: sig_streak(s, 3)),
    "ibs-10": ("fade", lambda s: sig_ibs(s, 0.1)),
    "sweep-8": ("fade", lambda s: sig_sweep(s, 8)),
    "ema-3-8": ("follow", lambda s: sig_emax(s, 3, 8)),
    "break-atr-1": ("follow", lambda s: sig_brk(s, 1.0)),
    "pull-9-21": ("follow", lambda s: sig_pullback(s, 9, 21)),
    "pull-21-55": ("follow", lambda s: sig_pullback(s, 21, 55)),
    "donch-10": ("follow", lambda s: sig_donch(s, 10)),
})


def removed_signals() -> set:
    """Indications scripts/pretest.py found not to perform: they are not registered.
    PULSE_ALL_SIGNALS=1 registers everything (tests and the pretest itself)."""
    if os.environ.get("PULSE_ALL_SIGNALS"):
        return set()
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "removed_indications.json")) as f:
            return set(json.load(f)["removed"])
    except FileNotFoundError:
        return set()


def drop_removed() -> None:
    global DEFAULT_SIGNALS
    gone = removed_signals()
    for name in gone:
        SIGNALS.pop(name, None)
    DEFAULT_SIGNALS = tuple(n for n in DEFAULT_SIGNALS if n not in gone)


drop_removed()


def signal_events(cache: Dict[int, Tuple[Series, np.ndarray]], bars: np.ndarray, sig: str, tf: int,
                  trend: bool) -> Tuple[np.ndarray, np.ndarray]:
    """(1m indices of the deciding bar, directions) for one indication on one timeframe.
    trend: keep only events that agree with the 4x timeframe's close vs its EMA(50)."""
    got = cache.get(tf)
    if got is None:
        rb, last = resample(bars, tf)
        got = cache[tf] = (Series(rb), last)
    s, last = got
    if s.n < 60:
        return np.zeros(0, np.int32), np.zeros(0, np.int8)
    ev = s.memo("sig:" + sig, lambda: SIGNALS[sig][1](s))
    warm = 60
    idx = np.flatnonzero(ev[warm:]) + warm
    if trend:
        htf = tf * 4
        got2 = cache.get(htf)
        if got2 is None:
            rb, l2 = resample(bars, htf)
            got2 = cache[htf] = (Series(rb), l2)
        hs, hlast = got2
        if hs.n < 50:
            return np.zeros(0, np.int32), np.zeros(0, np.int8)
        side = hs.memo("trend50", lambda: np.where(hs.c >= hs.ema(50), 1, -1).astype(np.int8))
        # the last higher bar CLOSED at or before the deciding minute
        pos = np.searchsorted(hlast, last[idx], side="right") - 1
        ok = (pos >= 49) & (side[np.maximum(pos, 0)] == ev[idx])
        idx = idx[ok]
    return last[idx].astype(np.int32), ev[idx].astype(np.int8)


# ── exits ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Exit:
    step: int          # NET target in position costs: TP = cost + step x cost (step >= 1)
    sl_ratio: float    # stop = max(sl_min, TP x ratio)
    trail: float       # 0 = off; else arm at cost + trail x net target, give back half of the part above cost
    hold: int = 0      # max minutes (0 = derived from the target)
    arm_steps: int = 0   # trailing-only exit: arm at cost + arm_steps x cost, no fixed target ...
    give_steps: int = 0  # ... and give back give_steps x cost from the best price (<= arm_steps)

    @property
    def key(self) -> str:
        if self.arm_steps:
            return f"T{self.arm_steps}-{self.give_steps}r{self.sl_ratio:g}"
        return f"k{self.step}r{self.sl_ratio:g}t{self.trail:g}"

    def fracs(self, cost: float, sl_min: float) -> Tuple[float, float, float, float, int]:
        if self.arm_steps:
            arm = cost + self.arm_steps * cost
            hold = self.hold or int(min(2880, max(120, 60 * self.arm_steps * self.arm_steps)))
            return 5.0, max(sl_min, arm * self.sl_ratio), arm, self.give_steps * cost, hold
        tp = cost + self.step * cost
        sl = max(sl_min, tp * self.sl_ratio)
        # measured from the cost: an armed trail always exits net positive (gaps aside)
        arm = cost + self.step * cost * self.trail if self.trail > 0 else 0.0
        give = (arm - cost) * 0.5 if self.trail > 0 else 0.0
        hold = self.hold or int(min(2880, max(120, 60 * self.step * self.step)))
        return tp, sl, arm, give, hold


def _run_side(bars_o: np.ndarray, bars_h: np.ndarray, bars_l: np.ndarray, bars_c: np.ndarray,
             idx: np.ndarray, dirs: np.ndarray, ex: Exit, cost: float, sl_min: float):
    """Simulate one exit over sorted signal events. Returns (event_no, exit_idx(-1=open), gross_ret, why)."""
    ne = len(idx)
    if ne == 0:
        z = np.zeros(0, np.int32)
        return z, z, np.zeros(0), np.zeros(0, np.int8)
    out_ev = np.empty(ne, np.int32)
    out_exit = np.empty(ne, np.int32)
    out_ret = np.empty(ne, np.float64)
    out_why = np.empty(ne, np.int8)
    tp, sl, arm, give, hold = ex.fracs(cost, sl_min)
    k = kernel().ck_run(bars_o, bars_h, bars_l, bars_c, len(bars_c), idx, dirs, ne, tp, sl, arm, give, hold,
                        out_ev, out_exit, out_ret, out_why)
    return out_ev[:k], out_exit[:k], out_ret[:k], out_why[:k]


def run_exit(bars_o: np.ndarray, bars_h: np.ndarray, bars_l: np.ndarray, bars_c: np.ndarray,
             idx: np.ndarray, dirs: np.ndarray, ex: Exit, cost: float, sl_min: float):
    """Simulate one exit over sorted signal events. Long and short are independent books: each side
    holds its own single position, so an open short never suppresses a long signal or the reverse.
    Returns (event_no, exit_idx(-1=open), gross_ret, why) in event order."""
    up = dirs > 0
    if up.all() or not up.any():
        return _run_side(bars_o, bars_h, bars_l, bars_c, idx, dirs, ex, cost, sl_min)
    parts = []
    for side in (np.flatnonzero(up), np.flatnonzero(~up)):
        ev, xi, ret, why = _run_side(bars_o, bars_h, bars_l, bars_c, np.ascontiguousarray(idx[side]),
                                     np.ascontiguousarray(dirs[side]), ex, cost, sl_min)
        parts.append((side[ev], xi, ret, why))
    ev, xi, ret, why = (np.concatenate([p[k] for p in parts]) for k in range(4))
    order = np.argsort(ev, kind="stable")
    return ev[order].astype(np.int32), xi[order], ret[order], why[order]


DCA_DIST = (0.005, 0.01, 0.015, 0.02)     # dca_engine.DEFAULT_DIST / DEFAULT_MULT
DCA_MULT = (1.5, 2.0, 2.3, 2.5)


def run_dca(o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, idx: np.ndarray, dirs: np.ndarray, ex: Exit,
            cost: float, sl_min: float):
    """run_exit with averaging down. Long and short apart. Returns (event_no, exit_idx, gross_ret, size),
    both per unit of the first position."""
    tp, sl, _arm, _give, hold = ex.fracs(cost, sl_min)
    dist, mult = np.array(DCA_DIST), np.array(DCA_MULT)
    parts = [(np.zeros(0, np.int32), np.zeros(0, np.int32), np.zeros(0), np.zeros(0))]
    for side in (np.flatnonzero(dirs > 0), np.flatnonzero(dirs < 0)):
        ne = len(side)
        if not ne:
            continue
        ev, xi = np.empty(ne, np.int32), np.empty(ne, np.int32)
        ret, size = np.empty(ne), np.empty(ne)
        k = kernel().ck_run_dca(o, h, l, c, len(c), np.ascontiguousarray(idx[side]), np.ascontiguousarray(dirs[side]),
                                ne, tp, sl, hold, dist, mult, len(dist), ev, xi, ret, size)
        parts.append((side[ev[:k]], xi[:k], ret[:k], size[:k]))
    ev, xi, ret, size = (np.concatenate([p[i] for p in parts]) for i in range(4))
    order = np.argsort(ev, kind="stable")
    return ev[order].astype(np.int32), xi[order], ret[order], size[order]


# ── lanes and evaluation ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class Signal:
    sig: str
    tf: int
    trend: bool

    @property
    def key(self) -> str:
        return f"{self.sig}@{self.tf}m{'+t' if self.trend else ''}"

    @property
    def family(self) -> str:
        return SIGNALS[self.sig][0]


@dataclass(frozen=True)
class Lane:
    signal: Signal
    exit: Exit

    @property
    def key(self) -> str:
        return f"{self.signal.key}|{self.exit.key}"


def signal_grid(tfs: Sequence[int] = TIMEFRAMES, sigs: Optional[Sequence[str]] = None,
                trends: Sequence[bool] = (False, True)) -> List[Signal]:
    return [Signal(s, tf, tr) for s in (sigs or DEFAULT_SIGNALS) for tf in tfs for tr in trends]


def exit_grid(steps: Sequence[int], ratios: Sequence[float], trails: Sequence[float]) -> List[Exit]:
    return [Exit(int(k), float(r), float(t)) for k in steps for r in ratios for t in trails]


def pf_of(gain: float, loss: float) -> float:
    if loss > 0:
        return gain / loss
    return 99.0 if gain > 0 else 0.0


class Buckets:
    """Per-lane hourly sums of settled NET results: count, gain, loss, sum of squares.
    Everything the multi-window evaluation needs, without keeping every trade."""

    def __init__(self, n_lanes: int, hours: int):
        self.n = np.zeros((n_lanes, hours), np.float32)
        self.gp = np.zeros((n_lanes, hours), np.float32)
        self.gl = np.zeros((n_lanes, hours), np.float32)
        self.sq = np.zeros((n_lanes, hours), np.float32)

    def add(self, lane: int, hour: np.ndarray, net: np.ndarray) -> None:
        h = self.n.shape[1]
        ok = (hour >= 0) & (hour < h)
        if not ok.any():
            return
        hour, net = hour[ok], net[ok]
        self.n[lane] += np.bincount(hour, minlength=h)
        self.gp[lane] += np.bincount(hour, weights=np.maximum(net, 0.0), minlength=h)
        self.gl[lane] += np.bincount(hour, weights=np.maximum(-net, 0.0), minlength=h)
        self.sq[lane] += np.bincount(hour, weights=net * net, minlength=h)

    def merge(self, other: "Buckets") -> None:
        self.n += other.n
        self.gp += other.gp
        self.gl += other.gl
        self.sq += other.sq


@dataclass(frozen=True)
class Gate:
    """Multi-window lane qualification. Every window (in HOURS of settled results) must pass."""
    windows: Tuple[int, ...] = (24, 72, 168)
    min_n: Tuple[int, ...] = (10, 30, 60)
    min_pf: Tuple[float, ...] = (1.15, 1.15, 1.1)
    min_t: float = 1.5          # t-statistic of the net mean over the longest window
    top: int = 12               # lanes traded at once
    per_signal: int = 2         # at most this many exits of one signal


def qualify(b: Buckets, now_hour: int, gate: Gate) -> Tuple[np.ndarray, np.ndarray]:
    """Lanes allowed to trade from hour `now_hour`, using only hours < now_hour.
    Returns (lane indices best first, score per lane)."""
    ok: Optional[np.ndarray] = None
    for w, mn, mpf in zip(gate.windows, gate.min_n, gate.min_pf):
        a = max(0, now_hour - w)
        n = b.n[:, a:now_hour].sum(axis=1)
        gp = b.gp[:, a:now_hour].sum(axis=1)
        gl = b.gl[:, a:now_hour].sum(axis=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            pf = np.where(gl > 0, gp / gl, np.where(gp > 0, 99.0, 0.0))
        this = (n >= mn) & (pf >= mpf)
        ok = this if ok is None else ok & this
    a = max(0, now_hour - max(gate.windows))
    n = b.n[:, a:now_hour].sum(axis=1).astype(np.float64)
    mean = (b.gp[:, a:now_hour].sum(axis=1) - b.gl[:, a:now_hour].sum(axis=1)) / np.maximum(n, 1)
    var = b.sq[:, a:now_hour].sum(axis=1) / np.maximum(n, 1) - mean * mean
    t = mean / np.sqrt(np.maximum(var, 1e-12) / np.maximum(n, 1))
    assert ok is not None
    ok &= t >= gate.min_t
    cand = np.flatnonzero(ok)
    return cand[np.argsort(-t[cand], kind="stable")], t


def pick_lanes(order: np.ndarray, n_exits: int, gate: Gate) -> List[int]:
    """Best lanes with a cap per signal, so one indication cannot fill every seat."""
    used: Dict[int, int] = {}
    out: List[int] = []
    for li in order:
        s = int(li) // n_exits
        if used.get(s, 0) >= gate.per_signal:
            continue
        used[s] = used.get(s, 0) + 1
        out.append(int(li))
        if len(out) >= gate.top:
            break
    return out


# ── progressive 1m lanes: re-judged after every settled result ────────────────

SITUATIONS = ("any", "loss1", "loss2", "loss3", "win1", "win2")


@dataclass(frozen=True)
class Progress:
    """Gate read at each entry from results already settled at that moment."""
    lane_n: Tuple[int, ...] = (10, 50)   # last-N of the lane across all symbols, every N must pass
    sym_n: Tuple[int, ...] = (5,)        # last-N of the lane on this symbol
    min_pf: float = 1.2
    situation: str = "any"               # state of (lane, symbol): after k losses / wins in a row
    max_age_h: int = 48                  # older results no longer count


def progress_table(items: Sequence[Tuple[int, np.ndarray, Dict]], sg: Signal, exits: Sequence[Exit],
                   cost: float, sl_min: float) -> Dict[str, np.ndarray]:
    """All positions of one signal x every exit on items = [(symbol_no, 1m bars, series cache)].
    tout is +inf while open. `pending` rows fired on the newest bar: entry is the next minute."""
    cols: Dict[str, List[np.ndarray]] = {k: [] for k in ("ex", "sym", "dir", "tin", "tout", "net", "ls", "ws", "pending")}

    def put(**kv) -> None:
        for k, v in kv.items():
            cols[k].append(v)

    for sym, bars, cache in items:
        idx, dirs = signal_events(cache, bars, sg.sig, sg.tf, sg.trend)
        if not len(idx):
            continue
        o, h, l, c = (np.ascontiguousarray(bars[:, k]) for k in (O, H, L, C))
        t = bars[:, T]
        for ei, ex in enumerate(exits):
            ev, xi, ret, _why = run_exit(o, h, l, c, idx, dirs, ex, cost, sl_min)
            m = len(ev)
            done = xi >= 0
            net = np.where(done, ret - cost, np.nan)
            pos = np.arange(m)
            won = done & (ret - cost > 0)
            last_win = np.maximum.accumulate(np.where(won, pos, -1)) if m else pos
            last_loss = np.maximum.accumulate(np.where(~won, pos, -1)) if m else pos
            ls = pos - last_win       # losses in a row INCLUDING this row
            ws = pos - last_loss
            if m:
                put(ex=np.full(m, ei), sym=np.full(m, sym), dir=dirs[ev], tin=t[idx[ev]] + 60.0,
                    tout=np.where(done, t[np.maximum(xi, 0)] + 60.0, np.inf), net=net,
                    ls=np.concatenate([[0], ls[:-1]]), ws=np.concatenate([[0], ws[:-1]]),
                    pending=np.zeros(m, bool))
            if idx[-1] == len(bars) - 1 and (not m or done[-1]):
                put(ex=np.array([ei]), sym=np.array([sym]), dir=dirs[-1:], tin=t[-1:] + 60.0,
                    tout=np.array([np.inf]), net=np.array([np.nan]),
                    ls=ls[-1:] if m else np.zeros(1, int), ws=ws[-1:] if m else np.zeros(1, int),
                    pending=np.ones(1, bool))
    return {k: (np.concatenate(v) if v else np.zeros(0)) for k, v in cols.items()}


def progress_gate(tb: Dict[str, np.ndarray], prog: Progress, rows: Optional[np.ndarray] = None
                  ) -> Tuple[np.ndarray, np.ndarray]:
    """(allowed, score) for the given rows (all by default). Score = weakest window PF."""
    rows = np.arange(len(tb["ex"])) if rows is None else rows
    if not len(rows):
        return np.zeros(0, bool), np.zeros(0)
    ex, sym = tb["ex"].astype(np.int64), tb["sym"].astype(np.int64)
    ok = np.ones(len(rows), bool)
    if prog.situation != "any":
        col, k = tb["ls" if prog.situation.startswith("loss") else "ws"], int(prog.situation[-1])
        ok &= col[rows] >= k
    score = np.full(len(rows), 99.0)
    settled = np.isfinite(tb["tout"])
    base = float(tb["tin"].min()) - 1.0
    span = 1e9
    qt = tb["tin"][rows] - base
    side = ex * 2 + (tb["dir"] > 0)                            # long and short are judged on their own results
    for group, windows in ((side, prog.lane_n), (side * 100_000 + sym, prog.sym_n)):
        if not windows:
            continue
        g, x, net = group[settled], tb["tout"][settled] - base, tb["net"][settled]
        order = np.lexsort((x, g))
        key = g[order] * span + x[order]
        r = net[order]
        cg = np.concatenate([[0.0], np.cumsum(np.maximum(r, 0.0))])
        cl = np.concatenate([[0.0], np.cumsum(np.maximum(-r, 0.0))])
        gq = group[rows] * span
        end = np.searchsorted(key, gq + qt, side="right")
        first = np.searchsorted(key, gq + np.maximum(qt - prog.max_age_h * 3600.0, 0.0), side="left")
        for n in windows:
            a = np.maximum(end - n, first)
            # results that settled in the same minute as the oldest one all count, so the
            # window never depends on the order symbols happen to be loaded in
            if len(key):
                a = np.where(a < end, np.maximum(np.searchsorted(key, key[np.minimum(a, len(key) - 1)], side="left"), first), a)
            gp, gl = cg[end] - cg[a], cl[end] - cl[a]
            with np.errstate(divide="ignore", invalid="ignore"):
                pf = np.where(gl > 1e-12, gp / np.maximum(gl, 1e-12), np.where(gp > 1e-12, 99.0, 0.0))
            pf = np.round(pf, 9)          # a PF sitting on the threshold must not flip on float noise
            ok &= (end - first >= n) & (pf >= prog.min_pf)
            score = np.minimum(score, pf)
    return ok, score


# ── staged evaluation: Base -> Main -> Real ───────────────────────────────────

class LastN:
    """Last-N profit factors over one table of positions. The rows are sorted once (by group and
    settle time, and by group and entry time); every gate variant then costs one linear pass."""

    def __init__(self, tin: np.ndarray, tout: np.ndarray, net: np.ndarray, group: np.ndarray):
        g = np.ascontiguousarray(group, dtype=np.int64)
        done = np.flatnonzero(np.isfinite(tout))
        self.src = done[np.lexsort((tout[done], g[done]))]
        self.sg, self.sx, self.r = g[self.src], np.ascontiguousarray(tout[self.src]), net[self.src]
        self.seq = np.lexsort((tin, g))
        self.qg, self.qx = g[self.seq], np.ascontiguousarray(tin[self.seq], dtype=np.float64)

    def pf(self, source: Optional[np.ndarray], windows: Sequence[int]) -> np.ndarray:
        """For every row: the weakest PF over the last-N results of its group that had settled when
        the row was entered, from the `source` rows only (None = all). -1 while a window is not full."""
        out = np.full(len(self.qx), 99.0)
        if not len(out):
            return out
        sg, sx, r = self.sg, self.sx, self.r
        if source is not None:
            use = source[self.src]
            sg, sx, r = sg[use], sx[use], r[use]
        m = len(sg)
        new = np.ones(m, bool)
        new[1:] = (sg[1:] != sg[:-1]) | (sx[1:] != sx[:-1])
        tie = np.maximum.accumulate(np.where(new, np.arange(m), 0)).astype(np.int32)
        cg = np.concatenate([[0.0], np.cumsum(np.maximum(r, 0.0))])
        cl = np.concatenate([[0.0], np.cumsum(np.maximum(-r, 0.0))])
        win = np.ascontiguousarray(windows, dtype=np.int32)
        got = np.empty_like(out)
        kernel().ck_lastn(m, np.ascontiguousarray(sg), np.ascontiguousarray(sx), np.ascontiguousarray(tie), cg, cl,
                          len(out), self.qg, self.qx, len(win), win, got)
        out[self.seq] = got
        return out


def last_n_pf(tin: np.ndarray, tout: np.ndarray, net: np.ndarray, group: np.ndarray, source: np.ndarray,
              windows: Sequence[int]) -> np.ndarray:
    return LastN(tin, tout, net, group).pf(source, windows)


def stages(tin: np.ndarray, tout: np.ndarray, net: np.ndarray, group: np.ndarray, floor: float,
           main_n: Sequence[int], real_n: Sequence[int]) -> Tuple[np.ndarray, np.ndarray]:
    """(main, real) admission per row. Main: the set's last-N Base results clear the floor.
    Real: in addition, its last-N MAIN results do. Each stage counts only entries made after
    admission, so a stage PF is never the sample the set was admitted on."""
    ln = LastN(tin, tout, net, group)
    main = ln.pf(None, main_n) >= floor
    real = main & (ln.pf(main, real_n) >= floor)
    return main, real


# ── Block: independent relations, each its own stack on one shared parent ─────

BLOCK_SOURCES = ("overall", "symbol", "direction", "indication", "config")


@dataclass(frozen=True)
class BlockCfg:
    enabled: bool = True
    sources: Tuple[str, ...] = ("overall", "symbol", "direction", "indication")
    max_n: int = 8              # block counts 1..max_n, each judged independently
    min_level: int = 2          # a relation raises only from this many passing counts
    ratio: float = 0.5          # extra volume per level and relation
    max_mult: float = 3.0       # hard cap on the whole stack, base included
    steps: int = 7              # raises move in this many whole steps up to max_mult
    auto_n: int = 30            # a relation keeps raising only while its own raised results ...
    auto_min: int = 15          # ... (once this many exist) hold PF >= auto_pf
    auto_pf: float = 1.1


class BlockRelations:
    """Settled results per relation key. Only results already closed are ever read."""

    def __init__(self, cfg: BlockCfg):
        self.cfg = cfg
        self.hist: Dict[Tuple[str, str], List[float]] = {}
        self.raised: Dict[Tuple[str, str], List[float]] = {}

    @staticmethod
    def keys(symbol: str, direction: int, indication: str, config: str) -> Dict[str, str]:
        d = "L" if direction > 0 else "S"
        return {"overall": "*", "symbol": f"{symbol}:{d}", "direction": d,
                "indication": f"{indication}:{d}", "config": f"{config}:{symbol}:{d}"}

    def level(self, src: str, key: str) -> int:
        rows = self.hist.get((src, key))
        if not rows:
            return 0
        total, level = 0.0, 0
        for n in range(1, min(self.cfg.max_n, len(rows)) + 1):
            total += rows[-n]
            if total > 0:
                level += 1
        return level

    def auto_ok(self, src: str) -> bool:
        rows = self.raised.get((src, "*"), [])
        if len(rows) < self.cfg.auto_min:
            return True
        gp = sum(x for x in rows if x > 0)
        gl = -sum(x for x in rows if x < 0)
        return pf_of(gp, gl) >= self.cfg.auto_pf

    def volume(self, symbol: str, direction: int, indication: str, config: str) -> Tuple[float, Dict[str, int]]:
        """(multiple of the base unit, level per relation that qualified)."""
        c = self.cfg
        if not c.enabled:
            return 1.0, {}
        keys = self.keys(symbol, direction, indication, config)
        levels: Dict[str, int] = {}
        extra = 0.0
        for src in c.sources:
            lv = self.level(src, keys[src])
            if lv >= c.min_level:
                levels[src] = lv
                if self.auto_ok(src):
                    extra += c.ratio * lv
        room = max(0.0, c.max_mult - 1.0)
        extra = min(extra, room)
        if c.steps > 0 and room > 0:
            unit = room / c.steps
            extra = int(extra / unit + 1e-9) * unit
        return round(1.0 + extra, 4), levels

    def record(self, symbol: str, direction: int, indication: str, config: str, net: float,
               levels: Optional[Dict[str, int]] = None) -> None:
        """net: the parent's settled unit result. One sample per parent close."""
        keys = self.keys(symbol, direction, indication, config)
        for src, key in keys.items():
            rows = self.hist.setdefault((src, key), [])
            rows.append(net)
            del rows[:-max(self.cfg.max_n, 1)]
        for src in (levels or {}):
            rows = self.raised.setdefault((src, "*"), [])
            rows.append(net)
            del rows[:-self.cfg.auto_n]

    def dump(self) -> Dict[str, Dict[str, List[float]]]:
        pack = lambda m: {f"{a}|{b}": v for (a, b), v in m.items()}
        return {"hist": pack(self.hist), "raised": pack(self.raised)}

    def restore(self, blob: Dict) -> None:
        for name in ("hist", "raised"):
            got = {}
            for k, v in (blob.get(name) or {}).items():
                a, _, b = k.partition("|")
                got[(a, b)] = [float(x) for x in v]
            setattr(self, name, got)
