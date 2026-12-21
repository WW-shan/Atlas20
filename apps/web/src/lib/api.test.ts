import { afterEach, describe, expect, it, vi } from "vitest";

import {
  ApiError,
  describeApiError,
  defaultBacktestConfig,
  defaultHistoryFilter,
  compareMetricMeta,
  fallbackOverview,
  fallbackRunsQueue,
  fallbackRunsList,
  fallbackRunDetail,
  fallbackCompare,
  fallbackOptions,
  fallbackUniverseTimeline,
  fallbackDataSources,
  fallbackDataAlerts,
  fallbackFeaturedDigest,
  fallbackLiveResearch,
  fallbackReports,
} from "./api";
import { qk } from "./qk";

describe("Default config constants", () => {
  it("defaultBacktestConfig has all required fields", () => {
    expect(defaultBacktestConfig.preset).toBe("base");
    expect(defaultBacktestConfig.universe.topN).toBe(20);
    expect(defaultBacktestConfig.allocation.slots).toBe(10);
    expect(defaultBacktestConfig.costs.feeBps).toBe(10);
  });

  it("defaultHistoryFilter uses serializable string[] chips", () => {
    expect(Array.isArray(defaultHistoryFilter.chips)).toBe(true);
    expect(defaultHistoryFilter.page).toBe(1);
    expect(defaultHistoryFilter.pageSize).toBe(14);
  });

  it("compareMetricMeta covers all 8 keys with correct direction", () => {
    const keys = Object.keys(compareMetricMeta);
    expect(keys).toHaveLength(8);
    expect(compareMetricMeta.max_dd.direction).toBe("lower-is-better");
    expect(compareMetricMeta.cagr.direction).toBe("higher-is-better");
    expect(compareMetricMeta.avg_turnover.direction).toBe("lower-is-better");
  });
});

describe("Fallback data shapes", () => {
  it("fallbackOverview has Phase 5 additions (aum, regime, hero_kpi, equity_overlay)", () => {
    expect(fallbackOverview.aum.current).toBeGreaterThan(0);
    expect(fallbackOverview.regime.label).toBe("RISK-ON");
    expect(fallbackOverview.hero_kpi.ytdReturn).toBeGreaterThan(0);
    expect(fallbackOverview.equity_overlay.series.length).toBeGreaterThan(0);
    expect(fallbackOverview.rebalance.swaps.length).toBe(4);
    expect(fallbackOverview.strategies.total).toBe(12);
  });

  it("fallbackRunsQueue has mixed statuses (running/completed/failed/queued)", () => {
    const statuses = new Set(fallbackRunsQueue.map((r) => r.status));
    expect(statuses.has("running")).toBe(true);
    expect(statuses.has("completed")).toBe(true);
    expect(statuses.has("failed")).toBe(true);
    expect(statuses.has("queued")).toBe(true);
  });

  it("fallbackRunsList has at least 14 rows (page4 default pageSize)", () => {
    expect(fallbackRunsList.length).toBeGreaterThanOrEqual(14);
    // Must contain the canonical champion run btk_0142
    expect(fallbackRunsList.some((r) => r.run_id === "btk_0142")).toBe(true);
  });

  it("fallbackRunDetail has equity_overlay + 6 KPI fields", () => {
    expect(fallbackRunDetail.equity_overlay.series.length).toBeGreaterThan(0);
    expect(fallbackRunDetail.kpi.cagr).toBeGreaterThan(0);
    expect(fallbackRunDetail.kpi.sortino).toBeGreaterThan(0);
  });

  it("fallbackCompare metrics cover all 8 keys", () => {
    expect(Object.keys(fallbackCompare.metrics)).toHaveLength(8);
    expect(fallbackCompare.overlap.symbols).toHaveLength(3);
    expect(fallbackCompare.overlap.matrix).toHaveLength(3);
  });

  it("fallbackOptions exposes addable compare strategies", () => {
    expect(fallbackOptions.strategies?.length).toBeGreaterThan(0);
    expect(fallbackOptions.strategies?.map((option) => option.strategy)).toContain("BTC_BH__always_on");
    expect(fallbackOptions.strategies?.every((option) => option.display_name.length > 0)).toBe(true);
  });

  it("fallbackUniverseTimeline has 32 tokens", () => {
    expect(fallbackUniverseTimeline.tokens.length).toBe(32);
    expect(fallbackUniverseTimeline.rotations.length).toBeGreaterThanOrEqual(3);
  });

  it("fallbackDataSources lists only the two live research providers", () => {
    expect(fallbackDataSources.map((s) => s.id).sort()).toEqual(["coingecko", "coinmarketcap"]);
    expect(new Set(fallbackDataSources.map((s) => s.status))).toEqual(new Set(["healthy"]));
  });

  it("fallbackDataAlerts has 6 alerts with 3/2/1 severity (rose/cyan/emerald)", () => {
    expect(fallbackDataAlerts.length).toBe(6);
    const counts = fallbackDataAlerts.reduce((acc, a) => {
      acc[a.severity] = (acc[a.severity] ?? 0) + 1;
      return acc;
    }, {} as Record<string, number>);
    expect(counts.rose).toBe(3);
    expect(counts.cyan).toBe(2);
    expect(counts.emerald).toBe(1);
    // No InfoCircle anywhere — must be "info"
    expect(fallbackDataAlerts.every((a) => (a.icon as string) !== "InfoCircle")).toBe(true);
  });

  it("fallbackFeaturedDigest has 4 formats", () => {
    expect(fallbackFeaturedDigest.formats).toHaveLength(4);
    expect(fallbackFeaturedDigest.defaultFormat).toBe("markdown");
  });

  it("fallbackReports has 6 entries, 5 ready + 1 generating, 1 highlight", () => {
    expect(fallbackReports.length).toBe(6);
    const ready = fallbackReports.filter((r) => r.status === "ready").length;
    const gen = fallbackReports.filter((r) => r.status === "generating").length;
    const highlight = fallbackReports.filter((r) => r.highlight).length;
    expect(ready).toBe(5);
    expect(gen).toBe(1);
    expect(highlight).toBe(1);
  });
});

describe("qk registry", () => {
  it("produces stable keys for runs.list regardless of chip order", () => {
    const f1 = { ...defaultHistoryFilter, chips: ["a", "b", "c"] };
    const f2 = { ...defaultHistoryFilter, chips: ["c", "a", "b"] };
    expect(JSON.stringify(qk.runs.list(f1))).toBe(JSON.stringify(qk.runs.list(f2)));
  });

  it("produces stable keys for compare regardless of id order", () => {
    expect(JSON.stringify(qk.compare(["a", "b"], "YTD"))).toBe(
      JSON.stringify(qk.compare(["b", "a"], "YTD")),
    );
  });

  it("produces distinct keys for different namespaces", () => {
    expect(qk.overview()[0]).toBe("overview");
    expect(qk.runs.queue()[0]).toBe("runs");
    expect(qk.universe.timeline()[0]).toBe("universe");
    expect(qk.reports.featured()[0]).toBe("reports");
  });

  it("has a live research namespace and fallback data", () => {
    expect(qk.liveResearch()).toEqual(["live-research"]);
    expect(fallbackLiveResearch.spot?.trial_id).toBe("PR2026-10-H5");
    expect(fallbackLiveResearch.derivatives?.health.status).toBe("healthy");
    expect(fallbackLiveResearch.derivatives?.execution.spec).toBe(
      "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
    );
    expect(fallbackLiveResearch.derivatives?.execution.position_value).toBe(0);
  });
});

describe("requestJson API key header", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  it("injects X-API-Key when VITE_ATLAS20_API_KEY is set", async () => {
    vi.resetModules();
    vi.stubEnv("VITE_ATLAS20_API_KEY", "test-key");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(fallbackRunsQueue[0]))));
    const api = await import("./api");

    await api.runBacktest(api.defaultBacktestConfig);

    const init = vi.mocked(fetch).mock.calls[0][1] as RequestInit;
    expect(init.headers).toMatchObject({
      "Content-Type": "application/json",
      "X-API-Key": "test-key",
    });
  });

  it("omits X-API-Key when VITE_ATLAS20_API_KEY is empty", async () => {
    vi.resetModules();
    vi.stubEnv("VITE_ATLAS20_API_KEY", "   ");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(fallbackRunsQueue[0]))));
    const api = await import("./api");

    await api.runBacktest(api.defaultBacktestConfig);

    const init = vi.mocked(fetch).mock.calls[0][1] as RequestInit;
    expect(init.headers).toMatchObject({ "Content-Type": "application/json" });
    expect(init.headers).not.toHaveProperty("X-API-Key");
  });

  it("injects Authorization bearer when VITE_ATLAS20_BEARER_TOKEN is set", async () => {
    vi.resetModules();
    vi.stubEnv("VITE_ATLAS20_BEARER_TOKEN", "jwt-token");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(fallbackRunsQueue[0]))));
    const api = await import("./api");

    await api.runBacktest(api.defaultBacktestConfig);

    const init = vi.mocked(fetch).mock.calls[0][1] as RequestInit;
    expect(init.headers).toMatchObject({
      "Content-Type": "application/json",
      Authorization: "Bearer jwt-token",
    });
  });

  it("uses runtime bearer token set by OAuth integrations", async () => {
    vi.resetModules();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(fallbackRunsQueue[0]))));
    const api = await import("./api");
    api.setApiBearerToken("Bearer runtime-token");

    await api.runBacktest(api.defaultBacktestConfig);

    const init = vi.mocked(fetch).mock.calls[0][1] as RequestInit;
    expect(init.headers).toMatchObject({
      "Content-Type": "application/json",
      Authorization: "Bearer runtime-token",
    });
  });

  it("fetches report downloads with X-API-Key and parses attachment filename", async () => {
    vi.resetModules();
    vi.stubEnv("VITE_ATLAS20_API_KEY", "download-key");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response("# Digest\n", {
          headers: { "Content-Disposition": 'attachment; filename="digest.md"' },
        }),
      ),
    );
    const api = await import("./api");
    const fetchReportDownload = (
      api as unknown as {
        fetchReportDownload: (id: string, fmt?: string) => Promise<{ blob: Blob; filename: string }>;
      }
    ).fetchReportDownload;

    const result = await fetchReportDownload("btk_0142", "markdown");

    const [url, init] = vi.mocked(fetch).mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/reports/btk_0142/download?format=markdown");
    expect(init.headers).toMatchObject({ "X-API-Key": "download-key" });
    expect(result.filename).toBe("digest.md");
    expect(result.blob).toBeInstanceOf(Blob);
    expect(result.blob.size).toBe("# Digest\n".length);
  });

  it("throws ApiError with backend envelope details for JSON requests", async () => {
    vi.resetModules();
    const details = [{ loc: ["body", "formats"], msg: "List should have at least 1 item" }];
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            error: {
              code: "validation_error",
              message: "formats must not be empty",
              details,
              request_id: "req-frontend-422",
            },
          }),
          { status: 422, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );
    const api = await import("./api");

    await expect(api.generateReport({ type: "run", formats: [] })).rejects.toMatchObject({
      name: "ApiError",
      message: "formats must not be empty",
      status: 422,
      code: "validation_error",
      details,
      requestId: "req-frontend-422",
    });
  });

  it("submitStrategyLabBatch posts the matrix payload", async () => {
    vi.resetModules();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
      batch_id: "lab_test",
      runs: [],
      total: 0,
    }))));
    const api = await import("./api");

    await api.submitStrategyLabBatch({
      presets: ["base"],
      topNs: [20],
      rebalances: ["Monthly"],
      baseConfig: api.defaultBacktestConfig,
    });

    const [url, init] = vi.mocked(fetch).mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/strategy-lab/batches");
    expect(JSON.parse(String(init.body))).toMatchObject({ topNs: [20], rebalances: ["Monthly"] });
  });

  it("getLiveResearch fetches the read-only live payload", async () => {
    vi.resetModules();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(fallbackLiveResearch))));
    const api = await import("./api");

    const payload = await api.getLiveResearch();

    expect(vi.mocked(fetch).mock.calls[0][0]).toBe("/api/live/research");
    expect(payload).toEqual(fallbackLiveResearch);
  });

  it("buildApiUrl resolves subpath reverse-proxy prefixes like /atlas20/ automatically", async () => {
    const prevPath = window.location.pathname;
    window.history.replaceState(null, "", "/atlas20/#live");
    try {
      const api = await import("./api");
      expect(api.buildApiUrl("/live/handoff")).toBe("/atlas20/api/live/handoff");
      expect(api.buildApiUrl("/live/dashboard")).toBe("/atlas20/api/live/dashboard");
    } finally {
      window.history.replaceState(null, "", prevPath || "/");
    }
  });

  it("resolves subpath-aware relative API URLs under reverse-proxy directories like /atlas20/", async () => {
    vi.resetModules();
    const originalHref = window.location.href;
    window.history.replaceState(null, "", "/atlas20/");
    try {
      const api = await import("./api");
      expect(api.buildApiUrl("/live/handoff")).toBe("/atlas20/api/live/handoff");
      expect(api.buildApiUrl("/live/dashboard")).toBe("/atlas20/api/live/dashboard");
    } finally {
      window.history.replaceState(null, "", originalHref);
    }
  });

  it("getStrategyLabBatch fetches a batch by id", async () => {
    vi.resetModules();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
      batch_id: "lab_test",
      status_counts: { queued: 1, running: 0, completed: 0, failed: 0, cancelled: 0 },
      runs: [],
      results: [],
    }))));
    const api = await import("./api");

    await api.getStrategyLabBatch("lab_test");

    expect(vi.mocked(fetch).mock.calls[0][0]).toBe("/api/strategy-lab/batches/lab_test");
  });

  it("keeps status fallback messages for non-JSON download errors", async () => {
    vi.resetModules();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("missing", { status: 404 })));
    const api = await import("./api");

    await expect(api.fetchReportDownload("missing-run", "pdf")).rejects.toMatchObject({
      name: "ApiError",
      message: "Atlas20 API download failed: 404",
      status: 404,
    });
  });
});

describe("describeApiError", () => {
  it("surfaces the backend message and field-level validation details for 422s", () => {
    const error = new ApiError("Request validation failed", {
      status: 422,
      code: "validation_error",
      details: [
        { loc: ["body", "universe", "topN"], msg: "Input should be less than or equal to 20", type: "less_than_equal" },
      ],
    });

    expect(describeApiError(error, "Unable to queue backtest")).toBe(
      "Unable to queue backtest: Request validation failed (universe.topN: Input should be less than or equal to 20)",
    );
  });

  it("includes the rate limit window for 429s", () => {
    const error = new ApiError("Rate limit exceeded", {
      status: 429,
      code: "rate_limited",
      details: { limit: "10 per 1 minute" },
    });

    expect(describeApiError(error, "Unable to queue backtest")).toBe(
      "Unable to queue backtest: Rate limit exceeded (10 per 1 minute)",
    );
  });

  it("uses plain backend messages for 409 conflicts", () => {
    const error = new ApiError("Idempotency-Key is still in progress", { status: 409, code: "conflict", details: null });

    expect(describeApiError(error, "Unable to queue backtest")).toBe(
      "Unable to queue backtest: Idempotency-Key is still in progress",
    );
  });

  it("falls back to the context sentence for non-API failures", () => {
    expect(describeApiError(new TypeError("Failed to fetch"), "Unable to queue backtest")).toBe("Unable to queue backtest.");
    expect(describeApiError(undefined, "Unable to queue backtest")).toBe("Unable to queue backtest.");
  });
});
