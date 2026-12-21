import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { axe } from "vitest-axe";

import { OverviewTab } from "../features/overview/OverviewTab";
import { BacktestStudioTab } from "../features/backtest/BacktestStudioTab";
import { StrategyLabTab } from "../features/strategy-lab/StrategyLabTab";
import { StrategyCompareTab } from "../features/compare/StrategyCompareTab";
import { RunHistoryTab } from "../features/history/RunHistoryTab";
import { UniverseHealthTab } from "../features/universe/UniverseHealthTab";
import { ReportsExportsTab } from "../features/reports/ReportsExportsTab";
import { LiveCommandCenter } from "../features/live-command/LiveCommandCenter";
import { ResearchConsolePage } from "../pages/ResearchConsolePage";
import * as api from "../lib/api";

vi.mock("../lib/api", async () => {
  const actual = await vi.importActual<typeof import("../lib/api")>("../lib/api");
  return {
    ...actual,
    getOverview: vi.fn(),
    getRunDetail: vi.fn(),
    listRunsQueue: vi.fn(),
    listRuns: vi.fn(),
    toggleFavorite: vi.fn(),
    getCompare: vi.fn(),
    getOptions: vi.fn(),
    submitStrategyLabBatch: vi.fn(),
    getStrategyLabBatch: vi.fn(),
    getFeaturedDigest: vi.fn(),
    getLiveDashboard: vi.fn(),
    listReports: vi.fn(),
    generateReport: vi.fn(),
  };
});

function renderWithQuery(ui: React.ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

const axeOptions = {
  rules: {
    "color-contrast": { enabled: false },
  },
};

async function waitForLoadingToSettle(container: HTMLElement) {
  await waitFor(() => expect(container.querySelector('[aria-busy="true"]')).not.toBeInTheDocument());
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.getOverview).mockResolvedValue(api.fallbackOverview);
  vi.mocked(api.getRunDetail).mockResolvedValue(api.fallbackRunDetail);
  vi.mocked(api.listRunsQueue).mockResolvedValue(api.fallbackRunsQueue);
  vi.mocked(api.listRuns).mockResolvedValue({
    items: api.fallbackRunsList.slice(0, 14),
    total: api.fallbackRunsList.length,
    page: 1,
    pageSize: 14,
  });
  vi.mocked(api.toggleFavorite).mockResolvedValue({ run_id: "btk_0142", favorited: false });
  vi.mocked(api.getCompare).mockResolvedValue(api.fallbackCompare);
  vi.mocked(api.getOptions).mockResolvedValue(api.fallbackOptions);
  vi.mocked(api.submitStrategyLabBatch).mockResolvedValue({ batch_id: "lab_test", runs: [], total: 1 });
  vi.mocked(api.getStrategyLabBatch).mockResolvedValue({
    batch_id: "lab_test",
    status_counts: { queued: 0, running: 0, completed: 1, failed: 0, cancelled: 0 },
    runs: [],
    results: [],
  });
  vi.mocked(api.getFeaturedDigest).mockResolvedValue(api.fallbackFeaturedDigest);
  vi.mocked(api.getLiveDashboard).mockResolvedValue(api.fallbackLiveDashboard);
  vi.mocked(api.listReports).mockResolvedValue(api.fallbackReports);
  vi.mocked(api.generateReport).mockResolvedValue({
    job_id: "stub-job-001",
    status: "completed",
    files: [],
    warnings: [],
  });
});

describe("axe accessibility", () => {
  it("OverviewTab has no axe violations", async () => {
    const { container } = render(<OverviewTab overview={api.fallbackOverview} onNavigate={() => {}} />);
    expect(await axe(container, axeOptions)).toHaveNoViolations();
  });

  it("ResearchConsolePage composed with AppShell has no axe violations", async () => {
    const { container } = renderWithQuery(<ResearchConsolePage />);
    await screen.findByText("CURRENT CHAMPION");
    expect(await axe(container, axeOptions)).toHaveNoViolations();
  });

  it("BacktestStudioTab has no axe violations", async () => {
    const { container } = renderWithQuery(<BacktestStudioTab onNavigate={() => {}} />);
    await waitForLoadingToSettle(container);
    expect(await axe(container, axeOptions)).toHaveNoViolations();
  });

  it("StrategyCompareTab has no axe violations", async () => {
    const { container } = renderWithQuery(<StrategyCompareTab />);
    await waitFor(() => {
      expect(screen.getByRole("region", { name: "Strategy selection" })).toHaveTextContent("3 selected");
    });
    await waitForLoadingToSettle(container);
    expect(await axe(container, axeOptions)).toHaveNoViolations();
  });

  it("StrategyLabTab has no axe violations", async () => {
    const { container } = renderWithQuery(<StrategyLabTab onNavigate={() => {}} />);
    await screen.findByRole("heading", { name: "Experiment matrix" });
    expect(await axe(container, axeOptions)).toHaveNoViolations();
  });

  it("RunHistoryTab has no axe violations", async () => {
    const { container } = renderWithQuery(<RunHistoryTab onNavigate={() => {}} />);
    await waitForLoadingToSettle(container);
    expect(await axe(container, axeOptions)).toHaveNoViolations();
  });

  it("UniverseHealthTab has no axe violations", async () => {
    const { container } = renderWithQuery(<UniverseHealthTab />);
    expect(await axe(container, axeOptions)).toHaveNoViolations();
  });

  it("ReportsExportsTab has no axe violations", async () => {
    const { container } = renderWithQuery(<ReportsExportsTab />);
    await waitForLoadingToSettle(container);
    expect(await axe(container, axeOptions)).toHaveNoViolations();
  });

  it("LiveCommandCenter composed with AppShell has no axe violations", async () => {
    const { container } = renderWithQuery(<ResearchConsolePage initialWorkspace="liveCommand" />);
    await screen.findByText("实盘总控台 · Live Command Center");
    expect(await axe(container, axeOptions)).toHaveNoViolations();
  });

  it("LiveCommandCenter standalone has no axe violations", async () => {
    const { container } = renderWithQuery(<LiveCommandCenter />);
    await screen.findByText("实盘总控台 · Live Command Center");
    expect(await axe(container, axeOptions)).toHaveNoViolations();
  });
});
