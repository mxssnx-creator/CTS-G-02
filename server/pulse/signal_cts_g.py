#!/usr/bin/env python3
"""Indicator families of mxssnx-creator/CTS-G, branch Stable-02-01-03# (server/pulse/indication_lib.py),
computed over a whole series at once.

Same formulas, one deciding bar per row: a family returns +1 / -1 on a bar where the original
function answers on the window ending there. Registered in strategy_core.SIGNALS as
"g-<family>:s|m|l" with n = 8 / 21 / 55 (the branch's min / med / long ranges); an entry is the bar a
condition starts to hold. Only bars up to the deciding one are read.
"""
from __future__ import annotations

import math
from typing import Callable, Dict, Tuple

import numpy as np

from strategy_core import SIGNALS, Series, _onset, ema, rolling_max, rolling_min, rolling_std, shift, sma, wma

LENGTHS = {"s": 8, "m": 21, "l": 55}


def back(x: np.ndarray, k: int) -> np.ndarray:
    """x k bars ago (nan while unknown)."""
    if k == 0:
        return x
    out = np.full(len(x), np.nan)
    if len(x) > k:
        out[k:] = x[:-k]
    return out


def rsum(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        cs = np.concatenate([[0.0], np.cumsum(x)])
        out[n - 1:] = cs[n:] - cs[:-n]
    return out


def tr(s: Series) -> np.ndarray:
    def f() -> np.ndarray:
        pc = back(s.c, 1)
        pc[0] = s.c[0]
        out = np.maximum(s.h - s.l, np.maximum(np.abs(s.h - pc), np.abs(s.l - pc)))
        out[0] = s.h[0] - s.l[0]
        return out
    return s.memo("g_tr", f)


def A(s: Series, n: int) -> np.ndarray:
    """The branch's ATR: the plain mean of the newest n true ranges."""
    return s.memo(f"g_atr{n}", lambda: sma(tr(s), n))


def rsi(s: Series, n: int) -> np.ndarray:
    """Wilder RSI seeded with the mean of the first n moves, 50 before that."""
    def f() -> np.ndarray:
        out = [50.0] * s.n
        c = s.c.tolist()
        if s.n <= n:
            return np.array(out)
        g = l = 0.0
        for i in range(1, n + 1):
            d = c[i] - c[i - 1]
            g += max(d, 0.0)
            l += max(-d, 0.0)
        g /= n
        l /= n
        out[n] = (50.0 if g == 0 else 100.0) if l == 0 else 100.0 - 100.0 / (1 + g / l)
        for i in range(n + 1, s.n):
            d = c[i] - c[i - 1]
            g = (g * (n - 1) + (d if d > 0 else 0.0)) / n
            l = (l * (n - 1) + (-d if d < 0 else 0.0)) / n
            out[i] = (50.0 if g == 0 else 100.0) if l == 0 else 100.0 - 100.0 / (1 + g / l)
        return np.array(out)
    return s.memo(f"g_rsi{n}", f)


def hi(s: Series, n: int) -> np.ndarray:
    return s.memo(f"max{n}", lambda: rolling_max(s.h, n))


def lo(s: Series, n: int) -> np.ndarray:
    return s.memo(f"min{n}", lambda: rolling_min(s.l, n))


def div(a, b, other=0.0):
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(np.abs(b) > 0, a / b, other)


def out(long: np.ndarray, short: np.ndarray, warm: int) -> np.ndarray:
    ev = np.zeros(len(long), np.int8)
    ev[long] = 1
    ev[short] = -1
    ev[long & short] = 0
    ev[:warm] = 0
    return ev


def side_of(x: np.ndarray, cond: np.ndarray, warm: int) -> np.ndarray:
    return out(cond & (x > 0), cond & ~(x > 0), warm)


def sum_sq_about(x: np.ndarray, n: int, centre: np.ndarray) -> np.ndarray:
    """mean((x_i - centre_t)^2) over the newest n bars."""
    return rsum(x * x, n) / n - 2.0 * centre * rsum(x, n) / n + centre * centre


def band_k(n: int) -> float:
    return min(2.0, 0.7 * math.sqrt(max(1, n - 1)))


def arg_last(x: np.ndarray, n: int, largest: bool) -> np.ndarray:
    """Bars since the newest occurrence of the max (min) within the last n + 1 bars."""
    res = np.full(len(x), np.nan)
    if len(x) > n:
        win = np.lib.stride_tricks.sliding_window_view(x, n + 1)[:, ::-1]
        res[n:] = win.argmax(axis=1) if largest else win.argmin(axis=1)
    return res


# ── trend ─────────────────────────────────────────────────────────────────────

def f_ker(s, n):
    path = rsum(np.abs(np.diff(s.c, prepend=s.c[0])), n)
    move = s.c - back(s.c, n)
    er = div(np.abs(move), path)
    return side_of(move, (path > 0) & (er >= 0.35) & (np.abs(move) >= A(s, n)) & (A(s, n) > 0), n + 2)


def f_chop(s, n):
    rng = hi(s, n) - lo(s, n)
    with np.errstate(divide="ignore", invalid="ignore"):
        chop = 100.0 * np.log10(np.maximum(1e-12, rsum(tr(s), n) / rng)) / math.log10(n)
    move = s.c - back(s.c, n - 1)
    e = s.ema(n)
    ok = (rng > 0) & (chop <= 42.0) & (np.abs(move) > 0) & (np.where(move > 0, 1, -1) * (s.c - e) > 0)
    return side_of(move, ok, n + 2)


def f_aroon(s, n):
    up = 100.0 * (n - arg_last(s.h, n, True)) / n
    dn = 100.0 * (n - arg_last(s.l, n, False)) / n
    return out((up >= 70) & (dn <= 30), (dn >= 70) & (up <= 30), n + 2)


def f_vortex(s, n):
    vp = rsum(np.abs(s.h - np.nan_to_num(back(s.l, 1))), n)
    vm = rsum(np.abs(s.l - np.nan_to_num(back(s.h, 1))), n)
    t = rsum(tr(s), n)
    a, d = div(vp, t), div(vm, t)
    return out((a > 1.0) & (a > 1.1 * d), (d > 1.0) & (d > 1.1 * a), n + 2)


def f_adx(s, n):
    up = np.diff(s.h, prepend=s.h[0])
    dn = -np.diff(s.l, prepend=s.l[0])
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    t = tr(s)
    sp, sm, st = ema(pdm, 2 * n - 1), ema(mdm, 2 * n - 1), ema(t, 2 * n - 1)    # Wilder smoothing (k = 1/n)
    pi, mi = 100 * div(sp, st), 100 * div(sm, st)
    dx = 100 * np.abs(pi - mi) / np.maximum(1e-12, pi + mi)
    adx = sma(np.nan_to_num(dx), n)
    strong = adx >= 22
    return out(strong & (pi > mi * 1.15), strong & (mi > pi * 1.15), 2 * n + 2)


def f_kama(s, n):
    def f() -> np.ndarray:
        fast, slow = 2.0 / 3.0, 2.0 / 31.0
        move = np.abs(s.c - np.nan_to_num(back(s.c, n)))
        path = rsum(np.abs(np.diff(s.c, prepend=s.c[0])), n)
        sc = (div(move, path) * (fast - slow) + slow) ** 2
        c, a = s.c.tolist(), sc.tolist()
        res, k = [0.0] * s.n, c[0]
        for i in range(s.n):
            k = k + a[i] * (c[i] - k) if i >= n else c[i]
            res[i] = k
        return np.array(res)
    k = s.memo(f"g_kama{n}", f)
    slope = k - back(k, 2)
    a = A(s, n)
    return out((a > 0) & (s.c > k) & (slope > 0.1 * a), (a > 0) & (s.c < k) & (slope < -0.1 * a), n + 4)


def f_hull(s, n):
    def f() -> np.ndarray:
        half, m = max(2, n // 2), max(2, int(math.sqrt(n)))
        d = 2 * wma(s.c, half) - wma(s.c, n)
        res = np.full(s.n, np.nan)
        ok = np.flatnonzero(np.isfinite(d))
        if len(ok):
            res[ok[0]:] = wma(d[ok[0]:], m)
        return res
    h = s.memo(f"g_hull{n}", f)
    a = A(s, n)
    s1, s0 = h - back(h, 1), back(h, 1) - back(h, 2)
    return out((a > 0) & (s1 > 0.05 * a) & (s0 <= 0.0), (a > 0) & (s1 < -0.05 * a) & (s0 >= 0.0), n + 6)


def f_ribbon(s, n):
    a, m, sl = s.ema(max(2, n // 2)), s.ema(n), s.ema(2 * n)
    sp = div(a - sl, A(s, n))
    return out((a > m) & (m > sl) & (sp >= 0.5), (a < m) & (m < sl) & (sp <= -0.5), 2 * n + 2)


def f_macdh(s, n):
    fast, sg = max(2, n // 2), max(2, n // 2)
    macd = s.ema(fast) - s.ema(n)
    h = macd - ema(macd, sg)
    a = A(s, n)
    ph = back(h, 1)
    return out((a > 0) & (ph <= 0) & (h > 0) & (h > 0.04 * a), (a > 0) & (ph >= 0) & (h < 0) & (-h > 0.04 * a), 2 * n + 4)


def f_roc(s, n):
    r = div(s.c, back(s.c, n)) - 1.0
    r2 = div(s.c, back(s.c, max(2, n // 2))) - 1.0
    a = div(A(s, n), s.c)
    return out((a > 0) & (r > 0.8 * a) & (r2 * 2.0 > r) & (r > 0),
               (a > 0) & (r < -0.8 * a) & (r2 * 2.0 < r) & (r < 0), n + 2)


def f_rsimom(s, n):
    r = rsi(s, n)
    p = back(r, 1)
    return out((p <= 55) & (r > 55) & (r > p), (p >= 45) & (r < 45) & (r < p), n + 3)


def f_hhhl(s, n):
    ph, pl = back(s.h, 1), back(s.l, 1)
    hh, hl = rsum((s.h > ph).astype(float), n), rsum((s.l > pl).astype(float), n)
    lh, ll = rsum((s.h < ph).astype(float), n), rsum((s.l < pl).astype(float), n)
    return out((hh >= 0.6 * n) & (hl >= 0.6 * n), (lh >= 0.6 * n) & (ll >= 0.6 * n), n + 2)


def f_lastpart(s, n):
    m = max(6, n)
    k = m // 3
    late = s.c - back(s.c, k)
    early = (back(s.c, k) - back(s.c, m)) * (k / float(m - k))
    a = A(s, n)
    ok = (a > 0) & (np.abs(late) >= a) & (late * early > 0) & (np.abs(late) >= 1.5 * np.abs(early))
    return side_of(late, ok, m + 2)


def f_fibpb(s, n):
    m = max(8, 2 * n)
    if s.n < m + 2:
        return np.zeros(s.n, np.int8)
    hw = np.lib.stride_tricks.sliding_window_view(s.h, m)
    lw = np.lib.stride_tricks.sliding_window_view(s.l, m)
    ih, il = np.zeros(s.n, int), np.zeros(s.n, int)
    top, bot = np.full(s.n, np.nan), np.full(s.n, np.nan)
    ih[m - 1:], il[m - 1:] = hw.argmax(axis=1), lw.argmin(axis=1)       # first occurrence, as list.index
    top[m - 1:], bot[m - 1:] = hw.max(axis=1), lw.min(axis=1)
    a = A(s, n)
    size = top - bot
    big = (a > 0) & (size >= 2.0 * a)
    ret_up, ret_dn = div(top - s.c, size), div(s.c - bot, size)
    pc = back(s.c, 1)
    long = big & (il < ih) & (ih < m - 2) & (ret_up >= 0.38) & (ret_up <= 0.62) & (s.c > pc)
    short = big & (ih < il) & (il < m - 2) & (ret_dn >= 0.38) & (ret_dn <= 0.62) & (s.c < pc)
    return out(long, short, m + 2)


def f_ha(s, n):
    def f() -> np.ndarray:
        hc = ((s.o + s.h + s.l + s.c) / 4.0).tolist()
        res = [(float(s.o[0]) + float(s.c[0])) / 2.0]
        for i in range(1, s.n):
            res.append((res[-1] + hc[i - 1]) / 2.0)
        return np.array(res)
    ho = s.memo("g_hao", f)
    hc = (s.o + s.h + s.l + s.c) / 4.0
    up_bar = (hc > ho) & (s.l >= ho - (s.h - s.l) * 0.05)
    dn_bar = (hc < ho) & (s.h <= ho + (s.h - s.l) * 0.05)
    up3 = rsum(up_bar.astype(float), 3) == 3
    dn3 = rsum(dn_bar.astype(float), 3) == 3
    return out(up3 & (back(hc, 3) <= back(ho, 3)), dn3 & (back(hc, 3) >= back(ho, 3)), n + 5)


def f_psar(s, n):
    def f() -> np.ndarray:
        h, l = s.h.tolist(), s.l.tolist()
        ev = np.zeros(s.n, np.int8)
        bull, sar, ep, af = True, l[0], h[0], 0.02
        for i in range(1, s.n):
            sar = sar + af * (ep - sar)
            if bull:
                sar = min(sar, l[i - 1], l[i - 2] if i > 1 else l[i - 1])
                if l[i] < sar:
                    bull, sar, ep, af = False, ep, l[i], 0.02
                    ev[i] = -1
                    continue
                if h[i] > ep:
                    ep, af = h[i], min(0.2, af + 0.02)
            else:
                sar = max(sar, h[i - 1], h[i - 2] if i > 1 else h[i - 1])
                if h[i] > sar:
                    bull, sar, ep, af = True, ep, h[i], 0.02
                    ev[i] = 1
                    continue
                if l[i] < ep:
                    ep, af = l[i], min(0.2, af + 0.02)
        return ev
    ev = s.memo("g_psar", f).copy()
    held = ev.copy()                                    # the flip answers on its bar and the next
    held[1:] = np.where(ev[1:] != 0, ev[1:], ev[:-1])
    held[:n + 6] = 0
    return held


def f_ichi(s, n):
    k = 2 * n
    ten = (hi(s, n) + lo(s, n)) / 2.0
    kij = (hi(s, k) + lo(s, k)) / 2.0
    t0, k0 = back(ten, 1), back(kij, 1)
    return out((t0 <= k0) & (ten > kij) & (s.c > kij), (t0 >= k0) & (ten < kij) & (s.c < kij), k + 3)


def f_cci(s, n):
    tp = (s.h + s.l + s.c) / 3.0
    mean = sma(tp, n)
    dev = np.full(s.n, np.nan)
    if s.n >= n:
        win = np.lib.stride_tricks.sliding_window_view(tp, n)
        dev[n - 1:] = np.abs(win - mean[n - 1:, None]).mean(axis=1)
    x = div(tp - mean, 0.015 * dev)
    p = back(x, 1)
    return out((p <= 100) & (x > 100), (p >= -100) & (x < -100), n + 3)


def f_supertrend(s, n):
    def f() -> np.ndarray:
        t = tr(s)
        atr = sma(t, n).tolist()
        h, l, c = s.h.tolist(), s.l.tolist(), s.c.tolist()
        ev = np.zeros(s.n, np.int8)
        up = dn = None
        trend = 0
        for i in range(n, s.n):
            mid = (h[i] + l[i]) / 2.0
            bu, bl = mid + 3.0 * atr[i], mid - 3.0 * atr[i]
            pc = c[i - 1]
            up = bu if up is None or bu < up or pc > up else up
            dn = bl if dn is None or bl > dn or pc < dn else dn
            prev = trend
            if trend >= 0 and c[i] < dn:
                trend = -1
            elif trend <= 0 and c[i] > up:
                trend = 1
            if prev and trend != prev:
                ev[i] = trend
        return ev
    ev = s.memo(f"g_st{n}", f).copy()
    ev[:n + 3] = 0
    return ev


def f_trix(s, n):
    e3 = ema(ema(s.ema(n), n), n)
    r = div(e3 - back(e3, 1), back(e3, 1))
    p = back(r, 1)
    return out((p <= 0.0) & (r > 0), (p >= 0.0) & (r < 0), n + 3)


def f_tsi(s, n):
    m = np.diff(s.c, prepend=s.c[0])
    k = max(2, n // 2)
    ds = ema(ema(m, n), k)
    da = ema(ema(np.abs(m), n), k)
    t = 100.0 * div(ds, da)
    sig = ema(t, max(2, n // 3))
    pt, ps = back(t, 1), back(sig, 1)
    return out((pt <= ps) & (t > sig) & (t < 0), (pt >= ps) & (t < sig) & (t > 0), n + 5)


def f_elder(s, n):
    e = s.ema(n)
    bear, bull = s.l - e, s.h - e
    pe = back(e, 1)
    pbear, pbull = back(s.l, 1) - pe, back(s.h, 1) - pe
    return out((e > pe) & (bear < 0) & (bear > pbear), (e < pe) & (bull > 0) & (bull < pbull), n + 3)


def f_emax(s, n):
    f, sl = s.ema(max(2, n // 2)), s.ema(n)
    pf_, ps = back(f, 1), back(sl, 1)
    return out((pf_ <= ps) & (f > sl), (pf_ >= ps) & (f < sl), n + 2)


def f_rsireg(s, n):
    r = rsi(s, n)
    low = back(rolling_min(r, n), 1)
    high = back(rolling_max(r, n), 1)
    p = back(r, 1)
    return out((p < 60.0) & (r >= 60.0) & (low > 40.0), (p > 40.0) & (r <= 40.0) & (high < 60.0), 2 * n + 4)


# ── price state ───────────────────────────────────────────────────────────────

def _price_window(s, n):
    def f():
        c = s.c
        peak, trough = rolling_max(c, n), rolling_min(c, n)
        dd = np.nan_to_num(1 - c / peak)
        du = np.nan_to_num(c / trough - 1)
        k = max(1, min(max(1, n // 4), n - 1))
        move = c - back(c, n - 1)
        path = rsum(np.abs(np.diff(c, prepend=c[0])), n - 1)
        return {"dd": dd, "du": du, "ulcer": np.sqrt(sma(dd * dd, n)), "short": np.sqrt(sma(du * du, n)),
                "last": c / back(c, k) - 1, "prior": back(c, k) / back(c, n - 1) - 1,
                "ddc": dd - back(dd, 1), "duc": du - back(du, 1), "eff": np.nan_to_num(div(np.abs(move), path))}
    return f()


# ── breakout ──────────────────────────────────────────────────────────────────

def f_donch(s, n):
    top, bot = back(hi(s, n), 1), back(lo(s, n), 1)
    loc = div(s.c - s.l, s.h - s.l, 0.5)
    a = back(A(s, n), 1)
    return out((a > 0) & (s.c > top) & (loc >= 0.6), (a > 0) & (s.c < bot) & (loc <= 0.4), n + 2)


def f_bbb(s, n):
    m, sd = sma(s.c, n), rolling_std(s.c, n)
    k = band_k(n)
    wide = (sd > 0) & (sd > back(sd, 3))
    pc, pm, psd = back(s.c, 1), back(m, 1), back(sd, 1)
    return out(wide & (s.c > m + k * sd) & (pc <= pm + k * psd), wide & (s.c < m - k * sd) & (pc >= pm - k * psd), n + 4)


def f_kelt(s, n):
    e = s.ema(n)
    a = back(A(s, n), 1)
    pc, pe = back(s.c, 1), back(e, 1)
    return out((a > 0) & (s.c > e + 1.5 * a) & (pc <= pe + 1.5 * a), (a > 0) & (s.c < e - 1.5 * a) & (pc >= pe - 1.5 * a), n + 3)


def f_nr(s, n):
    rng = s.h - s.l
    narrow = back(rng, 1) <= back(rolling_min(rng, n), 1) + 1e-12
    return out(narrow & (s.c > back(s.h, 1)), narrow & (s.c < back(s.l, 1)), n + 3)


def f_inside(s, n):
    mh, ml = back(s.h, 2), back(s.l, 2)
    ins = (back(s.h, 1) <= mh) & (back(s.l, 1) >= ml)
    return out(ins & (s.c > mh), ins & (s.c < ml), max(4, n // 2) + 3)


def f_pivot(s, n):
    h, l, c = back(hi(s, n), n + 1), back(lo(s, n), n + 1), back(s.c, n + 1)
    p = (h + l + c) / 3.0
    r1, s1 = 2 * p - l, 2 * p - h
    y = back(s.c, 1)
    return out((s.c > r1) & (r1 >= y), (s.c < s1) & (s1 <= y), 2 * n + 2)


def f_atrx(s, n):
    h = max(2, n // 2)
    short, long_ = A(s, h), A(s, 2 * n)
    mv = s.c - back(s.c, h)
    ok = (long_ > 0) & (div(short, long_) >= 1.3) & (np.abs(mv) >= A(s, n))
    return side_of(mv, ok, 2 * n + 2)


def f_rvol(s, n):
    avg = back(sma(s.v, n), 1)
    body = np.abs(s.c - s.o)
    ok = (avg > 0) & (s.v >= 2.0 * avg) & (s.h > s.l) & (body >= 0.5 * (s.h - s.l))
    return side_of(s.c - s.o, ok, n + 2)


def f_maru(s, n):
    body = div(np.abs(s.c - s.o), s.h - s.l)
    up = rsum(((s.c > s.o) & (body >= 0.6)).astype(float), 3) == 3
    dn = rsum(((s.c < s.o) & (body >= 0.6)).astype(float), 3) == 3
    return out(up & (s.c > back(s.c, 2)), dn & (s.c < back(s.c, 2)), n + 3)


def f_squeeze(s, n):
    m, sd = sma(s.c, n), rolling_std(s.c, n)
    inside = (2.0 * sd < 1.5 * A(s, n)).astype(float)
    released = (np.nan_to_num(back(inside, 1)) > 0) & (inside == 0)
    return out(released & (s.c > m), released & (s.c < m), n + 3)


# ── reversion ─────────────────────────────────────────────────────────────────

def f_rsirev(s, n):
    r = rsi(s, n)
    low = np.minimum(back(r, 1), back(r, 2))
    high = np.maximum(back(r, 1), back(r, 2))
    pc, pr = back(s.c, 1), back(r, 1)
    return out((low <= 20) & (s.c > pc) & (r > pr), (high >= 80) & (s.c < pc) & (r < pr), n + 3)


def f_stoch(s, n):
    k = np.where(hi(s, n) > lo(s, n), 100.0 * div(s.c - lo(s, n), hi(s, n) - lo(s, n)), 50.0)
    d = rsum(k, 3) / 3.0
    dp = back(d, 1)
    pk = back(k, 1)
    return out((pk <= dp) & (k > d) & (k < 30), (pk >= dp) & (k < d) & (k > 70), n + 5)


def f_bbrev(s, n):
    m, sd = back(sma(s.c, n), 1), back(rolling_std(s.c, n), 1)
    k = band_k(n)
    pc = back(s.c, 1)
    return out((sd > 0) & (pc < m - k * sd) & (s.c > pc), (sd > 0) & (pc > m + k * sd) & (s.c < pc), n + 2)


def f_mfi(s, n):
    tp = (s.h + s.l + s.c) / 3.0
    flow = tp * s.v
    d = tp - np.nan_to_num(back(tp, 1))
    pos = rsum(np.where(d > 0, flow, 0.0), n)
    neg = rsum(np.where(d < 0, flow, 0.0), n)
    up_count = rsum(((d > 0) & (flow > 0)).astype(float), n)
    dn_count = rsum(((d < 0) & (flow > 0)).astype(float), n)
    m = np.where(dn_count > 0, 100.0 - 100.0 / (1 + div(pos, neg)), np.where(up_count > 0, 100.0, 50.0))
    p = back(m, 1)
    return out((p < 20) & (m > p), (p > 80) & (m < p), n + 3)


def f_vwapz(s, n):
    tp = (s.h + s.l + s.c) / 3.0
    vs = rsum(s.v, n)
    vw = div(rsum(tp * s.v, n), vs, np.nan)
    with np.errstate(invalid="ignore"):
        sd = np.sqrt(np.maximum(sum_sq_about(s.c, n, vw), 0.0))
    pc = back(s.c, 1)
    z = div(pc - vw, sd)
    k = band_k(n)
    ok = (vs > 0) & (sd > 0)
    return out(ok & (z <= -k) & (s.c > pc), ok & (z >= k) & (s.c < pc), n + 2)


def f_zrev(s, n):
    m, sd = back(sma(s.c, n), 1), back(rolling_std(s.c, n), 1)
    z = div(s.c - m, sd)
    return out((sd > 0) & (z <= -2.5), (sd > 0) & (z >= 2.5), n + 2)


def f_willr(s, n):
    r = np.where(hi(s, n) > lo(s, n), -100.0 * div(hi(s, n) - s.c, hi(s, n) - lo(s, n)), -50.0)
    p = back(r, 1)
    return out((p < -80.0) & (r >= -80.0), (p > -20.0) & (r <= -20.0), n + 2)


def f_stochrsi(s, n):
    r = rsi(s, n).copy()
    top, bot = rolling_max(r, n), rolling_min(r, n)
    k = np.where(top > bot, 100.0 * div(r - bot, top - bot), 50.0)
    d = rsum(k, 3) / 3.0
    dp, pk = back(d, 1), back(k, 1)
    return out((pk <= dp) & (k > d) & (k < 30), (pk >= dp) & (k < d) & (k > 70), 2 * n + 6)


def f_rsidiv(s, n):
    r = rsi(s, 14)
    h = n // 2
    cur_lo, cur_hi = rolling_min(s.c, h), rolling_max(s.c, h)
    old_lo, old_hi = back(rolling_min(s.c, n - h), h), back(rolling_max(s.c, n - h), h)
    cr_lo, cr_hi = rolling_min(r, h), rolling_max(r, h)
    or_lo, or_hi = back(rolling_min(r, n - h), h), back(rolling_max(r, n - h), h)
    pc = back(s.c, 1)
    return out((cur_lo < old_lo) & (cr_lo > or_lo) & (s.c > pc), (cur_hi > old_hi) & (cr_hi < or_hi) & (s.c < pc),
               max(2 * n, 30))


def f_rsishort(s, n):
    r = rsi(s, 2)
    m = sma(s.c, n)
    return out((r < 10.0) & (s.c > m), (r > 90.0) & (s.c < m), n + 5)


def f_ibs(s, n):
    x = div(s.c - s.l, s.h - s.l, np.nan)
    m = sma(s.c, n)
    return out((x < 0.2) & (s.c > m), (x > 0.8) & (s.c < m), n + 2)


# ── volume and flow ───────────────────────────────────────────────────────────

def f_obv(s, n):
    d = np.sign(np.diff(s.c, prepend=s.c[0]))
    obv = np.cumsum(d * s.v)
    e = ema(obv, n)
    tot = rsum(s.v, n)
    sl = div(obv - back(obv, n), tot)
    pc = back(s.c, n)
    return out((tot > 0) & (obv > e) & (sl > 0.25) & (s.c > pc), (tot > 0) & (obv < e) & (sl < -0.25) & (s.c < pc), n + 3)


def f_cmf(s, n):
    mf = div((s.c - s.l) - (s.h - s.c), s.h - s.l)
    a = div(rsum(mf * s.v, n), rsum(s.v, n))
    p = back(a, 1)
    return out((a > 0.15) & (a > p), (a < -0.15) & (a < p), n + 3)


def f_udvol(s, n):
    d = s.c - s.o
    up = rsum(np.where(d > 0, s.v, 0.0), n)
    dn = rsum(np.where(d < 0, s.v, 0.0), n)
    dn_count = rsum(((d < 0) & (s.v > 0)).astype(float), n)
    r = np.where(dn_count > 0, div(up, dn), 9.0)
    pc = back(s.c, n - 1)
    ok = np.nan_to_num(up + dn) > 0
    return out(ok & (r >= 1.8) & (s.c > pc), ok & (r <= 0.55) & (s.c < pc), n + 2)


def f_closeloc(s, n):
    a = rsum(div(s.c - s.l, s.h - s.l, 0.5), n) / n
    pc = back(s.c, n - 1)
    return out((a >= 0.68) & (s.c > pc), (a <= 0.32) & (s.c < pc), n + 2)


def f_ddresume(s, n):
    v = _price_window(s, n)
    a = div(A(s, n), s.c)
    long = (a > 0) & (v["prior"] > a) & (v["last"] > 0) & (v["ddc"] < 0) & (v["dd"] >= 0.25 * a) & (v["dd"] <= 2.5 * a)
    short = (a > 0) & (v["prior"] < -a) & (v["last"] < 0) & (v["duc"] < 0) & (v["du"] >= 0.25 * a) & (v["du"] <= 2.5 * a)
    return out(long, short, 2 * n - 1)


def f_ddpressure(s, n):
    v = _price_window(s, n)
    a = div(A(s, n), s.c)
    ok = (a > 0) & (v["eff"] >= 0.3)
    short = ok & (v["dd"] > 2 * a) & (v["ulcer"] > a) & (v["last"] < -0.5 * a)
    long = ok & ~short & (v["du"] > 2 * a) & (v["short"] > a) & (v["last"] > 0.5 * a)
    return out(long, short, 2 * n - 1)


# ── micro tactics ─────────────────────────────────────────────────────────────

def f_sweep(s, n):
    bot, top = back(lo(s, n), 1), back(hi(s, n), 1)
    a = A(s, n)
    return out((a > 0) & (s.l < bot) & (s.c > bot) & (s.c > s.o), (a > 0) & (s.h > top) & (s.c < top) & (s.c < s.o), n + 2)


def f_wickrev(s, n):
    rng = s.h - s.l
    a = back(A(s, n), 1)
    ok = (rng > 0) & (a > 0) & (rng >= a)
    low_w = div(np.minimum(s.o, s.c) - s.l, rng)
    up_w = div(s.h - np.maximum(s.o, s.c), rng)
    loc = div(s.c - s.l, rng)
    return out(ok & (low_w >= 0.6) & (loc >= 0.6), ok & (up_w >= 0.6) & (loc <= 0.4), n + 2)


def _burst(s, n):
    ret = np.nan_to_num(div(s.c, back(s.c, 1)) - 1.0)
    sd = back(rolling_std(ret, n), 1)
    z = div(ret, sd)
    mv = back(sma(s.v, n), 1)
    return z, div(s.v, mv), sd > 0


def f_burstfade(s, n):
    z, vr, ok = _burst(s, n)
    return out(ok & (z <= -3.0) & (vr < 1.5), ok & (z >= 3.0) & (vr < 1.5), n + 3)


def f_burstgo(s, n):
    z, vr, ok = _burst(s, n)
    ok = ok & (np.abs(z) >= 2.5) & (vr >= 1.5)
    return side_of(z, ok, n + 3)


def f_exhaust(s, n):
    k = max(3, n // 2)
    a = back(A(s, n), 1)
    pc = back(s.c, 1)
    step_dn = (s.c < pc).astype(float)
    step_up = (s.c > pc).astype(float)
    down = np.nan_to_num(back(rsum(step_dn, k), 1)) == k
    up = np.nan_to_num(back(rsum(step_up, k), 1)) == k
    move = np.abs(pc - back(s.c, k + 1))
    ok = (a > 0) & (move >= 1.5 * a)
    return out(ok & down & (s.c > pc), ok & up & (s.c < pc), k + n + 2)


def f_momchg(s, n):
    k = max(2, n // 2)
    m1 = s.c - back(s.c, k)
    m0 = back(s.c, k) - back(s.c, 2 * k)
    a = back(A(s, n), 1)
    acc = m1 - m0
    return out((a > 0) & (m1 > 0) & (m0 > 0) & (acc >= 0.5 * a), (a > 0) & (m1 < 0) & (m0 < 0) & (-acc >= 0.5 * a), 2 * k + n + 2)


def f_volclimax(s, n):
    rng = s.h - s.l
    mv = back(sma(s.v, n), 1)
    ok = (rng > 0) & (mv > 0) & (s.v >= 3.0 * mv)
    drift = back(s.c, 1) - back(s.c, n)
    loc = div(s.c - s.l, rng)
    return out(ok & (drift < 0) & (loc >= 0.6), ok & (drift > 0) & (loc <= 0.4), n + 2)


def f_vwapx(s, n):
    tp = (s.h + s.l + s.c) / 3.0
    pv, vs = back(rsum(tp * s.v, n), 1), back(rsum(s.v, n), 1)
    v = div(pv, vs, np.nan)
    a = A(s, n)
    c0 = back(s.c, 1)
    ok = (vs > 0) & (s.v >= vs / n) & (a > 0)
    return out(ok & (c0 <= v) & (v < s.c), ok & (c0 >= v) & (v > s.c), n + 3)


def f_mpull(s, n):
    fast, slow = s.ema(n), s.ema(3 * n)
    c1, c2 = back(s.c, 1), back(s.c, 2)
    return out((fast > slow) & (c1 < c2) & (s.c > c1) & (s.c > fast * 0.998),
               (fast < slow) & (c1 > c2) & (s.c < c1) & (s.c < fast * 1.002), 3 * n + 3)


def f_trendpb(s, n):
    k = max(2, n // 3)
    a = back(A(s, n), 1)
    lead = back(s.c, k) - back(s.c, k + n)
    top, bot = back(rolling_max(s.h, k), 1), back(rolling_min(s.l, k), 1)
    low_k, high_k = bot, top
    pb_up = top - low_k
    pb_dn = high_k - bot
    pc = back(s.c, 1)
    long = (a > 0) & (lead >= 1.5 * a) & (pb_up >= 0.4 * a) & (pb_up <= 1.5 * a) & (s.c > pc) & (s.c > top - pb_up * 0.5)
    short = (a > 0) & (lead <= -1.5 * a) & (pb_dn >= 0.4 * a) & (pb_dn <= 1.5 * a) & (s.c < pc) & (s.c < bot + pb_dn * 0.5)
    return out(long, short, 2 * n + 2)


def f_trendflag(s, n):
    m = k = max(3, n // 2)
    a = back(A(s, n), k + 1)
    imp = back(s.c, k) - back(s.c, k + m)
    top, bot = back(rolling_max(s.h, k), 1), back(rolling_min(s.l, k), 1)
    ok = (a > 0) & (np.abs(imp) >= 2.0 * a) & (top - bot <= 0.6 * np.abs(imp))
    return out(ok & (imp > 0) & (s.c > top), ok & (imp < 0) & (s.c < bot), m + k + n + 2)


def f_brkvol(s, n):
    top, bot = back(hi(s, n), 1), back(lo(s, n), 1)
    mv = back(sma(s.v, n), 1)
    rng = s.h - s.l
    ok = (mv > 0) & (rng > 0) & (s.v >= 1.5 * mv)
    pos = div(s.c - s.l, rng)
    return out(ok & (s.c > top) & (pos >= 0.75), ok & (s.c < bot) & (pos <= 0.25), n + 2)


def f_brkretest(s, n):
    k = max(3, n // 2)
    a = back(A(s, n), 1)
    top = back(hi(s, n), k + 1)
    bot = back(lo(s, n), k + 1)
    pc = back(s.c, 1)
    prior_max_c, prior_min_c = back(rolling_max(s.c, k - 1), 1), back(rolling_min(s.c, k - 1), 1)
    all_min_c, all_max_c = rolling_min(s.c, k), rolling_max(s.c, k)
    min_l, max_h = back(rolling_min(s.l, k - 1), 1), back(rolling_max(s.h, k - 1), 1)
    long = (a > 0) & (prior_max_c > top) & (all_min_c >= top - 0.3 * a) & (min_l <= top + 0.3 * a) & (s.c > pc) & (s.c > top)
    short = (a > 0) & (prior_min_c < bot) & (all_max_c <= bot + 0.3 * a) & (max_h >= bot - 0.3 * a) & (s.c < pc) & (s.c < bot)
    return out(long, short, n + k + 2)


def f_rangebrk(s, n):
    a = back(A(s, n), n + 1)
    top, bot = back(hi(s, n), 1), back(lo(s, n), 1)
    ok = (a > 0) & (top - bot <= 1.5 * a)
    return out(ok & (s.c >= top + 0.1 * a), ok & (s.c <= bot - 0.1 * a), 2 * n + 2)


BREAKOUTS = ("donch", "bbb", "kelt", "nr", "inside", "atrx", "rvol", "maru", "squeeze", "brkvol", "rangebrk")


def _votes(s, n):
    got = [FAMILIES[f][1](s, n) for f in BREAKOUTS]
    return sum((g > 0).astype(np.int16) for g in got), sum((g < 0).astype(np.int16) for g in got)


def f_mbrk(s, n):
    up, dn = _votes(s, n)
    return out((up >= 3) & (dn == 0), (dn >= 3) & (up == 0), n + 3)


def f_mbrkv(s, n):
    up, dn = _votes(s, n)
    mv = back(sma(s.v, n), 1)
    rng = s.h - s.l
    ok = (mv > 0) & (rng > 0) & (s.v >= 1.3 * mv)
    pos = div(s.c - s.l, rng)
    return out(ok & (up >= 2) & (dn == 0) & (pos >= 2 / 3), ok & (dn >= 2) & (up == 0) & (pos <= 1 / 3), n + 3)


def f_brkfollow(s, n):
    top, bot = back(hi(s, n), 2), back(lo(s, n), 2)
    pc = back(s.c, 1)
    return out((pc > top) & (s.c > back(s.h, 1)), (pc < bot) & (s.c < back(s.l, 1)), n + 3)


def f_thrust(s, n):
    atr = back(A(s, n), 1)
    atr_long = back(A(s, 2 * n), n + 1)
    pc = back(s.c, 1)
    t = np.maximum(s.h, pc) - np.minimum(s.l, pc)
    mv = back(sma(s.v, n), 1)
    rng = s.h - s.l
    ok = (atr > 0) & (rng > 0) & (mv > 0) & (t >= 2 * atr) & (s.v >= 1.3 * mv) & (atr <= atr_long)
    pos = div(s.c - s.l, rng)
    return out(ok & (pos >= 0.8), ok & (pos <= 0.2), 3 * n + 3)


def f_ignite(s, n):
    k = 3
    atr = back(A(s, n), k)
    d = s.c - back(s.c, 1)
    ups = rsum((d > 0).astype(float), k) == k
    dns = rsum((d < 0).astype(float), k) == k
    vol_up = (s.v > back(s.v, 1)) & (back(s.v, 1) > back(s.v, 2))
    move = s.c - back(s.c, k)
    ok = (atr > 0) & vol_up & (np.abs(move) >= atr)
    return out(ok & ups & (s.c > back(hi(s, n), k)), ok & dns & (s.c < back(lo(s, n), k)), n + k + 2)


# family: (group, function)
FAMILIES: Dict[str, Tuple[str, Callable]] = {
    "ker": ("trend", f_ker), "chop": ("trend", f_chop), "aroon": ("trend", f_aroon), "vortex": ("trend", f_vortex),
    "adx": ("trend", f_adx), "kama": ("trend", f_kama), "hull": ("trend", f_hull), "ribbon": ("trend", f_ribbon),
    "macdh": ("trend", f_macdh), "roc": ("trend", f_roc), "rsimom": ("trend", f_rsimom), "hhhl": ("trend", f_hhhl),
    "lastpart": ("trend", f_lastpart), "fibpb": ("trend", f_fibpb), "ha": ("trend", f_ha), "psar": ("trend", f_psar),
    "ichi": ("trend", f_ichi), "cci": ("trend", f_cci), "supertrend": ("trend", f_supertrend), "trix": ("trend", f_trix),
    "tsi": ("trend", f_tsi), "elder": ("trend", f_elder), "emax": ("trend", f_emax), "rsireg": ("trend", f_rsireg),
    "ddresume": ("price", f_ddresume), "ddpressure": ("price", f_ddpressure),
    "donch": ("break", f_donch), "bbb": ("break", f_bbb), "kelt": ("break", f_kelt), "nr": ("break", f_nr),
    "inside": ("break", f_inside), "pivot": ("break", f_pivot), "atrx": ("break", f_atrx), "rvol": ("break", f_rvol),
    "maru": ("break", f_maru), "squeeze": ("break", f_squeeze),
    "rsirev": ("revert", f_rsirev), "stoch": ("revert", f_stoch), "bbrev": ("revert", f_bbrev), "mfi": ("revert", f_mfi),
    "vwapz": ("revert", f_vwapz), "zrev": ("revert", f_zrev), "willr": ("revert", f_willr),
    "stochrsi": ("revert", f_stochrsi), "rsidiv": ("revert", f_rsidiv), "rsishort": ("revert", f_rsishort),
    "ibs": ("revert", f_ibs),
    "obv": ("volume", f_obv), "cmf": ("volume", f_cmf), "udvol": ("volume", f_udvol), "closeloc": ("volume", f_closeloc),
    "sweep": ("microrev", f_sweep), "wickrev": ("microrev", f_wickrev), "burstfade": ("microrev", f_burstfade),
    "exhaust": ("microrev", f_exhaust), "volclimax": ("microrev", f_volclimax),
    "burstgo": ("microgo", f_burstgo), "momchg": ("microgo", f_momchg), "vwapx": ("microgo", f_vwapx),
    "mpull": ("microgo", f_mpull),
    "trendpb": ("microtrend", f_trendpb), "trendflag": ("microtrend", f_trendflag),
    "brkvol": ("microbreak", f_brkvol), "brkretest": ("microbreak", f_brkretest), "rangebrk": ("microbreak", f_rangebrk),
    "mbrk": ("microbrk", f_mbrk), "mbrkv": ("microbrk", f_mbrkv), "brkfollow": ("microbrk", f_brkfollow),
    "thrust": ("microbrk", f_thrust), "ignite": ("microbrk", f_ignite),
}

REVERSION_GROUPS = ("revert", "microrev")


def register() -> None:
    for name, (group, fn) in FAMILIES.items():
        family = "fade" if group in REVERSION_GROUPS else "follow"
        for suffix, n in LENGTHS.items():
            SIGNALS[f"g-{name}:{suffix}"] = (family, lambda s, fn=fn, n=n: _onset(fn(s, n)))


def signals_of(suffix: str) -> list:
    return [f"g-{name}:{suffix}" for name in FAMILIES]


register()
