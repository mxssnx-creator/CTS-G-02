#!/usr/bin/env python3
"""Per-bar directions of the engine's own two signal packs ("general", "indications"), computed with
set_engine.pack_signals itself, for scripts/tradesim.py --engine-events.

  python3 scripts/engine_events.py DATA_DIR OUT_DIR --symbols 120 --days 25
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from multiprocessing import Pool

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server", "pulse"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import set_engine as se  # noqa: E402
from walkforward import load, symbols_of  # noqa: E402

PACKS = ("general", "indications")


def job(args: tuple) -> str:
    data, out, sym, days = args
    b = load(data, sym)
    b = b[b[:, 0] >= b[-1, 0] - days * 86400]
    book = se.SetBook()
    book.load({})
    bars = [[float(x) for x in r[1:6]] for r in b]
    got = se.pack_signals(bars, PACKS, book.ind_settings, float(b[0, 0]), 60)
    dirs = {p: np.array([d if c >= book.entry_conf else 0 for d, c, _why in got[p]], np.int8) for p in PACKS}
    np.savez_compressed(os.path.join(out, sym + ".npz"), t=b[:, 0], **dirs)
    return sym


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("out")
    ap.add_argument("--symbols", type=int, default=120)
    ap.add_argument("--days", type=float, default=25)
    ap.add_argument("--jobs", type=int, default=4)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    started = time.time()
    with Pool(a.jobs) as pool:
        syms = symbols_of(a.data, a.symbols)
        for k, _sym in enumerate(pool.imap_unordered(job, [(a.data, a.out, s, a.days) for s in syms])):
            if k % 20 == 0:
                print(f"{k}/{len(syms)} {time.time() - started:.0f}s", flush=True)
    print(f"done in {time.time() - started:.0f}s")


if __name__ == "__main__":
    main()
