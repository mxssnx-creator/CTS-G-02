#!/usr/bin/env python3
"""HTML report of a scripts/tradesim.py run:  python3 scripts/tradesim_report.py sim.json report.html"""
from __future__ import annotations

import html
import json
import sys
import time

import numpy as np

CSS = """
:root{color-scheme:light dark;--bg:#fcfcfb;--ink:#0b0b0b;--mut:#52514e;--line:#e4e3df;--pos:#2a78d6;--neg:#e34948}
@media (prefers-color-scheme:dark){:root{--bg:#1a1a19;--ink:#fff;--mut:#c3c2b7;--line:#383835;--pos:#3987e5;--neg:#e66767}}
body{background:var(--bg);color:var(--ink);font:14px/1.5 system-ui,sans-serif;margin:0 auto;max-width:1100px;padding:20px}
h1{font-size:22px}h2{font-size:17px;margin-top:32px}p,li{color:var(--mut)}
.w{overflow-x:auto}table{border-collapse:collapse;font-variant-numeric:tabular-nums;white-space:nowrap}
th,td{padding:3px 10px;border-bottom:1px solid var(--line);text-align:right}th:first-child,td:first-child{text-align:left}
th{color:var(--mut);font-weight:600}svg{display:block;width:100%;height:auto}text{fill:var(--mut);font-size:11px}
"""


def pf(a) -> float:
    return a[1] / a[2] if a[2] > 0 else (99.0 if a[1] > 0 else 0.0)


def cell(a) -> list:
    """trades, PF, win rate, net as % of one position."""
    if a[0] <= 0:
        return ["0", "–", "–", "–"]
    return [f"{int(a[0]):,}", f"{pf(a):.2f}", f"{a[3] / a[0]:.0%}", f"{(a[1] - a[2]) * 100:+,.0f}"]


def table(head: list, rows: list) -> str:
    out = "<div class=w><table><tr>" + "".join(f"<th>{html.escape(str(h))}</th>" for h in head) + "</tr>"
    for r in rows:
        out += "<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in r) + "</tr>"
    return out + "</table></div>"


def chart(values: list, labels: list, title: str) -> str:
    """Bars of PF - 1 around a zero line (PF capped at 2 for scale)."""
    w, h, mid = 1000, 190, 95
    step = (w - 40) / len(values)
    out = f'<svg viewBox="0 0 {w} {h}" role=img aria-label="{html.escape(title)}">'
    for v, y in ((2.0, mid - 80), (1.0, mid), (0.0, mid + 80)):
        out += f'<line x1=36 x2={w} y1={y} y2={y} stroke="var(--line)"/><text x=0 y={y + 4}>{v:.1f}</text>'
    for i, v in enumerate(values):
        if v is None:
            continue
        d = max(-1.0, min(1.0, v - 1.0)) * 80
        x = 40 + i * step
        out += (f'<rect x="{x:.1f}" y="{mid - max(d, 0):.1f}" width="{max(step - 2, 2):.1f}" height="{max(abs(d), 1):.1f}" rx=2 '
                f'fill="var(--{"pos" if v >= 1 else "neg"})"><title>{html.escape(labels[i])}: PF {v:.2f}</title></rect>')
    return out + f'<text x=40 y={h - 2}>{html.escape(labels[0])}</text><text x={w - 90} y={h - 2}>{html.escape(labels[-1])}</text></svg>'


def main() -> None:
    d = json.load(open(sys.argv[1]))
    modes, units, rules = d["modes"], d["units"], d["rules"]
    bb, bh = np.array(d["byBlock"]), np.array(d["byHour"])
    p = d["params"]
    t0 = p["sim_start"]
    when = lambda t: time.strftime("%d.%m. %H:%M", time.gmtime(t))
    nb = p["sim_h"] // 4
    var = d["variant"]
    how = f"choice made every {var[1]} h from the last {var[0]} h, at least {var[2]} trades, " + (
        "most positive hours among sets with PF at least 1" if var[3] == "hourly" else "best PF")
    labels = [when(t0 + b * 14400) for b in range(nb)]
    out = [f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
           f"<title>Trade simulation</title><style>{CSS}</style><h1>Trade simulation: all indications, staged, automatic minimum PF</h1>",
           f"<p><b>Selection: {how}.</b></p><p>{d['symbols']} symbols, 1-minute bars. {p['pre_h'] // 24} days of prehistory, then "
           f"{nb // 6} days traded: {when(t0)} to {when(p['end'])} UTC. {d['indications']} indication variants, "
           f"each on three timeframes, with and without trend filter. Position cost {d['costPct']}% per round trip.</p>",
           "<p>These are <b>virtual positions of equal size</b>: every set trades every symbol at once, with no "
           "account, margin, order-book or slippage limit. An account cannot take this many positions. "
           "PF is after cost. Net is in % of one position's size. Hours and 4h blocks group trades by their entry time. "
           "Positions still open at the end are valued at the last price. Thousands of sets share the same price moves, "
           "so these trades are far from independent: a few days of this is a small sample.</p>"]

    out.append("<h2>Overall</h2>")
    rows = []
    for m, name in enumerate(modes):
        tot = bh[m].sum(axis=0)
        hrs = bh[m][bh[m][:, 0] > 0]
        blk = bb[m].sum(axis=0)
        blk = blk[blk[:, 0] > 0]
        rows.append([name, *cell(tot), f"{int((hrs[:, 1] > hrs[:, 2]).sum())} / {len(hrs)}",
                     f"{int((blk[:, 1] > blk[:, 2]).sum())} / {len(blk)}"])
    out.append(table(["Mode", "Trades", "PF", "Win", "Net %", "Hours positive", "4h blocks positive"], rows))

    out.append("<h2>Every 4 hours</h2><p>Bars show PF; blue at or above 1, red below. Scale is capped at 2.</p>")
    for m in (2, 3, 0):
        blk = bb[m].sum(axis=0)
        out.append(f"<h3>{html.escape(modes[m])}</h3>" + chart([pf(a) if a[0] > 0 else None for a in blk], labels, modes[m]))
    head = ["4h from (UTC)"] + [f"{n} {c}" for n in ("Base", "Auto", "Performing", "Perf.+Block auto") for c in ("trades", "PF", "win", "net %")]
    rows = [[labels[b]] + [c for m in (0, 1, 2, 3) for c in cell(bb[m].sum(axis=0)[b])] for b in range(nb)]
    out.append(table(head, rows))

    if d.get("research"):
        out.append("<h2>Research set: short TP steps 1-6</h2><p>Configurations chosen on data that ends 10 days before "
                   "the last bar, traded unchanged. \"Performing only\" additionally pauses a TP step while its set's "
                   "recent PF is below 1.</p>")
        res = {k: np.array(v) for k, v in d["research"].items()}
        out.append(table(["Mode", "Trades", "PF", "Win", "Net %", "Hours positive"], [
            [k, *cell(v.sum(axis=(0, 1))), f"{int((v.sum(axis=0)[:, 1] > v.sum(axis=0)[:, 2]).sum())} / "
             f"{int((v.sum(axis=0)[:, 0] > 0).sum())}"] for k, v in res.items()]))
        rows = [[f"TP {i + 1}"] + [c for v in res.values() for c in cell(v[i].sum(axis=0))[:3]] for i in range(6)]
        out.append(table(["Step"] + [f"{n} {c}" for n in ("All", "Performing") for c in ("trades", "PF", "win")], rows))
        rows = [[labels[b]] + [c for v in res.values() for c in cell(v[:, b * 4:b * 4 + 4].sum(axis=(0, 1)))[:2]]
                for b in range(nb)]
        out.append(table(["4h from (UTC)", "All trades", "All PF", "Performing trades", "Performing PF"], rows))

    out.append("<h2>Every hour (performing only)</h2>")
    rows = [[when(t0 + h * 3600), *cell(bh[2][h]), *cell(bh[3][h])[1:2]] for h in range(len(bh[2]))]
    out.append("<details><summary>Show all hours</summary>" + table(
        ["Hour (UTC)", "Trades", "PF", "Win", "Net %", "PF with Block auto"], rows) + "</details>")

    out.append("<h2>Each TP step and trailing step on its own, long and short apart</h2><p>TP n: target of n position "
               "costs after cost. Trail a-g: no fixed target, arms at a costs of profit and gives back g. Every row chose "
               "its own hold limit, stage rule, floor and pause filter at each recalculation.</p>")
    choice = np.array(d["choice"])
    combos, filters = d["combos"], d["filters"]
    rows = []
    for u, name in enumerate(units):
        c = choice[u]                                             # one entry per hour
        traded = c[c >= 0]
        common, floors, hold, flt = "–", [], "–", "–"
        if len(traded):
            top = [combos[int(i)] for i in traded]
            floors = [rules[x["rule"]][2] for x in top if rules[x["rule"]][2] is not None]
            x = combos[int(np.bincount(traded).argmax())]
            stage, win, floor = rules[x["rule"]]
            common = stage if stage == "base" else f"{stage} ≥{floor} last {'/'.join(map(str, win))}"
            hold, flt = f"{x['hold']:g}×", filters[x["filter"]]
        rows.append([name, d["rangeOfUnit"][u], *cell(bb[0][u].sum(axis=0))[:2], *cell(bb[1][u].sum(axis=0))[:2],
                     *cell(bb[2][u].sum(axis=0)), *cell(bb[3][u].sum(axis=0))[1:2], f"{len(traded)} / {len(c)}",
                     f"{np.median(floors):.2f}" if floors else "–", common, hold, flt])
    out.append(table(["Step and side", "Range", "Base trades", "Base PF", "Auto trades", "Auto PF", "Perf. trades",
                      "Perf. PF", "Perf. win", "Perf. net %", "PF with Block", "Hours traded", "Median floor",
                      "Most chosen rule", "Hold", "Filter"], rows))

    out.append("<h2>Recalculation: how far back, how often, how many samples, which score</h2><p>Each row is the "
               "performing-only mode with a different selection. Picking the best row now is hindsight over these days; "
               "the main tables use the one named at the top, which was fixed on earlier days.</p>")
    rows = [[f"{v['lookbackH']} h", f"{v['recalcH']} h", v["minTrades"], v["score"], f"{v['trades']:,}", f"{v['pf']:.2f}",
             f"{v['pfBlock']:.2f}", f"{v['hoursUp']} / {v['hours']}"]
            for v in sorted(d["variants"], key=lambda v: -v["pf"])]
    out.append(table(["Looks back", "Recalculates every", "Min. trades", "Score", "Trades", "PF", "PF with Block auto",
                      "Hours positive"], rows))

    sig = {k: np.array(v) for k, v in d["signals"].items()}
    ranked = sorted(sig, key=lambda k: -pf(sig[k][2]))
    good = [k for k in ranked if sig[k][2][0] >= 200 and pf(sig[k][2]) >= 1.0]
    out.append(f"<h2>Indications</h2><p>{len(good)} of {len(sig)} indication variants reached PF 1.0 with at least "
               "200 trades in the performing-only mode (choice made every 4 h here). This ranking is by the traded days themselves, so it is "
               "hindsight and overstates what the best ones will do next.</p>")
    rows = [[k, *cell(sig[k][0])[:2], *cell(sig[k][2]), *cell(sig[k][3])[1:2]] for k in ranked]
    out.append("<details><summary>Show all indications</summary>" + table(
        ["Indication", "Base trades", "Base PF", "Perf. trades", "Perf. PF", "Perf. win", "Perf. net %", "PF with Block auto"],
        rows) + "</details>")
    open(sys.argv[2], "w").write("".join(out))
    print(sys.argv[2])


if __name__ == "__main__":
    main()
