import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { axe } from "vitest-axe";

import * as api from "../../lib/api";
import { LiveCommandCenter } from "./LiveCommandCenter";

vi.mock("../../lib/api", async () => {
  const actual = await vi.importActual<typeof import("../../lib/api")>("../../lib/api");
  return {
    ...actual,
    getLiveDashboard: vi.fn(),
  };
});

function renderWithQuery() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <LiveCommandCenter />
    </QueryClientProvider>,
  );
}

const axeOptions = {
  rules: {
    "color-contrast": { enabled: false },
  },
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.getLiveDashboard).mockResolvedValue(api.fallbackLiveDashboard);
});

describe("LiveCommandCenter", () => {
  it("renders IDLE_CASH_READY handoff lamp, BTC wakeup distance, 5-layer funnel, and passes axe", async () => {
    const { container } = renderWithQuery();

    expect(await screen.findByText("实盘总控台 · Live Command Center")).toBeInTheDocument();
    expect(
      screen.getByText("100% 空仓安全期 · 可全额运行外部资金费率套利 (FULL_DEPLOY)"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("handoff-free-usdt")).toHaveTextContent("$515.70 USDT");
    expect(screen.getByTestId("btc-wakeup-distance")).toHaveTextContent("距唤醒线 -30.58%");

    const funnel = screen.getByRole("region", { name: "L106 五层策略信号漏斗" });
    expect(funnel).toHaveTextContent("关闭 0.0% (空仓防守)");
    expect(funnel).toHaveTextContent("BTW");
    expect(funnel).toHaveTextContent("★ 榜首龙头");

    expect(screen.getByText("100% 纯现金 · 0 持仓")).toBeInTheDocument();

    expect(await axe(container, axeOptions)).toHaveNoViolations();
  });

  it("renders cutover_pending badge, peer arb online telemetry, WARMUP_DRAIN, and Maker/Blended fills", async () => {
    vi.mocked(api.getLiveDashboard).mockResolvedValue({
      ...api.fallbackLiveDashboard,
      account: {
        ...api.fallbackLiveDashboard.account,
        pre_cutover_fallback_notice: "待 09:05 自动平空切换至 100% 现金",
      },
      handoff: {
        ...api.fallbackLiveDashboard.handoff,
        regime_state: "WARMUP_DRAIN",
        cutover_pending: true,
        btc_distance_to_wakeup_pct: -2.4,
        idle_allocatable_usdt: 381.35,
      },
      peer_arb: {
        dashboard_url: "http://127.0.0.1:8787",
        reachable: true,
        mode: "DRAIN_ONLY",
        deployed_usd: 420,
        eod_equity_usd: 1050,
        burn_in_status: "PASS",
      },
      positions: [
        {
          symbol: "NEARUSDT",
          asset: "near",
          side: "short",
          qty: 26,
          entry_price: 2.3842,
          mark_price: 2.2751,
          notional_usdt: 59.1526,
          isolated_margin_usdt: 30.4649,
          margin_ratio_pct: 51.5,
          leverage: 4,
          unrealised_pnl_usdt: 2.8366,
          liquidation_price: 3.5318,
          distance_to_liq_pct: 55.24,
          stop_loss_price: 2.8611,
          buffer_healthy: true,
        },
      ],
      recent_fills: [
        {
          date: "2026-12-21",
          order_id: "ord_m1",
          symbol: "XRPUSDT",
          action: "OPEN",
          side: "buy",
          position_side: "long",
          qty: 20,
          avg_price: 0.75,
          notional_usdt: 15,
          fee_usdt: 0.003,
          realized_fee_bps: 2.0,
          liquidity_role: "MAKER",
          maker_share_pct: 100,
          child_leg_count: 1,
          child_fills: [],
        },
        {
          date: "2026-12-21",
          order_id: "ord_b1",
          symbol: "NEARUSDT",
          action: "OPEN",
          side: "buy",
          position_side: "long",
          qty: 100,
          avg_price: 2.3,
          notional_usdt: 230,
          fee_usdt: 0.0828,
          realized_fee_bps: 3.6,
          liquidity_role: "BLENDED",
          maker_share_pct: 60,
          child_leg_count: 2,
          child_fills: [],
        },
      ],
    });

    renderWithQuery();

    expect(await screen.findByTestId("pre-cutover-badge")).toHaveTextContent(
      "待 09:05 自动平空切换至 100% 现金",
    );
    expect(
      screen.getByText("BTC 接近唤醒均线 (≥ -4.0%) · 套利进入只减不增排空期 (DRAIN_ONLY)"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("peer-arb-online")).toHaveTextContent("DRAIN_ONLY");
    expect(screen.getByText("(+55.2%)")).toBeInTheDocument();
    expect(screen.getByText("MAKER 100%")).toBeInTheDocument();
    expect(screen.getByText("混合 60% Maker · 2腿")).toBeInTheDocument();
    expect(screen.getByText("2.00 bps")).toBeInTheDocument();
  });

  it("supports manual refresh and toggling 30s auto-refresh", async () => {
    renderWithQuery();
    expect(await screen.findByText("实盘总控台 · Live Command Center")).toBeInTheDocument();

    const toggleBtn = screen.getByRole("button", { name: /30s 自动刷新/ });
    expect(toggleBtn).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(toggleBtn);
    expect(toggleBtn).toHaveAttribute("aria-pressed", "false");

    fireEvent.click(screen.getByRole("button", { name: "↻ 立即刷新" }));
    await waitFor(() => expect(api.getLiveDashboard).toHaveBeenCalledTimes(2));
  });
});
