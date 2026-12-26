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


def rule_name(r) -> str:
    return r[0] if r[0] == "base" else f"{r[0]} ≥{r[2]:g} last {'/'.join(map(str, r[1]))}"


def pfn(a, least: int = 30) -> str:
    """PF with the trade count; a dash below `least` trades."""
    return f"{pf(a):.2f} ({short(a[0])})" if a[0] >= least else "–"


def short(n: float) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else f"{int(n)}"


def detail(d: dict, units: list, rules: list, filters: list) -> str:
    """Every TP step, stop config, trailing, stage rule, last-N filter and lane."""
    full = np.array(d["byFull"])                                  # [unit, variant, rule, filter, 4]
    holds = d["holds"]
    names = [rule_name(r) for r in rules]
    plain = [v for v, h in enumerate(holds) if "DCA" not in h]
    total = lambda u, v, r=0, f=0: full[u][:, r, f][v].sum(axis=0) if isinstance(v, list) else full[u, v, r, f]
    steps = [u for u, n in enumerate(units) if n.startswith("TP ")]
    trails = [u for u, n in enumerate(units) if n.startswith("Trail ")]
    out = ["<h2>Stop-loss configs</h2><p>Every signal, no stage and no filter (stage Base). Stop = a multiple of the "
           "target; hold = a multiple of the step's own time limit. PF after cost, trade count in brackets.</p>"]
    for title, pick_units in (("TP steps", steps), ("Trailing steps", trails)):
        out.append(f"<h3>{title}: stop ratio and hold time</h3>" + table(
            ["Step and side"] + holds, [[units[u]] + [pfn(full[u, v, 0, 0]) for v in range(len(holds))] for u in pick_units]
            + [["All"] + [pfn(full[pick_units, v, 0, 0].sum(axis=0)) for v in range(len(holds))]]))
    out.append("<h2>Stages: every rule with its minimum PF and last-N window, per TP step and trailing</h2><p>All stop "
               "configs except DCA, no filter. \"main ≥1 last 10/50\" admits a trade only while the set's last 10 and "
               "last 50 closed results both have PF at least 1; \"real\" adds a second check on the last 10 of what "
               "passed.</p>")
    for title, pick_units in (("TP steps", steps), ("Trailing steps", trails)):
        rows = [[names[r]] + [pfn(sum(total(u, plain, r) for u in pick_units if units[u].endswith(side)))
                              for side in ("long", "short")]
                + [pfn(total(u, plain, r)) for u in pick_units] for r in range(len(rules))]
        out.append(f"<h3>{title}</h3>" + table(["Stage rule", "All long", "All short"] + [units[u] for u in pick_units], rows))
    out.append("<h2>Last-N filters per TP step and trailing</h2><p>All stop configs except DCA, stage Base.</p>")
    for title, pick_units in (("TP steps", steps), ("Trailing steps", trails)):
        rows = [[filters[f]] + [pfn(total(u, plain, 0, f)) for u in pick_units] for f in range(len(filters))]
        out.append(f"<h3>{title}</h3>" + table(["Filter"] + [units[u] for u in pick_units], rows))
    out.append("<h2>Minimum PF per step: the best stage rule of each (hindsight, at least 200 trades)</h2>")
    rows = []
    for u, name in enumerate(units):
        cells = []
        for win in sorted({tuple(r[1]) for r in rules if r[1]}, key=lambda w: (len(w), w)):
            ids = [r for r, x in enumerate(rules) if x[1] and tuple(x[1]) == win and x[0] == "main"
                   and total(u, plain, r)[0] >= 200]
            best = max(ids, key=lambda r: pf(total(u, plain, r)), default=None)
            cells.append("–" if best is None else f"≥{rules[best][2]:g}: {pf(total(u, plain, best)):.2f}")
        rows.append([name] + cells)
    wins = sorted({tuple(r[1]) for r in rules if r[1]}, key=lambda w: (len(w), w))
    out.append(table(["Step and side"] + [f"last {'/'.join(map(str, w))}" for w in wins], rows))
    lanes = np.array(d["byLane"])                                 # [lane, unit, 4]
    raised = np.array(d["byLaneBlock"])
    choice = np.array(d["choice"])                                # [lane, unit, hour]
    combos = d["combos"]
    out.append("<h2>Lanes: each parallel lane on its own</h2><p>The selection used above, performing only. Each lane of "
               "a step takes a different filter.</p>")
    rows = [[f"Lane {i + 1}", *cell(x.sum(axis=0)), f"{pf(raised[i].sum(axis=0)):.2f}"] for i, x in enumerate(lanes)]
    out.append(table(["Lane", "Trades", "PF", "Win", "Net %", "PF with Block"], rows))
    rows = []
    for u, name in enumerate(units):
        for i in range(len(lanes)):
            got = choice[i, u][choice[i, u] >= 0]
            rule = flt = hold = "–"
            if len(got):
                x = combos[int(np.bincount(got).argmax())]
                rule, flt, hold = names[x["rule"]], filters[x["filter"]], x["hold"]
            rows.append([name, i + 1, *cell(lanes[i, u]), f"{len(got)}", rule, hold, flt])
    out.append("<details open><summary>Every step and lane</summary>" + table(
        ["Step and side", "Lane", "Trades", "PF", "Win", "Net %", "Hours traded", "Most chosen rule", "Stop config",
         "Filter"], rows) + "</details>")
    out.append("<h2>Every step, stop config, stage rule and filter</h2><p>The full grid is in the CSV file next to this "
               "report. Below, the ten best of each step (hindsight, at least 200 trades).</p>")
    for u, name in enumerate(units):
        flat = full[u].reshape(-1, 4)
        ok = np.flatnonzero(flat[:, 0] >= 200)
        best = sorted(ok, key=lambda i: -pf(flat[i]))[:10]
        rows = []
        for i in best:
            v, r, f = np.unravel_index(i, full[u].shape[:3])
            rows.append([holds[v], names[r], filters[f], *cell(flat[i])])
        out.append(f"<details><summary>{html.escape(name)}: {int((np.array([pf(x) for x in flat[ok]]) >= 1).sum()) if len(ok) else 0}"
                   f" of {len(ok)} combinations at PF 1 or more</summary>"
                   + table(["Stop config", "Stage rule", "Filter", "Trades", "PF", "Win", "Net %"], rows) + "</details>")
    return "".join(out)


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
        "most positive hours among sets with PF at least 1" if var[3] == "hourly" else "best PF") + (
        f", {var[4]} parallel lanes per TP step and side")
    labels = [when(t0 + b * 14400) for b in range(nb)]
    out = [f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
           f"<title>Trade simulation</title><style>{CSS}</style><h1>Trade simulation: all indications, staged, automatic minimum PF</h1>",
           f"<p><b>Selection: {how}.</b></p><p>{d['symbols']} symbols, 1-minute bars. {p['pre_h'] // 24} days of prehistory, then "
           f"{p['sim_h'] // 24} days traded: {when(t0)} to {when(p['end'])} UTC. {d['indications']} indication variants, "
           f"each on three timeframes, with and without trend filter. Position cost {d['costPct']}% per round trip.</p>",
           "<p>These are <b>virtual positions of equal size</b>: every set trades every symbol at once, with no "
           "account, margin, order-book or slippage limit. An account cannot take this many positions. "
           "PF is after cost. Net is in % of one position's size. Hours and 4h blocks group trades by their entry time. "
           "Positions still open at the end are valued at the last price. Thousands of sets share the same price moves, "
           "so these trades are far from independent: a few days of this is a small sample.</p>"]

    if len(sys.argv) > 3:
        out.append(f"<p><b>{html.escape(sys.argv[3])}</b></p>")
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

    out.append("<p><b>Gate</b> modes: no selection at all, every config variant of every set, only behind that one "
               "last-N rule.</p>")
    out.append("<h2>Every 4 hours</h2><p>Bars show PF; blue at or above 1, red below. Scale is capped at 2.</p>")
    for m in (2, 3, *range(5, len(modes)), 0):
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

    days = len(bh[0]) // 24
    if days > 1:
        out.append("<h2>Day by day</h2>")
        picked = (0, 2, 3, *range(5, len(modes)))
        rows = [[time.strftime("%d.%m.", time.gmtime(t0 + i * 86400))]
                + [c for m in picked for c in cell(bh[m][i * 24:i * 24 + 24].sum(axis=0))[:2]] for i in range(days)]
        out.append(table(["Day from"] + [f"{modes[m]} {c}" for m in picked for c in ("trades", "PF")], rows))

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
        c = choice[:, u]                                          # [lane, hour]
        traded = c[c >= 0]
        common, floors, hold, flt = "–", [], "–", "–"
        if len(traded):
            top = [combos[int(i)] for i in traded]
            floors = [rules[x["rule"]][2] for x in top if rules[x["rule"]][2] is not None]
            x = combos[int(np.bincount(traded).argmax())]
            stage, win, floor = rules[x["rule"]]
            common = stage if stage == "base" else f"{stage} ≥{floor} last {'/'.join(map(str, win))}"
            hold, flt = x["hold"], filters[x["filter"]]
        rows.append([name, d["rangeOfUnit"][u], *cell(bb[0][u].sum(axis=0))[:2], *cell(bb[1][u].sum(axis=0))[:2],
                     *cell(bb[2][u].sum(axis=0)), *cell(bb[3][u].sum(axis=0))[1:2], f"{int((c >= 0).any(axis=0).sum())} / {c.shape[1]}",
                     f"{np.median(floors):.2f}" if floors else "–", common, hold, flt])
    out.append(table(["Step and side", "Range", "Base trades", "Base PF", "Auto trades", "Auto PF", "Perf. trades",
                      "Perf. PF", "Perf. win", "Perf. net %", "PF with Block", "Hours traded", "Median floor",
                      "Most chosen rule", "Config variant", "Filter"], rows))

    out.append("<h2>Config variants, all trades</h2><p>Each variant on its own without any selection. DCA results are "
               "per unit of the first position, cost charged on the full filled volume. Trailing steps have no DCA "
               "variant.</p>")
    bv = {k: np.array(v) for k, v in d["byVariant"].items()}
    out.append(table(["Step and side"] + [f"{k} {c}" for k in bv for c in ("trades", "PF", "win")],
                     [[name] + [c for v in bv.values() for c in cell(v[u])[:3]] for u, name in enumerate(units)]
                     + [["All"] + [c for v in bv.values() for c in cell(v.sum(axis=0))[:3]]]))

    if d.get("bySymbol"):
        sy = np.array(d["bySymbol"])                              # [symbol, all | Main passed, half, 4]
        names = d["symbolNames"]
        order = sorted(range(len(names)), key=lambda i: -pf(sy[i, 1].sum(axis=0)))
        both = [i for i in order if pf(sy[i, 1, 0]) >= 1.0 and pf(sy[i, 1, 1]) >= 1.0]
        first = [i for i in order if pf(sy[i, 1, 0]) >= 1.0]
        held = [i for i in first if pf(sy[i, 1, 1]) >= 1.0]
        out.append(f"<h2>Symbols</h2><p>{len(both)} of {len(names)} symbols had PF at least 1 in both halves of the "
                   f"traded span behind stage Main (last 10/50). Of {len(first)} symbols that were positive in the first "
                   f"half, {len(held)} stayed positive in the second: that share is what picking symbols from results "
                   "is worth.</p>")
        head = ["Symbol", "All trades", "All PF", "Main trades", "Main PF", "Main win", "Main net %", "PF 1st half", "PF 2nd half"]
        rows = [[names[i], *cell(sy[i, 0].sum(axis=0))[:2], *cell(sy[i, 1].sum(axis=0)), f"{pf(sy[i, 1, 0]):.2f}",
                 f"{pf(sy[i, 1, 1]):.2f}"] for i in order]
        out.append(table(head, [r for r, i in zip(rows, order) if i in both][:40]))
        out.append("<details><summary>Show all symbols</summary>" + table(head, rows) + "</details>")

    st = np.array(d["byStage"])                                   # [unit, rule, filter, 4]
    low = [u for u, n in enumerate(units) if n.startswith("TP ") and int(n.split()[1]) <= 6]
    sides = {side: [u for u in low if units[u].endswith(side)] for side in ("long", "short")}
    out.append("<h2>Last-N types, pauses and stages</h2><p>Every filter and every stage rule on its own, over all config "
               "variants, without any selection. <b>Pause N</b>: after the set's last 4 results lost in sum, wait for N "
               "more results. <b>Next N</b>: only the next N results after the last 4 turned positive. <b>Exec End N</b>: "
               "decided only when a block of N positions has closed, from that block. All read closed results only.</p>")
    head = ["Filter (stage Base)"] + [f"{w} {c}" for w in ("All", "TP 1-6 long", "TP 1-6 short") for c in ("trades", "PF", "win")]
    groups = (slice(None), sides["long"], sides["short"])
    out.append(table(head, [[name] + [c for g in groups for c in cell(st[g, 0, f].sum(axis=0))[:3]]
                            for f, name in enumerate(filters)]))
    head = ["Stage rule (every signal)"] + head[1:]
    names = [r[0] if r[0] == "base" else f"{r[0]} ≥{r[2]} last {'/'.join(map(str, r[1]))}" for r in rules]
    out.append(table(head, [[name] + [c for g in groups for c in cell(st[g, r, 0].sum(axis=0))[:3]]
                            for r, name in enumerate(names)]))
    rows = []
    for u, name in enumerate(units):
        flat = st[u].reshape(-1, 4)
        ok = np.flatnonzero(flat[:, 0] >= 200)
        if not len(ok):
            continue
        best = ok[np.argmax([pf(flat[i]) for i in ok])]
        rows.append([name, names[best // len(filters)], filters[best % len(filters)], *cell(flat[best])[:3]])
    out.append("<h3>Best stage rule and filter per step (hindsight, at least 200 trades)</h3>"
               + table(["Step and side", "Stage rule", "Filter", "Trades", "PF", "Win"], rows))

    if d.get("byFull"):
        out.append(detail(d, units, rules, filters))

    out.append("<h2>Recalculation: how far back, how often, how many samples, which score</h2><p>Each row is the "
               "performing-only mode with a different selection. Picking the best row now is hindsight over these days; "
               "the main tables use the one named at the top, which was fixed before this run.</p>")
    rows = [[f"{v['lookbackH']} h", f"{v['recalcH']} h", v["minTrades"], v["score"], v["lanes"], f"{v['trades']:,}", f"{v['pf']:.2f}",
             f"{v['pfBlock']:.2f}", f"{v['hoursUp']} / {v['hours']}"]
            for v in sorted(d["variants"], key=lambda v: -v["pf"])]
    out.append(table(["Looks back", "Recalculates every", "Min. trades", "Score", "Lanes", "Trades", "PF", "PF with Block auto",
                      "Hours positive"], rows))

    sig = {k: np.array(v) for k, v in d["signals"].items()}        # [all | Main passed][side][n, gain, loss, wins]
    both = lambda k, m: sig[k][m].sum(axis=0)
    ranked = sorted(sig, key=lambda k: -(pf(both(k, 1)) if both(k, 1)[0] >= 200 else 0.0))
    good = [k for k in ranked if both(k, 1)[0] >= 200 and pf(both(k, 1)) >= 1.0]
    out.append(f"<h2>Indications</h2><p>{len(good)} of {len(sig)} indication variants reached PF 1.0 with at least "
               "200 trades among the trades that passed stage Main (PF of the set's last 10 and 50 closed results at "
               "least 1.0). This ranking is by the traded days themselves, so it is hindsight and overstates what the "
               "best ones will do next.</p>")
    rows = [[k, *cell(both(k, 0))[:2], *cell(both(k, 1)), *cell(sig[k][1][0])[1:2], *cell(sig[k][1][1])[1:2]]
            for k in ranked]
    head = ["Indication", "All trades", "All PF", "Main trades", "Main PF", "Main win", "Main net %", "Long PF", "Short PF"]
    out.append(table(head, rows[:30]))
    out.append("<details><summary>Show all indications</summary>" + table(head, rows) + "</details>")
    open(sys.argv[2], "w").write("".join(out))
    print(sys.argv[2])
    if d.get("byFull"):
        full = np.array(d["byFull"])
        path = sys.argv[2].rsplit(".", 1)[0] + "-grid.csv"
        with open(path, "w") as f:
            f.write("step_and_side,stop_config,stage_rule,filter,trades,pf,win_rate,net_pct\n")
            for (u, v, r, k) in np.ndindex(full.shape[:4]):
                a = full[u, v, r, k]
                if a[0] > 0:
                    f.write(f'{units[u]},"{d["holds"][v]}",{rule_name(rules[r])},{d["filters"][k]},{int(a[0])},'
                            f'{pf(a):.4f},{a[3] / a[0]:.4f},{(a[1] - a[2]) * 100:.2f}\n')
        print(path)


if __name__ == "__main__":
    main()
