// ============================================================
// TanStack Query Key Registry
// SPEC §9 — single source of truth for query keys
// ============================================================

import type { ChartRange, ReportSortKey } from "../components/ui/types";
import type { HistoryFilter } from "./api";

// Canonicalize history filter to ensure key stability
// (sorts chips alphabetically so semantically equal filters share cache)
function canonicalizeFilter(f: HistoryFilter): HistoryFilter {
  return { ...f, chips: [...f.chips].sort() };
}

export const qk = {
  overview: () => ["overview"] as const,
  options: () => ["options"] as const,
  liveResearch: () => ["live-research"] as const,
  liveHandoff: () => ["live-handoff"] as const,
  liveDashboard: () => ["live-dashboard"] as const,

  runs: {
    queue:    () => ["runs", "queue"] as const,
    list:     (f: HistoryFilter) => ["runs", "list", canonicalizeFilter(f)] as const,
    listAll:  () => ["runs", "list"] as const,
    detail:   (id: string) => ["runs", "detail", id] as const,
  },

  compare: (ids: string[], range: ChartRange) =>
    ["compare", [...ids].sort(), range] as const,

  strategyLab: {
    batch: (batchId: string) => ["strategy-lab", "batch", batchId] as const,
  },

  // Outside the ["universe"] prefix so invalidating universe data after a
  // refresh completes does not refetch (and re-trigger) the job status.
  universeRefresh: (runId: string) => ["universe-refresh", runId] as const,

  universe: {
    all:      () => ["universe"] as const,
    timeline: () => ["universe", "timeline"] as const,
    sources:  () => ["universe", "sources"] as const,
    alerts:   () => ["universe", "alerts"] as const,
  },

  reports: {
    all:      () => ["reports"] as const,
    featured: () => ["reports", "featured"] as const,
    archive:  (sort: ReportSortKey) => ["reports", "archive", sort] as const,
  },
};
