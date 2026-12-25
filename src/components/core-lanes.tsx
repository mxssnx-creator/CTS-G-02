import { useState } from "react";
import type { PulseOverlay } from "@/lib/config-model";
import type { CoreOverlay, CoreStats } from "@/lib/core-model";

type Patch = <K extends keyof PulseOverlay>(k: K, v: PulseOverlay[K]) => void;

const BOX = "rounded-lg border border-border bg-bg2 px-3 py-2";

function Switch({ label, on, hint, onChange }: { label: string; on: boolean; hint?: string; onChange: (v: boolean) => void }) {
  return (
    <button type="button" onClick={() => onChange(!on)} className={`${BOX} flex min-h-11 items-center justify-between gap-2 text-left text-sm`}>
      <span>
        {label}
        {hint ? <span className="block text-xs text-muted">{hint}</span> : null}
      </span>
      <span className={`font-mono text-xs ${on ? "text-primary" : "text-muted"}`}>{on ? "ON" : "OFF"}</span>
    </button>
  );
}

/** A text field that commits on blur, so half-typed numbers and lists are not clamped away. */
function Field({ label, value, hint, onCommit }: { label: string; value: string; hint?: string; onCommit: (v: string) => void }) {
  const [draft, setDraft] = useState<string | null>(null);
  return (
    <label className={`${BOX} block`}>
      <span className="font-mono text-xs text-muted">{label}</span>
      <input
        className="mt-1 w-full rounded border border-border bg-surface px-2 py-1 font-mono text-sm"
        value={draft ?? value}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={() => {
          if (draft !== null) onCommit(draft);
          setDraft(null);
        }}
        suppressHydrationWarning
      />
      {hint ? <span className="mt-1 block text-xs text-muted">{hint}</span> : null}
    </label>
  );
}

const nums = (raw: string) => raw.split(",").map((x) => Number(x.trim())).filter((x) => Number.isFinite(x));
const words = (raw: string) => raw.split(",").map((x) => x.trim()).filter(Boolean);

type NumKey = { [K in keyof CoreOverlay]: CoreOverlay[K] extends number ? K : never }[keyof CoreOverlay];
type ListKey = { [K in keyof CoreOverlay]: CoreOverlay[K] extends number[] ? K : never }[keyof CoreOverlay];

export function CoreSettings({ overlay, patch }: { overlay: PulseOverlay; patch: Patch }) {
  const num = (k: NumKey, label: string, hint?: string) => (
    <Field label={label} hint={hint} value={String(overlay[k])} onCommit={(v) => Number.isFinite(Number(v)) && v.trim() && patch(k, Number(v))} />
  );
  const list = (k: ListKey, label: string, hint?: string) => (
    <Field label={label} hint={hint} value={overlay[k].join(", ")} onCommit={(v) => nums(v).length && patch(k, nums(v))} />
  );
  const block = overlay.coreBlockSources;
  return (
    <div className="space-y-4">
      <div className="grid gap-3 sm:grid-cols-2">
        <Switch label="Lane core" on={overlay.coreEnabled} hint="new indication lanes, same code as the simulation" onChange={(v) => patch("coreEnabled", v)} />
        <Switch label="Core only" on={overlay.coreOnly} hint="old entry paths stay off" onChange={(v) => patch("coreOnly", v)} />
        <Switch label="Shared account" on={overlay.sharedAccount} hint="another engine trades this account; applies after restart" onChange={(v) => patch("sharedAccount", v)} />
        <Switch label="Trend-filter variants" on={overlay.coreTrendVariants} onChange={(v) => patch("coreTrendVariants", v)} />
      </div>

      <h3 className="text-xs font-medium text-muted uppercase">Window lanes (1–60 minute)</h3>
      <div className="grid gap-3 sm:grid-cols-2">
        {list("coreTfs", "Timeframes (min)", "1, 5, 15, 60")}
        <Field label="Indications" value={overlay.coreSignals.join(", ")} hint="empty = the 18 standard; also rsi-mom-14-25, rsi-mom-21-20, rsi-mid-60-40, dir-vwap-60, move-swing-8, ema-stoch, z-50-2.5, ichi-tk-9, ichi-cloud-9, hma-55, connors" onCommit={(v) => patch("coreSignals", words(v))} />
        {list("coreSteps", "Target steps", "take profit = cost + step × cost")}
        {list("coreSlRatios", "Stop ratios", "stop = target × ratio")}
        {list("coreTrails", "Trail arms", "0 = off; share of the net target above cost")}
        {num("coreSlMinPct", "Minimum stop %")}
        {list("coreWindowsH", "Windows (hours)", "every window must pass")}
        {list("coreWindowMinTrades", "Min trades per window")}
        {list("coreWindowMinPf", "Min PF per window")}
        {num("coreMinT", "Min t-statistic", "rejects lucky short runs")}
        {num("coreTopLanes", "Lanes traded")}
        {num("coreLanesPerSignal", "Exits per indication")}
        {num("coreMaxOpen", "Open positions")}
        {num("coreRequalifyMin", "Re-evaluate every (min)")}
        {num("coreHistoryDays", "History (days)")}
        {num("coreMaxSignalAgeS", "Max signal age (s)")}
      </div>

      <h3 className="text-xs font-medium text-muted uppercase">1-minute lanes, re-judged after every result</h3>
      <div className="grid gap-3 sm:grid-cols-2">
        <Switch label="1-minute high-frequency lanes" on={overlay.coreFastEnabled} hint="four weeks of simulation: loses money after costs" onChange={(v) => patch("coreFastEnabled", v)} />
        <Field label="Situation" value={overlay.coreFastSituation} hint="any, loss1, loss2, loss3, win1, win2" onCommit={(v) => patch("coreFastSituation", v.trim())} />
        {list("coreFastSteps", "Target steps")}
        {list("coreFastSlRatios", "Stop ratios")}
        {list("coreFastTrails", "Trail arms")}
        {list("coreFastLaneN", "Last N, lane", "all symbols; every N must pass")}
        {list("coreFastSymbolN", "Last N, lane on symbol")}
        {num("coreFastMinPf", "Min PF")}
        {num("coreFastHistoryH", "Results count for (hours)")}
        {num("coreFastMaxOpen", "Open positions", "separate from window lanes")}
      </div>

      <h3 className="text-xs font-medium text-muted uppercase">Block on lane entries</h3>
      <div className="grid gap-3 sm:grid-cols-2">
        <Switch label="Block volume" on={overlay.coreBlockEnabled} hint="simulation: larger losses, so off by default" onChange={(v) => patch("coreBlockEnabled", v)} />
        {(["overall", "symbol", "direction", "indication", "config"] as const).map((src) => (
          <Switch key={src} label={`Relation: ${src}`} on={block.includes(src)} onChange={(v) => patch("coreBlockSources", v ? [...block, src] : block.filter((x) => x !== src))} />
        ))}
        {num("coreBlockCount", "Counts judged (1..N)")}
        {num("coreBlockMinLevel", "Active from level")}
        {num("coreBlockRatio", "Volume per level")}
        {num("coreBlockMaxMult", "Max volume multiple")}
        {num("coreBlockSteps", "Volume steps")}
        {num("coreBlockAutoPf", "Keep raising while PF ≥")}
      </div>
    </div>
  );
}

export function CoreStatsPanel({ core }: { core?: CoreStats }) {
  if (!core?.enabled) {
    return <p className="text-sm text-muted">{core?.error || "The lane core is off on this connection."}</p>;
  }
  const fast = core.fast;
  const tiles: [string, string][] = [
    ["Symbols with history", `${core.symbolsLoaded ?? 0}`],
    ["Window lanes passing", `${core.qualified ?? 0} of ${core.totalLanes ?? 0}`],
    ["Lanes traded", `${core.seated ?? 0}`],
    ["Signals / filled", `${core.fired ?? 0} / ${core.filled ?? 0}`],
    ["Rejected · late · capped", `${core.rejected ?? 0} · ${core.late ?? 0} · ${core.capped ?? 0}`],
    ["1m lanes", fast?.enabled ? `${fast.lanes ?? 0}` : "off"],
    ["1m fired → passed", fast?.enabled ? `${fast.fired ?? 0} → ${fast.passed ?? 0}` : "—"],
    ["1m PF, all lanes", fast?.enabled ? `${fast.pooledPf ?? 0}` : "—"],
  ];
  return (
    <div className="space-y-3">
      <div className="grid gap-2 grid-cols-2 lg:grid-cols-4">
        {tiles.map(([k, v]) => (
          <div key={k} className={BOX}>
            <div className="font-mono text-xs text-muted">{k}</div>
            <div className="mt-0.5 text-sm tabular-nums">{v}</div>
          </div>
        ))}
      </div>
      {core.error ? <p className="font-mono text-xs break-all text-muted">{core.error}</p> : null}
      {core.lanes?.length ? (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead className="font-mono text-xs text-muted">
              <tr>
                <th className="pb-2 font-medium">Lane</th>
                <th className="pb-2 font-medium">TP / SL %</th>
                <th className="pb-2 font-medium">t</th>
                <th className="pb-2 font-medium">Windows (n · PF)</th>
              </tr>
            </thead>
            <tbody>
              {core.lanes.map((row) => (
                <tr key={row.lane} className="border-t border-border">
                  <td className="py-1 font-mono text-xs">{row.lane}</td>
                  <td className="py-1 font-mono text-xs">{row.tpPct} / {row.slPct}</td>
                  <td className="py-1 font-mono text-xs">{row.t}</td>
                  <td className="py-1 font-mono text-xs">{row.windows.map((w) => `${w.hours}h ${w.n} · ${w.pf}`).join("  ")}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="text-sm text-muted">
          {core.totalLanes
            ? "No window lane passes every window right now, so none of them opens trades. They are all re-checked on the next evaluation."
            : "The first evaluation of the window lanes is still running."}
        </p>
      )}
    </div>
  );
}
