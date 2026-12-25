#!/usr/bin/env python3
"""Join consecutive scripts/tradesim.py windows (oldest first) into one result:
  python3 scripts/merge_sims.py month.json w1.json w2.json ...
Every window chose only from results closed before each of its own hours, so the joined run is a
walk-forward over the whole span. A position still open at a window's end is valued there."""
from __future__ import annotations

import json
import sys

import numpy as np


def pf(gp: float, gl: float) -> float:
    return round(gp / gl if gl > 0 else (99.0 if gp > 0 else 0.0), 3)


def main() -> None:
    runs = [json.load(open(p)) for p in sys.argv[2:]]
    out = dict(runs[0])
    for a, b in zip(runs, runs[1:]):
        if abs(a["params"]["end"] - b["params"]["sim_start"]) > 1 or a["units"] != b["units"]:
            raise SystemExit("windows are not consecutive or do not match")
    add = lambda key: sum(np.array(r[key]) for r in runs).tolist()
    join = lambda key, axis: np.concatenate([np.array(r[key]) for r in runs], axis=axis).tolist()
    out["params"] = dict(runs[0]["params"], end=runs[-1]["params"]["end"],
                         sim_h=sum(r["params"]["sim_h"] for r in runs))
    out["byBlock"], out["byHour"], out["choice"] = join("byBlock", 2), join("byHour", 1), join("choice", 2)
    out["byStage"], out["byVariant"] = add("byStage"), {
        k: sum(np.array(r["byVariant"][k]) for r in runs).tolist() for k in runs[0]["byVariant"]}
    out["signals"] = {k: sum(np.array(r["signals"][k]) for r in runs).tolist() for k in runs[0]["signals"]}
    out["research"] = {k: np.concatenate([np.array(r["research"][k]) for r in runs], axis=1).tolist()
                       for k in runs[0]["research"]}
    variants = []
    for rows in zip(*(r["variants"] for r in runs)):
        t = {k: sum(v[k] for v in rows) for k in ("trades", "gp", "gl", "gpBlock", "glBlock", "hoursUp", "hours")}
        variants.append(dict(rows[0], **t, pf=pf(t["gp"], t["gl"]), pfBlock=pf(t["gpBlock"], t["glBlock"])))
    out["variants"] = variants
    with open(sys.argv[1], "w") as f:
        json.dump(out, f)
    print(sys.argv[1], len(runs), "windows")


if __name__ == "__main__":
    main()
