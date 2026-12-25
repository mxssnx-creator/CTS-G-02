#!/usr/bin/env python3
"""Signals in three ranges (Short, Medium, Long), each with its own parameters, TP steps and PF floor.

The range layout and the floors (1.12 / 1.25 / 1.5) follow cts-a-o's Signals
(signal-config.ts, signal-policy.ts). Sources cover cts-a-o's direction, move and active
indications as well as its classic signal sources. A source is registered three times in
strategy_core.SIGNALS as "<source>:s", ":m", ":l"; an entry is the bar its state begins.
All indicators read only bars up to the deciding one.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, List, Tuple

import numpy as np

from strategy_core import (SIGNALS, drop_removed, Exit, Series, _ev, _onset, _state, rolling_max, rolling_min, rolling_std, shift,
                           sma, ema, wilder, wma, sig_emax, sig_rsimom, sig_donch, sig_swing, sig_ichi, sig_hma,
                           sig_vwapside, sig_zscore, sig_rsistate)

import signal_cts_g  # noqa: E402  (registers the CTS-G families as "g-<family>:s|m|l")

RANGES = ("short", "medium", "long")
SUFFIX = {"short": "s", "medium": "m", "long": "l"}


@dataclass(frozen=True)
class RangeCfg:
    name: str
    steps: Tuple[int, ...]          # NET target in position costs: TP = cost x (1 + step)
    ratios: Tuple[float, ...]       # stop = TP x ratio (never below sl_min)
    trails: Tuple[float, ...]       # 0 = off
    tfs: Tuple[int, ...]
    min_pf: float                   # floor of every stage, per set and so per TP step

    def exits(self) -> List[Exit]:
        return [Exit(k, r, t) for k in self.steps for r in self.ratios for t in self.trails]


RANGE_CFG: Dict[str, RangeCfg] = {
    "short": RangeCfg("short", (1, 2, 3, 4, 6, 8), (0.5, 1.0, 1.5), (0.0, 0.5), (1, 5, 15), 1.12),
    "medium": RangeCfg("medium", (9, 12, 16, 22), (0.5, 1.0, 1.5), (0.0, 0.5), (5, 15, 60), 1.25),
    "long": RangeCfg("long", (23, 28, 32), (0.5, 1.0, 1.5), (0.0, 0.5), (5, 15, 60), 1.5),
}


def range_of(sig: str) -> str:
    tail = sig.rsplit(":", 1)[-1]
    return {"s": "short", "m": "medium", "l": "long"}.get(tail, "short")


# ── indicator helpers ─────────────────────────────────────────────────────────

def _hi(s: Series, n: int) -> np.ndarray:
    return s.memo(f"max{n}", lambda: rolling_max(s.h, n))


def _lo(s: Series, n: int) -> np.ndarray:
    return s.memo(f"min{n}", lambda: rolling_min(s.l, n))


def _roc(s: Series, n: int) -> np.ndarray:
    out = np.full(s.n, np.nan)
    if s.n > n:
        out[n:] = s.c[n:] / s.c[:-n] - 1.0
    return out


def _sign_state(x: np.ndarray, warm: int) -> np.ndarray:
    v = np.nan_to_num(x)
    out = _state(v > 0, v < 0)
    out[:warm] = 0
    return out


def _supertrend_dir(s: Series, p: int, mult: float) -> np.ndarray:
    def f() -> np.ndarray:
        atr = s.atr(p)
        mid = (s.h + s.l) / 2.0
        up = (mid + mult * atr).tolist()
        dn = (mid - mult * atr).tolist()
        c = s.c.tolist()
        out = np.zeros(s.n, np.int8)
        d, fu, fd = 1, up[0], dn[0]
        for i in range(1, s.n):
            prev = c[i - 1]
            fu = up[i] if (up[i] < fu or prev > fu) else fu
            fd = dn[i] if (dn[i] > fd or prev < fd) else fd
            if d > 0 and c[i] < fd:
                d, fu = -1, up[i]
            elif d < 0 and c[i] > fu:
                d, fd = 1, dn[i]
            out[i] = d
        return out
    return s.memo(f"st{p}x{mult}", f)


def _macd_hist(s: Series, f: int, sl: int, g: int) -> np.ndarray:
    line = s.ema(f) - s.ema(sl)
    return line - ema(line, g)


def _dmi_adx(s: Series, p: int) -> np.ndarray:
    def f() -> np.ndarray:
        up = np.diff(s.h, prepend=s.h[0])
        dn = -np.diff(s.l, prepend=s.l[0])
        plus = wilder(np.where((up > dn) & (up > 0), up, 0.0), p)
        minus = wilder(np.where((dn > up) & (dn > 0), dn, 0.0), p)
        atr = s.atr(p)
        with np.errstate(divide="ignore", invalid="ignore"):
            pdi = np.where(atr > 0, 100 * plus / atr, 0.0)
            mdi = np.where(atr > 0, 100 * minus / atr, 0.0)
            dx = np.where(pdi + mdi > 0, 100 * np.abs(pdi - mdi) / (pdi + mdi), 0.0)
        return wilder(dx, p)
    return s.memo(f"adx{p}", f)


# ── direction ─────────────────────────────────────────────────────────────────

def dir_emax(s, f, sl):
    return _sign_state(s.ema(f) - s.ema(sl), sl)


def dir_st(s, p, m):
    return _sign_state(_supertrend_dir(s, p, m).astype(float), p * 3)


def dir_macd(s, f, sl, g):
    return _sign_state(_macd_hist(s, f, sl, g), sl + g)


def dir_thrust(s, n):
    up = (s.c > s.o) & (s.c > shift(s.c))
    dn = (s.c < s.o) & (s.c < shift(s.c))
    u = sma(up.astype(float), n) > 1 - 0.5 / n
    d = sma(dn.astype(float), n) > 1 - 0.5 / n
    return _state(u, d)


def dir_reclaim(s, p):
    e, c = s.ema(p), s.c
    pc, pe = shift(c), shift(e)
    out = _ev((pc < pe) & (c > e), (pc > pe) & (c < e))
    out[:p] = 0
    return out


# ── move ──────────────────────────────────────────────────────────────────────

def move_impulse(s, n, mult):
    a = s.atr(14)
    m = s.c - shift_n(s.c, n)
    return _state(m > mult * a, m < -mult * a)


def shift_n(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if len(x) > n:
        out[n:] = x[:-n]
    return out


def move_cont(s, n, thr):
    """Pull-back inside a move: the n-bar change is up, the last quarter of it is down (and reverse)."""
    a, b = _roc(s, n), _roc(s, max(1, n // 4))
    return _state((a > thr) & (b < 0), (a < -thr) & (b > 0))


# ── active ────────────────────────────────────────────────────────────────────

def act_burst(s, mult):
    rng = s.h - s.l
    avg = shift(s.memo("rsma20", lambda: sma(rng, 20)))
    big = rng > mult * avg
    return _state(big & (s.c > s.o), big & (s.c < s.o))


def act_shift(s, a, b):
    rng = s.h - s.l
    fast, slow = sma(rng, a), sma(rng, b)
    r = _roc(s, a // 2)
    live = fast > 1.2 * slow
    return _state(live & (r > 0), live & (r < 0))


def act_hf(s, n):
    a = s.atr(14)
    d = s.c - shift_n(s.c, n)
    big = np.abs(d) > 0.9 * a * np.sqrt(n / 3.0)
    return _state(big & (d > 0), big & (d < 0))


def act_chop(s, p, rsi_p):
    quiet = _dmi_adx(s, p) < 18
    r = s.rsi(rsi_p)
    out = _state(quiet & (r < 30), quiet & (r > 70))
    out[:p * 3] = 0
    return out


# ── classic sources ───────────────────────────────────────────────────────────

def cross_emax(s, f, sl):
    return sig_emax(s, f, sl)


def macd_cross(s, f, sl, g):
    h = _macd_hist(s, f, sl, g)
    ph = shift(h)
    out = _ev((h > 0) & (ph <= 0), (h < 0) & (ph >= 0))
    out[:sl + g] = 0
    return out


def rsi_rev(s, p, lo):
    r = s.rsi(p)
    pr = shift(r)
    out = _ev((r > lo) & (pr <= lo), (r < 100 - lo) & (pr >= 100 - lo))
    out[:p * 3] = 0
    return out


def bb_bounce(s, p, m):
    mid = s.memo(f"sma{p}", lambda: sma(s.c, p))
    sd = s.memo(f"std{p}", lambda: rolling_std(s.c, p))
    up, lo = mid + m * sd, mid - m * sd
    pc = shift(s.c)
    return _ev((pc < shift(lo)) & (s.c > lo), (pc > shift(up)) & (s.c < up))


def st_flip(s, p, m):
    d = _supertrend_dir(s, p, m)
    out = np.zeros(s.n, np.int8)
    flip = d[1:] != d[:-1]
    out[1:][flip] = d[1:][flip]
    out[:p * 3] = 0
    return out


def cci_state(s, p, lvl):
    tp = (s.h + s.l + s.c) / 3.0
    mean = sma(tp, p)
    dev = np.full(s.n, np.nan)
    if s.n >= p:
        win = np.lib.stride_tricks.sliding_window_view(tp, p)
        dev[p - 1:] = np.abs(win - mean[p - 1:, None]).mean(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        x = np.where(dev > 0, (tp - mean) / (0.015 * dev), 0.0)
    return _state(x > lvl, x < -lvl)


def aroon(s, p):
    out_u = np.full(s.n, np.nan)
    out_d = np.full(s.n, np.nan)
    if s.n > p:
        hw = np.lib.stride_tricks.sliding_window_view(s.h, p + 1)
        lw = np.lib.stride_tricks.sliding_window_view(s.l, p + 1)
        out_u[p:] = hw[:, ::-1].argmax(axis=1)
        out_d[p:] = lw[:, ::-1].argmin(axis=1)
    return _state(out_u < out_d, out_d < out_u)


def willr(s, p, lvl):
    hi, lo = _hi(s, p), _lo(s, p)
    with np.errstate(divide="ignore", invalid="ignore"):
        x = np.where(hi > lo, (hi - s.c) / (hi - lo) * -100.0, np.nan)
    px = shift(x)
    return _ev((x > -lvl) & (px <= -lvl), (x < lvl - 100) & (px >= lvl - 100))


def ema_slope(s, p):
    e = s.ema(p)
    return _sign_state(e - shift(e), p)


def keltner(s, p, m):
    e, a = s.ema(p), s.atr(p)
    return _state(s.c > e + m * a, s.c < e - m * a)


def stoch_rsi(s, p, lvl):
    r = s.rsi(p)
    hi = rolling_max(r, p)
    lo = rolling_min(r, p)
    with np.errstate(divide="ignore", invalid="ignore"):
        k = np.where(hi > lo, (r - lo) / (hi - lo) * 100.0, np.nan)
    pk = shift(k)
    out = _ev((k > lvl) & (pk <= lvl), (k < 100 - lvl) & (pk >= 100 - lvl))
    out[:p * 4] = 0
    return out


def adx_dmi(s, p, lvl):
    up = _dmi_adx(s, p) > lvl
    m = s.c - shift_n(s.c, p)
    out = _state(up & (m > 0), up & (m < 0))
    out[:p * 3] = 0
    return out


def vol_break(s, n, mult):
    vol = shift(s.memo(f"vsma{n}", lambda: sma(s.v, n)))
    big = s.v > mult * vol
    return _state(big & (s.c > shift(_hi(s, n))), big & (s.c < shift(_lo(s, n))))


def trix(s, p):
    e = ema(ema(s.ema(p), p), p)
    return _sign_state(e - shift(e), p * 3)


# source: (indication kind, family, fn, short params, medium params, long params)
SOURCES: Dict[str, Tuple[str, str, Callable, tuple, tuple, tuple]] = {
    "dir-emax": ("direction", "follow", dir_emax, (5, 13), (12, 26), (20, 50)),
    "dir-st": ("direction", "follow", dir_st, (7, 2), (14, 3), (21, 5)),
    "dir-vwap": ("direction", "follow", sig_vwapside, (30,), (120,), (240,)),
    "dir-macd": ("direction", "follow", dir_macd, (8, 21, 5), (12, 26, 9), (19, 39, 9)),
    "dir-thrust": ("direction", "follow", dir_thrust, (3,), (4,), (5,)),
    "dir-reclaim": ("direction", "follow", dir_reclaim, (21,), (50,), (100,)),
    "move-impulse": ("move", "follow", move_impulse, (4, 1.2), (10, 2.0), (20, 2.5)),
    "move-swing": ("move", "follow", sig_swing, (8,), (16,), (32,)),
    "move-cont": ("move", "follow", move_cont, (6, 0.003), (12, 0.006), (32, 0.012)),
    "act-burst": ("active", "follow", act_burst, (1.5,), (1.8,), (2.5,)),
    "act-shift": ("active", "follow", act_shift, (10, 30), (20, 60), (40, 120)),
    "act-hf": ("active", "follow", act_hf, (3,), (5,), (8,)),
    "act-chop": ("active", "fade", act_chop, (10, 5), (14, 7), (20, 14)),
    "ema-cross": ("signal", "follow", cross_emax, (9, 21), (21, 55), (50, 100)),
    "macd-cross": ("signal", "follow", macd_cross, (8, 21, 5), (12, 26, 9), (19, 39, 9)),
    "rsi-reversal": ("signal", "fade", rsi_rev, (7, 15), (14, 25), (21, 30)),
    "rsi-momentum": ("signal", "follow", sig_rsimom, (14, 20), (21, 20), (21, 25)),
    "rsi-state": ("signal", "follow", sig_rsistate, (7, 80, 20), (14, 75, 25), (21, 70, 30)),
    "bollinger": ("signal", "fade", bb_bounce, (20, 2.0), (20, 2.5), (50, 2.0)),
    "supertrend": ("signal", "follow", st_flip, (7, 2), (14, 4), (28, 6)),
    "donchian": ("signal", "follow", sig_donch, (10,), (20,), (55,)),
    "cci": ("signal", "follow", cci_state, (14, 100), (20, 200), (40, 200)),
    "aroon": ("signal", "follow", aroon, (14,), (25,), (50,)),
    "williams-r": ("signal", "fade", willr, (14, 90), (28, 80), (50, 80)),
    "ema-slope": ("signal", "follow", ema_slope, (20,), (100,), (200,)),
    "zscore": ("signal", "fade", sig_zscore, (20, 2.0), (50, 2.5), (100, 2.5)),
    "ichimoku": ("signal", "follow", sig_ichi, (9, 26, 52, False), (20, 60, 120, False), (30, 90, 180, False)),
    "ichi-cloud": ("signal", "follow", sig_ichi, (9, 26, 52, True), (20, 60, 120, True), (30, 90, 180, True)),
    "hma": ("signal", "follow", sig_hma, (16,), (55,), (100,)),
    "keltner": ("signal", "follow", keltner, (20, 1.5), (20, 2.0), (50, 2.5)),
    "stoch-rsi": ("signal", "follow", stoch_rsi, (14, 20), (14, 10), (21, 10)),
    "adx": ("signal", "follow", adx_dmi, (14, 20), (14, 30), (28, 25)),
    "vol-break": ("signal", "follow", vol_break, (20, 2.0), (55, 2.0), (100, 3.0)),
    "trix": ("signal", "follow", trix, (9,), (15,), (30,)),
}


def register() -> None:
    for name, (_kind, family, fn, *params) in SOURCES.items():
        for rng, p in zip(RANGES, params):
            SIGNALS[f"{name}:{SUFFIX[rng]}"] = (family, lambda s, fn=fn, p=p: fn(s, *p))


def signals_of(rng: str, kinds: Tuple[str, ...] = ("direction", "move", "active", "signal", "cts-g")) -> List[str]:
    out = [f"{n}:{SUFFIX[rng]}" for n, v in SOURCES.items() if v[0] in kinds]
    out += signal_cts_g.signals_of(SUFFIX[rng]) if "cts-g" in kinds else []
    return [s for s in out if s in SIGNALS]


register()
drop_removed()
