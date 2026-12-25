"""CTS Main-trade PF coordinate vs PositionCost.

1.00 = Neutral (net 0 after one PositionCost)
1.10 = +1× PositionCost net  (gross move = 2× cost)
Each 0.10 of ratio = one more PositionCost of net result.

required net % = cost% × ((ratio − 1) / 0.10)
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Sequence

POSITION_COST_PCT_DEFAULT = 0.1
RATIO_BASE = 1.0
RATIO_SCALE = 0.10
RATIO_MIN = 1.02
RATIO_MAX = 2.30
RATIO_STEP = 0.02
LAST_N_DEFAULT = 15
SL_TP_MIN = 0.3
SL_TP_MAX = 1.5
SL_TP_STEP = 0.3
SL_TP_RATIOS = (0.3, 0.6, 0.9, 1.2, 1.5)
# Set grid (base Sets): SL = TP x ratio, ratio 0.5..3.5 step 0.25 (13 values). The legacy SL_TP_* above
# still drive the live VariantBook recalculation in risk_variants, which the pinned engine imports.
SL_RATIO_MIN = 0.5
SL_RATIO_MAX = 3.5
SL_RATIO_STEP = 0.25
SL_RATIOS = tuple(round(SL_RATIO_MIN + i * SL_RATIO_STEP, 2) for i in range(int(round((SL_RATIO_MAX - SL_RATIO_MIN) / SL_RATIO_STEP)) + 1))
# TP grid (base Sets): TP = k x PositionCost, k = 2..30. The net at the TP is (k - 1) x PositionCost.
TP_STEP_MIN = 2
TP_STEP_MAX = 30
# Trailing grid (trail Sets): arm = k x PositionCost and give = j x PositionCost, trailMinStep <= j <= k <= TRAIL_STEP_MAX.
TRAIL_STEP_SETTING_MIN = 2
TRAIL_STEP_SETTING_MAX = 8
TRAIL_STEP_DEFAULT = 3
TRAIL_STEP_MAX = 22


def finite(v: Any, fallback: float = 0.0) -> float:
    try:
        n = float(v)
    except Exception:
        return fallback
    return n if n == n and abs(n) != float("inf") else fallback


def snap_ratio(value: Any, lo: float = SL_TP_MIN, hi: float = SL_TP_MAX, step: float = SL_TP_STEP) -> float:
    x = finite(value, 0.6)
    if x <= 0:
        x = 0.6
    x = max(lo, min(hi, x))
    n = int((x - lo) / step + 0.5 + 1e-12)
    nmax = int((hi - lo) / step + 0.5)
    n = max(0, min(nmax, n))
    return round(lo + n * step, 1)


def snap_sl_ratio(value: Any) -> float:
    """Snap an SL-to-TP ratio onto the Set grid (SL_RATIOS, 0.5..3.5 step 0.25)."""
    x = finite(value, 0.6)
    if x <= 0:
        x = 0.6
    x = max(SL_RATIO_MIN, min(SL_RATIO_MAX, x))
    n = int((x - SL_RATIO_MIN) / SL_RATIO_STEP + 0.5 + 1e-12)
    nmax = int(round((SL_RATIO_MAX - SL_RATIO_MIN) / SL_RATIO_STEP))
    n = max(0, min(nmax, n))
    return round(SL_RATIO_MIN + n * SL_RATIO_STEP, 2)


def cost_as_frac(cost_pct: float = POSITION_COST_PCT_DEFAULT) -> float:
    """PositionCost as a fraction. Input is always PERCENT: 0.15 → 0.0015, 0.04 → 0.0004.
    (The old rule read any value <= 0.05 as a fraction, so 0.04% was charged as 4%.)"""
    c = max(0.0, finite(cost_pct, POSITION_COST_PCT_DEFAULT))
    return c / 100.0


def net_pnl_pct(pnl_pct: float, cost_pct: float = POSITION_COST_PCT_DEFAULT) -> float:
    """Gross price-move fraction minus one PositionCost."""
    return finite(pnl_pct) - cost_as_frac(cost_pct)


def net_pnl_usdt(pnl_pct: float, qty: float, entry: float, cost_pct: float = POSITION_COST_PCT_DEFAULT) -> float:
    """USDT result after deducting PositionCost from the gross move."""
    notion = max(0.0, finite(qty) * finite(entry))
    return notion * net_pnl_pct(pnl_pct, cost_pct)


def signed_result_r(pnl_pct: float, cost_pct: float = POSITION_COST_PCT_DEFAULT) -> float:
    """pnl_pct is a fraction (0.001 = 0.10%). Cost is a percent (0.15)."""
    cost = max(1e-9, finite(cost_pct, POSITION_COST_PCT_DEFAULT))
    gross_move_pct = finite(pnl_pct) * 100.0
    return (gross_move_pct - cost) / cost


def ratio_from_r(signed_r: float) -> float:
    return RATIO_BASE + finite(signed_r) * RATIO_SCALE


def r_from_ratio(ratio: float) -> float:
    return (finite(ratio, RATIO_BASE) - RATIO_BASE) / RATIO_SCALE


def net_move_pct(ratio: float, cost_pct: float) -> float:
    return finite(cost_pct) * r_from_ratio(ratio)


def gross_move_pct(ratio: float, cost_pct: float) -> float:
    cost = max(0.0, finite(cost_pct))
    return cost + net_move_pct(ratio, cost)


def last_n_cost_pf(
    rows: Sequence[Any],
    n: int = LAST_N_DEFAULT,
    cost_pct: float = POSITION_COST_PCT_DEFAULT,
) -> Dict[str, float]:
    window = list(rows)[-max(1, int(n)) :]
    rs: List[float] = []
    gp = gl = 0.0
    for row in window:
        if isinstance(row, dict):
            pnl_pct = finite(row.get("pnl_pct"))
        else:
            pnl_pct = finite(getattr(row, "pnl_pct", 0))
        rs.append(signed_result_r(pnl_pct, cost_pct))
        # net PF from the gross fraction less one PositionCost: unit-safe, never the USDT pnl field
        net = net_pnl_pct(pnl_pct, cost_pct)
        if net > 0:
            gp += net
        elif net < 0:
            gl += abs(net)
    count = len(rs)
    avg_r = sum(rs) / count if count else 0.0
    ratio = ratio_from_r(avg_r) if count else RATIO_BASE
    classic = (gp / gl) if gl > 0 else (99.0 if gp > 0 else 0.0)
    # pf = net profit factor (the decision metric); ratio = 1 + 0.10 x avgR (display only)
    return {
        "n": float(n),
        "count": float(count),
        "avgR": round(avg_r, 4),
        "ratio": round(ratio, 4),
        "classicPf": round(classic, 4),
        "pf": round(classic, 4),
        "costPct": float(cost_pct),
        "netPct": round(net_move_pct(ratio, cost_pct), 4),
        "grossPct": round(gross_move_pct(ratio, cost_pct), 4),
    }


def clamp_pct(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def resolve_sl_tp(
    *,
    base_sl: float,
    base_tp: float,
    sl_min: float,
    sl_max: float,
    tp_min: float,
    tp_max: float,
    ind_sl: float = 0.0,
    ind_tp: float = 0.0,
    cost_pct: float = POSITION_COST_PCT_DEFAULT,
    tp_cost_ratio: float = 5.0,
    sl_to_tp: float = 0.6,
    rr: float = 1.8,
    bind_sl_to_tp: bool = True,
) -> tuple[float, float, str]:
    """Return SL/TP as fractions. TP is primary; SL = TP × snapped ratio."""
    ratio = snap_ratio(sl_to_tp)
    cost_tp = max(tp_min, (cost_pct * tp_cost_ratio) / 100.0)
    if ind_tp > 0:
        tp = clamp_pct(ind_tp, tp_min, tp_max)
        src = "indication"
    elif base_tp > 0:
        tp = clamp_pct(base_tp, tp_min, tp_max)
        src = "overlay"
    else:
        tp = clamp_pct(cost_tp, tp_min, tp_max)
        src = "cost"
    if bind_sl_to_tp:
        sl = clamp_pct(tp * ratio, sl_min, sl_max)
        src = f"{src}:r{ratio:.1f}"
        return sl, tp, src
    cost_sl = max(sl_min, cost_tp * ratio)
    sl, chosen_tp = cost_sl, cost_tp
    if ind_sl > 0 and ind_tp > 0:
        sl = clamp_pct(ind_sl, sl_min, sl_max)
        chosen_tp = clamp_pct(ind_tp, tp_min, tp_max)
        src = "indication"
    else:
        sl = clamp_pct(base_sl if base_sl > 0 else cost_sl, sl_min, sl_max)
        chosen_tp = clamp_pct(base_tp if base_tp > 0 else cost_tp, tp_min, tp_max)
        src = "overlay"
    if chosen_tp < sl * 1.05:
        chosen_tp = clamp_pct(sl * rr, tp_min, tp_max)
    return sl, chosen_tp, src


if __name__ == "__main__":
    assert abs(signed_result_r(0.003, 0.15) - 1.0) < 1e-9
    assert abs(ratio_from_r(1.0) - 1.10) < 1e-9
    assert abs(ratio_from_r(0.0) - 1.00) < 1e-9
    assert abs(cost_as_frac(0.15) - 0.0015) < 1e-12
    assert abs(cost_as_frac(0.04) - 0.0004) < 1e-12
    assert abs(cost_as_frac(0.0015) - 0.000015) < 1e-12
    assert abs(net_pnl_pct(0.003, 0.15) - 0.0015) < 1e-12
    assert abs(net_pnl_usdt(0.003, 1.0, 100.0, 0.15) - 0.15) < 1e-9
    rows = [{"pnl_pct": 0.003, "pnl": 1.0}] * 15
    got = last_n_cost_pf(rows, 15, 0.15)
    assert abs(got["ratio"] - 1.10) < 1e-6, got
    sl, tp, src = resolve_sl_tp(
        base_sl=0.0048, base_tp=0.0075,
        sl_min=0.002, sl_max=0.012, tp_min=0.0035, tp_max=0.024,
        cost_pct=0.15, tp_cost_ratio=5, sl_to_tp=0.64,
    )
    assert src.endswith("r0.6") and abs(tp - 0.0075) < 1e-9
    assert abs(sl - 0.0075 * 0.6) < 1e-9, (sl, tp, src)
    sl15, tp15, src15 = resolve_sl_tp(
        base_sl=0.0048, base_tp=0.0075,
        sl_min=0.002, sl_max=0.02, tp_min=0.0035, tp_max=0.024,
        sl_to_tp=1.5,
    )
    assert abs(sl15 - 0.0075 * 1.5) < 1e-9 and sl15 > tp15
    assert abs(snap_ratio(0.64) - 0.6) < 1e-9
    print("position_cost ok", got, src, src15)
