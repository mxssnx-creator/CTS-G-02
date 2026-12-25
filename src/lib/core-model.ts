/** Overlay keys and stats of the lane core (server/pulse/core_live.py). Defaults mirror CoreConfig. */
export type CoreOverlay = {
  coreEnabled: boolean;
  coreOnly: boolean;
  coreTfs: number[];
  coreSignals: string[];
  coreTrendVariants: boolean;
  coreSteps: number[];
  coreSlRatios: number[];
  coreTrails: number[];
  coreSlMinPct: number;
  coreWindowsH: number[];
  coreWindowMinTrades: number[];
  coreWindowMinPf: number[];
  coreMinT: number;
  coreTopLanes: number;
  coreLanesPerSignal: number;
  coreHistoryDays: number;
  coreRequalifyMin: number;
  coreMaxOpen: number;
  coreMaxSignalAgeS: number;
  coreFastEnabled: boolean;
  coreFastSteps: number[];
  coreFastSlRatios: number[];
  coreFastTrails: number[];
  coreFastLaneN: number[];
  coreFastSymbolN: number[];
  coreFastMinPf: number;
  coreFastSituation: string;
  coreFastHistoryH: number;
  coreFastMaxOpen: number;
  coreBlockEnabled: boolean;
  coreBlockSources: string[];
  coreBlockCount: number;
  coreBlockMinLevel: number;
  coreBlockRatio: number;
  coreBlockMaxMult: number;
  coreBlockSteps: number;
  coreBlockAutoPf: number;
  sharedAccount: boolean;
};

export const CORE_DEFAULTS: CoreOverlay = {
  coreEnabled: false,
  coreOnly: true,
  coreTfs: [1, 5, 15, 60],
  coreSignals: [],
  coreTrendVariants: true,
  coreSteps: [1, 2, 3, 4, 6, 9, 14, 20],
  coreSlRatios: [1, 2, 3],
  coreTrails: [0, 0.5],
  coreSlMinPct: 0.5,
  coreWindowsH: [72, 168],
  coreWindowMinTrades: [30, 80],
  coreWindowMinPf: [1.2, 1.15],
  coreMinT: 2,
  coreTopLanes: 12,
  coreLanesPerSignal: 2,
  coreHistoryDays: 10,
  coreRequalifyMin: 60,
  coreMaxOpen: 20,
  coreMaxSignalAgeS: 90,
  coreFastEnabled: false,
  coreFastSteps: [1, 2, 3, 4],
  coreFastSlRatios: [1, 2, 3],
  coreFastTrails: [0, 0.5],
  coreFastLaneN: [10, 50],
  coreFastSymbolN: [5],
  coreFastMinPf: 1.2,
  coreFastSituation: "any",
  coreFastHistoryH: 48,
  coreFastMaxOpen: 20,
  coreBlockEnabled: false,
  coreBlockSources: ["overall", "symbol", "direction", "indication"],
  coreBlockCount: 8,
  coreBlockMinLevel: 2,
  coreBlockRatio: 0.5,
  coreBlockMaxMult: 3,
  coreBlockSteps: 7,
  coreBlockAutoPf: 1.1,
  sharedAccount: false,
};

export type CoreLaneRow = {
  lane: string;
  family: string;
  t: number;
  tpPct: number;
  slPct: number;
  windows: { hours: number; n: number; pf: number; netPct: number }[];
};

export type CoreStats = {
  enabled?: boolean;
  error?: string;
  lanes?: CoreLaneRow[];
  totalLanes?: number;
  qualified?: number;
  seated?: number;
  symbols?: number;
  symbolsLoaded?: number;
  settled?: number;
  evalMs?: number;
  fired?: number;
  filled?: number;
  rejected?: number;
  late?: number;
  capped?: number;
  foreign?: number;
  fast?: {
    enabled?: boolean;
    lanes?: number;
    symbols?: number;
    settled?: number;
    fired?: number;
    passed?: number;
    entries?: number;
    pooledPf?: number;
    ms?: number;
  };
  block?: { enabled?: boolean; raised?: Record<string, number> };
};
