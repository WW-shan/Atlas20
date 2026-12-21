import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { Button } from "../../components/ui/Button";
import { Card } from "../../components/ui/Card";
import { ErrorBanner } from "../../components/ui/ErrorBanner";
import { Pill } from "../../components/ui/Pill";
import { SectionHeader } from "../../components/ui/SectionHeader";
import { Skeleton } from "../../components/ui/Skeleton";
import {
  getLiveDashboard,
  type LiveDashboardPayload,
  type LiveEquityPoint,
  type LiveFillRow,
  type LiveGateStatus,
  type LiveHandoffPayload,
  type LiveLeaderboardRow,
  type LivePeerArbStatus,
  type LivePositionRow,
} from "../../lib/api";
import { qk } from "../../lib/qk";

const AUTO_REFRESH_MS = 30_000;

export function LiveCommandCenter() {
  const [autoRefresh, setAutoRefresh] = useState(true);

  const dashboardQuery = useQuery({
    queryKey: qk.liveDashboard(),
    queryFn: getLiveDashboard,
    refetchInterval: autoRefresh ? AUTO_REFRESH_MS : false,
  });

  if (dashboardQuery.isLoading && dashboardQuery.data === undefined) {
    return (
      <div className="live-cmd" data-testid="live-command-skeleton">
        <Skeleton variant="card" height="190px" />
        <Skeleton variant="card" height="260px" />
        <Skeleton variant="card" height="420px" />
      </div>
    );
  }

  if (dashboardQuery.isError && dashboardQuery.data === undefined) {
    return (
      <div className="live-cmd">
        <ErrorBanner
          message="无法加载实盘总控台数据 (Unable to load live dashboard)."
          onRetry={() => {
            void dashboardQuery.refetch();
          }}
        />
      </div>
    );
  }

  const data = dashboardQuery.data;
  if (!data) return null;

  return (
    <div className="live-cmd">
      <CommandTopHeader
        data={data}
        autoRefresh={autoRefresh}
        isFetching={dashboardQuery.isFetching}
        onToggleAutoRefresh={() => setAutoRefresh((prev) => !prev)}
        onRefresh={() => {
          void dashboardQuery.refetch();
        }}
      />

      <ArbitrageHandoffHero
        handoff={data.handoff}
        peerArb={data.peer_arb ?? null}
        peerArbUrl={data.peer_arb_url ?? "http://127.0.0.1:8787"}
      />

      <AccountAndEquitySection account={data.account} equityCurve={data.equity_curve ?? []} />

      <L106FunnelSection funnel={data.funnel} />

      <div className="live-cmd-split">
        <PositionsBufferCard
          positions={data.positions ?? []}
          preCutoverNotice={data.account.pre_cutover_fallback_notice ?? null}
        />
        <RecentFillsCard fills={data.recent_fills ?? []} />
      </div>

      <AutomationGatesCard gates={data.gates ?? []} />
    </div>
  );
}

function CommandTopHeader(props: {
  data: LiveDashboardPayload;
  autoRefresh: boolean;
  isFetching: boolean;
  onToggleAutoRefresh: () => void;
  onRefresh: () => void;
}) {
  const { account, cache_meta } = props.data;
  return (
    <div className="live-cmd-header">
      <div className="live-cmd-header__left">
        <div className="live-cmd-title-row">
          <h1 className="page-header__title">实盘总控台 · Live Command Center</h1>
          <Pill tone="emerald" size="xs">
            {account.active_track}
          </Pill>
          {account.pre_cutover_fallback_notice ? (
            <span className="live-badge live-badge--amber" data-testid="pre-cutover-badge">
              ⏳ {account.pre_cutover_fallback_notice}
            </span>
          ) : null}
        </div>
        <div className="live-cmd-sub muted">
          <span>冻结规格: </span>
          <span className="mono">{account.tracked_spec}</span>
          <span> · 纯多头趋势 (0.0x 空头 / 1.25x 上限 / 4x 逐仓 / 50% 强平缓冲) · 数据更新: </span>
          <span className="mono">{formatUtcShort(account.as_of_utc)}</span>
        </div>
      </div>

      <div className="live-cmd-header__actions">
        <span className="mono muted live-cache-tag" title="服务端 mtime_ns 内存缓存延迟">
          API {cache_meta.compute_ms.toFixed(2)}ms · {cache_meta.cached ? "CACHE HIT" : "COLD"}
        </span>
        <button
          type="button"
          aria-pressed={props.autoRefresh}
          className={props.autoRefresh ? "live-toggle-btn live-toggle-btn--on" : "live-toggle-btn"}
          onClick={props.onToggleAutoRefresh}
        >
          {props.autoRefresh ? "⏱ 30s 自动刷新: 开启" : "⏸ 30s 自动刷新: 暂停"}
        </button>
        <Button
          variant="outline-violet"
          size="sm"
          loading={props.isFetching}
          onClick={props.onRefresh}
        >
          ↻ 立即刷新
        </Button>
      </div>
    </div>
  );
}

function ArbitrageHandoffHero(props: {
  handoff: LiveHandoffPayload;
  peerArb: LivePeerArbStatus | null;
  peerArbUrl: string;
}) {
  const { handoff, peerArb, peerArbUrl } = props;
  const meta = getHandoffTheme(handoff.regime_state, handoff.cutover_pending);
  const distPct = handoff.btc_distance_to_wakeup_pct;
  const btcPrice = handoff.btc_price;
  const wakeupSma = handoff.wakeup_sma_price ?? handoff.btc_sma_75;
  const wakeupWin = handoff.wakeup_sma_window ?? 75;
  const wakeupRatio =
    btcPrice != null && wakeupSma != null && wakeupSma > 0
      ? Math.max(0, Math.min(1, btcPrice / wakeupSma))
      : 0;
  const rallyNeededPct =
    btcPrice != null && btcPrice > 0 && wakeupSma != null && wakeupSma > btcPrice
      ? ((wakeupSma / btcPrice - 1) * 100)
      : null;

  return (
    <section
      aria-label="空仓套利协同信号灯"
      className={`card live-handoff-hero live-handoff-hero--${meta.tone}`}
    >
      <div className="live-handoff-top">
        <div className="live-handoff-lamp-wrap">
          <span className={`live-traffic-lamp live-traffic-lamp--${meta.tone}`} aria-hidden="true" />
          <div>
            <div className="live-handoff-eyebrow">
              空仓资金费套利协同灯 · IDLE-CASH ARBITRAGE HANDOFF
              <span className="mono live-handoff-code">{handoff.regime_state}</span>
              {handoff.cutover_pending ? (
                <span className="live-badge live-badge--amber mono">CUTOVER_PENDING</span>
              ) : null}
            </div>
            <h2 className="live-handoff-headline">{meta.headline}</h2>
            <p className="live-handoff-desc">{handoff.handoff_reason_zh}</p>
          </div>
        </div>
        <div className="live-handoff-cta-box">
          <span className="muted" style={{ fontSize: 11 }}>套利可调配闲置额度 (Idle Allocatable)</span>
          <span className="mono live-handoff-free-usdt" data-testid="handoff-free-usdt">
            ${formatUsdt(handoff.idle_allocatable_usdt)} <small>USDT</small>
          </span>
          <span className="mono muted" style={{ fontSize: 11 }}>
            可调配比例 {(handoff.idle_allocatable_fraction * 100).toFixed(1)}% · GET ./api/live/handoff (v{handoff.schema_version ?? "1.0"})
          </span>
        </div>
      </div>

      <div className="live-handoff-grid">
        <div className="live-handoff-box">
          <div className="live-handoff-box__label">账户资金与套利协同 · CAPITAL & PEER ARB</div>
          <div className="live-handoff-kv-row">
            <span className="muted">Bitget 总权益 / 可用现金</span>
            <span className="mono">
              ${formatUsdt(handoff.account_equity_usdt)} / ${formatUsdt(handoff.available_usdt)}
            </span>
          </div>
          <div className="live-handoff-kv-row">
            <span className="muted">当前占用保证金 / 需补缴</span>
            <span className="mono">
              ${formatUsdt(handoff.locked_margin_usdt)} / {(handoff.incremental_reclaim_fraction * 100).toFixed(1)}%
            </span>
          </div>
          <div className="live-handoff-kv-row">
            <span className="muted">对端东京套利状态 (:8787)</span>
            {peerArb?.reachable ? (
              <span className="mono live-pos-text" data-testid="peer-arb-online">
                {peerArb.mode ?? "ONLINE"}
                {peerArb.deployed_usd != null ? ` · 已部署 $${peerArb.deployed_usd.toFixed(0)}` : ""}
                {peerArb.eod_equity_usd != null ? ` · 净值 $${peerArb.eod_equity_usd.toFixed(0)}` : ""}
              </span>
            ) : (
              <span className="mono muted" title={peerArbUrl}>
                待同机连接 (:8787)
              </span>
            )}
          </div>
        </div>

        <div className="live-handoff-box">
          <div className="live-handoff-box__label">L106 趋势接管时钟 · RECLAIM CLOCK</div>
          <div className="live-handoff-kv-row">
            <span className="muted">L106 目标 / 当前敞口</span>
            <span className="mono">
              {(handoff.target_gross_exposure * 100).toFixed(1)}% / {(handoff.current_gross_exposure * 100).toFixed(1)}%
            </span>
          </div>
          <div className="live-handoff-kv-row">
            <span className="muted">趋势保证金 + 安全储备</span>
            <span className="mono">
              {(handoff.required_margin_fraction * 100).toFixed(1)}% + {(handoff.safety_reserve_fraction * 100).toFixed(0)}%
            </span>
          </div>
          <div className="live-handoff-kv-row">
            <span className="muted">盘前预警 → 实盘交割</span>
            <span className="mono">08:18 → 09:05 北京 (UTC+8)</span>
          </div>
        </div>

        <div className="live-handoff-box">
          <div className="live-handoff-box__label">
            BTC 距离最低唤醒均线 (SMA{wakeupWin}) · WAKEUP DISTANCE
          </div>
          <div className="live-wakeup-row">
            <div>
              <span className="muted" style={{ fontSize: 11 }}>BTC 现价: </span>
              <span className="mono" style={{ fontWeight: 700 }}>
                {btcPrice != null ? `$${formatPrice(btcPrice)}` : "—"}
              </span>
              <span className="muted" style={{ fontSize: 11 }}> / 唤醒线 SMA{wakeupWin}: </span>
              <span className="mono">
                {wakeupSma != null ? `$${formatPrice(wakeupSma)}` : "—"}
              </span>
            </div>
            <span
              className={
                distPct != null && distPct < (handoff.warmup_drain_threshold_pct ?? -4.0)
                  ? "live-badge live-badge--emerald mono"
                  : "live-badge live-badge--amber mono"
              }
              data-testid="btc-wakeup-distance"
            >
              {distPct == null
                ? "—"
                : distPct < 0
                  ? `距唤醒线 ${distPct.toFixed(2)}%${rallyNeededPct != null ? ` (需涨 +${rallyNeededPct.toFixed(1)}%)` : ""}`
                  : `已突破唤醒线 +${distPct.toFixed(2)}%`}
            </span>
          </div>

          <div
            className="live-progress-track"
            role="progressbar"
            aria-label="BTC 距离唤醒均线进度"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(wakeupRatio * 100)}
          >
            <div
              className="live-progress-fill live-progress-fill--cyan"
              style={{ width: `${(wakeupRatio * 100).toFixed(1)}%` }}
            />
          </div>
          <div className="live-wakeup-foot muted mono">
            <span>现价占均线 {(wakeupRatio * 100).toFixed(1)}% (排空预警线 ≥ -4.0%)</span>
            <span>SMA75/100/125: {handoff.btc_sma_75 != null ? `$${(handoff.btc_sma_75 / 1000).toFixed(1)}k` : "—"} / {handoff.btc_sma_100 != null ? `$${(handoff.btc_sma_100 / 1000).toFixed(1)}k` : "—"} / {handoff.btc_sma_125 != null ? `$${(handoff.btc_sma_125 / 1000).toFixed(1)}k` : "—"}</span>
          </div>
        </div>
      </div>
    </section>
  );
}

function AccountAndEquitySection(props: {
  account: LiveDashboardPayload["account"];
  equityCurve: LiveEquityPoint[];
}) {
  const { account, equityCurve } = props;
  const cashPct = account.equity_usdt > 0 ? (account.cash_usdt / account.equity_usdt) * 100 : 0;
  const marginPct = account.margin_utilization * 100;
  const dayPnl = account.day_pnl_usdt ?? 0;
  const dayRet = account.day_return_pct ?? 0;
  const cumRet = account.cumulative_return_pct ?? 0;
  const maxDd = account.max_drawdown_pct ?? 0;

  return (
    <div className="live-account-layout">
      <section aria-label="核心资产四宫格" className="live-kpi-quad">
        <div className="card live-kpi-card">
          <span className="live-kpi-card__label">账户总权益 · TOTAL EQUITY</span>
          <span className="mono live-kpi-card__val">${formatUsdt(account.equity_usdt)}</span>
          <span className={dayPnl >= 0 ? "mono live-pos-text" : "mono live-neg-text"}>
            当日 {formatSignedUsdt(dayPnl)} ({formatSignedPctRaw(dayRet)})
          </span>
        </div>

        <div className="card live-kpi-card">
          <span className="live-kpi-card__label">可用现金 · AVAILABLE USDT</span>
          <span className="mono live-kpi-card__val">${formatUsdt(account.cash_usdt)}</span>
          <span className="mono muted" style={{ fontSize: 12 }}>
            占总权益 {cashPct.toFixed(1)}%
          </span>
        </div>

        <div className="card live-kpi-card">
          <span className="live-kpi-card__label">占用逐仓保证金 · ISOLATED MARGIN</span>
          <span className="mono live-kpi-card__val">${formatUsdt(account.locked_margin_usdt)}</span>
          <div>
            <div className="live-progress-track" style={{ height: 6, margin: "4px 0" }}>
              <div
                className="live-progress-fill live-progress-fill--gold"
                style={{ width: `${Math.min(100, (marginPct / 90) * 100).toFixed(1)}%` }}
              />
            </div>
            <span className="mono muted" style={{ fontSize: 11 }}>
              占用率 {marginPct.toFixed(1)}% / 90.0% 上限
            </span>
          </div>
        </div>

        <div className="card live-kpi-card">
          <span className="live-kpi-card__label">累计收益 & 风险 · PNL & MAX DD</span>
          <span className={cumRet >= 0 ? "mono live-kpi-card__val live-pos-text" : "mono live-kpi-card__val live-neg-text"}>
            {formatSignedPctRaw(cumRet)}
          </span>
          <span className="mono muted" style={{ fontSize: 12 }}>
            浮盈 {formatSignedUsdt(account.unrealised_pnl_usdt)} · 最大回撤{" "}
            <span className="live-neg-text">{maxDd.toFixed(2)}%</span>
          </span>
        </div>
      </section>

      <Card ariaLabel="实盘净值与回撤曲线">
        <SectionHeader
          rightSlot={
            <span className="mono muted" style={{ fontSize: 11 }}>
              {equityCurve.length > 0
                ? `${equityCurve[0].date} → ${equityCurve[equityCurve.length - 1].date} (${equityCurve.length} 天)`
                : "暂无历史净值"}
            </span>
          }
        >
          实盘账户净值与水下回撤曲线 · LIVE EQUITY & DRAWDOWN
        </SectionHeader>
        <LiveEquityCurveSvg points={equityCurve} />
      </Card>
    </div>
  );
}

function LiveEquityCurveSvg({ points }: { points: LiveEquityPoint[] }) {
  if (points.length < 2) {
    return (
      <div className="muted" style={{ padding: "36px 0", textAlign: "center", fontSize: 13 }}>
        实盘台账累积满 2 天后自动绘制净值与回撤曲线
      </div>
    );
  }

  const width = 760;
  const height = 224;
  const padL = 56;
  const padR = 18;
  const eqTop = 14;
  const eqBot = 136;
  const ddTop = 154;
  const ddBot = 202;
  const plotW = width - padL - padR;

  const equities = points.map((p) => p.equity_usdt);
  const minEq = Math.min(...equities);
  const maxEq = Math.max(...equities);
  const eqSpan = Math.max(maxEq - minEq, maxEq * 0.02, 1);
  const yMin = minEq - eqSpan * 0.08;
  const yMax = maxEq + eqSpan * 0.08;

  const dds = points.map((p) => p.drawdown_pct);
  const minDd = Math.min(...dds, -1);

  const xAt = (idx: number) => padL + (idx / (points.length - 1)) * plotW;
  const yEq = (val: number) => eqBot - ((val - yMin) / (yMax - yMin)) * (eqBot - eqTop);
  const yDd = (val: number) => ddTop + (Math.abs(val) / Math.abs(minDd)) * (ddBot - ddTop);

  const eqLine = points.map((p, i) => `${xAt(i).toFixed(1)},${yEq(p.equity_usdt).toFixed(1)}`).join(" ");
  const eqArea = `${padL},${eqBot} ${eqLine} ${xAt(points.length - 1).toFixed(1)},${eqBot}`;

  const ddLine = points.map((p, i) => `${xAt(i).toFixed(1)},${yDd(p.drawdown_pct).toFixed(1)}`).join(" ");
  const ddArea = `${padL},${ddTop} ${ddLine} ${xAt(points.length - 1).toFixed(1)},${ddTop}`;

  const first = points[0];
  const mid = points[Math.floor(points.length / 2)];
  const last = points[points.length - 1];

  return (
    <svg
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label="实盘账户净值与水下回撤曲线"
      style={{ width: "100%", height: "auto", display: "block" }}
    >
      <defs>
        <linearGradient id="liveEqFill" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#10B981" stopOpacity="0.32" />
          <stop offset="100%" stopColor="#10B981" stopOpacity="0.02" />
        </linearGradient>
        <linearGradient id="liveDdFill" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#F43F5E" stopOpacity="0.06" />
          <stop offset="100%" stopColor="#F43F5E" stopOpacity="0.30" />
        </linearGradient>
      </defs>

      <line x1={padL} y1={eqTop} x2={width - padR} y2={eqTop} stroke="#1F2937" strokeDasharray="3 3" />
      <line x1={padL} y1={(eqTop + eqBot) / 2} x2={width - padR} y2={(eqTop + eqBot) / 2} stroke="#1F2937" strokeDasharray="3 3" />
      <line x1={padL} y1={eqBot} x2={width - padR} y2={eqBot} stroke="#1F2937" />

      <polygon points={eqArea} fill="url(#liveEqFill)" />
      <polyline fill="none" stroke="#10B981" strokeWidth="2.2" points={eqLine} />
      <circle cx={xAt(points.length - 1)} cy={yEq(last.equity_usdt)} r="4" fill="#10B981" />

      <line x1={padL} y1={ddTop} x2={width - padR} y2={ddTop} stroke="#1F2937" />
      <polygon points={ddArea} fill="url(#liveDdFill)" />
      <polyline fill="none" stroke="#F43F5E" strokeWidth="1.5" points={ddLine} />

      <text x={padL - 6} y={eqTop + 8} textAnchor="end" fill="#94A3B8" fontSize="10" fontFamily="JetBrains Mono, monospace">
        ${maxEq.toFixed(0)}
      </text>
      <text x={padL - 6} y={eqBot} textAnchor="end" fill="#94A3B8" fontSize="10" fontFamily="JetBrains Mono, monospace">
        ${minEq.toFixed(0)}
      </text>
      <text x={padL - 6} y={ddTop + 9} textAnchor="end" fill="#94A3B8" fontSize="9" fontFamily="JetBrains Mono, monospace">
        0%
      </text>
      <text x={padL - 6} y={ddBot} textAnchor="end" fill="#FDA4AF" fontSize="9" fontFamily="JetBrains Mono, monospace">
        {minDd.toFixed(1)}%
      </text>

      <text x={padL} y={height - 4} textAnchor="start" fill="#94A3B8" fontSize="10" fontFamily="JetBrains Mono, monospace">
        {first.date}
      </text>
      <text x={padL + plotW / 2} y={height - 4} textAnchor="middle" fill="#94A3B8" fontSize="10" fontFamily="JetBrains Mono, monospace">
        {mid.date}
      </text>
      <text x={width - padR} y={height - 4} textAnchor="end" fill="#E2E8F0" fontSize="10" fontFamily="JetBrains Mono, monospace">
        {last.date} · ${last.equity_usdt.toFixed(2)}
      </text>
    </svg>
  );
}

function L106FunnelSection({ funnel }: { funnel: LiveDashboardPayload["funnel"] }) {
  const { layer1_g4p: g4p, layer2_b2: b2, layer3_d1: d1 } = funnel;

  return (
    <Card ariaLabel="L106 五层策略信号漏斗">
      <SectionHeader
        rightSlot={
          <div className="mono muted" style={{ fontSize: 12 }}>
            信号评估日: <strong style={{ color: "var(--text)" }}>{funnel.signal_date ?? "—"}</strong> · 宏观合成乘数:{" "}
            <strong style={{ color: funnel.combined_macro_multiplier > 0 ? "#34D399" : "#FBBF24" }}>
              {(funnel.combined_macro_multiplier * 100).toFixed(1)}%
            </strong>
          </div>
        }
      >
        L106-SMOOTH 五层实盘信号漏斗 · 5-LAYER STRATEGY FUNNEL
      </SectionHeader>

      <div className="live-funnel-gauges">
        <div className="live-gauge-card">
          <div className="live-gauge-head">
            <span className="live-gauge-title">第 1 层 · G4p 宏观趋势温度计</span>
            <span className={g4p.gate_open ? "live-badge live-badge--emerald mono" : "live-badge live-badge--rose mono"}>
              {g4p.gate_open ? `开启 ${(g4p.ramp_value * 100).toFixed(1)}%` : "关闭 0.0% (空仓防守)"}
            </span>
          </div>
          <div className="live-progress-track">
            <div
              className="live-progress-fill live-progress-fill--emerald"
              style={{ width: `${(g4p.ramp_value * 100).toFixed(1)}%` }}
            />
          </div>
          <div className="live-gauge-meta muted mono">
            <span>BTC: {g4p.btc_price != null ? `$${formatPrice(g4p.btc_price)}` : "—"}</span>
            <span>SMA75/100/125: {g4p.sma_75 != null ? `$${(g4p.sma_75 / 1000).toFixed(1)}k` : "—"} / {g4p.sma_100 != null ? `$${(g4p.sma_100 / 1000).toFixed(1)}k` : "—"} / {g4p.sma_125 != null ? `$${(g4p.sma_125 / 1000).toFixed(1)}k` : "—"}</span>
            <span>60D日波动: {g4p.daily_vol_60d != null ? `${(g4p.daily_vol_60d * 100).toFixed(2)}%` : "—"}</span>
          </div>
        </div>

        <div className="live-gauge-card">
          <div className="live-gauge-head">
            <span className="live-gauge-title">第 2 层 · B2 市场广度双账本计</span>
            <span className="live-badge live-badge--cyan mono">
              广度均值 {b2.breadth_mean != null ? `${(b2.breadth_mean * 100).toFixed(1)}%` : "—"} · 系数 {(b2.two_book_scalar * 100).toFixed(0)}%
            </span>
          </div>
          <div className="live-progress-track">
            <div
              className="live-progress-fill live-progress-fill--cyan"
              style={{ width: `${((b2.breadth_mean ?? 0) * 100).toFixed(1)}%` }}
            />
          </div>
          <div className="live-gauge-meta muted mono">
            <span>40/50/60D 站上均线占比: {formatPct0(b2.breadth_40d)} / {formatPct0(b2.breadth_50d)} / {formatPct0(b2.breadth_60d)}</span>
            <span>斜坡区间: [40%, 60%] (Book B {(b2.book_b_ramp * 100).toFixed(0)}%)</span>
          </div>
        </div>

        <div className="live-gauge-card">
          <div className="live-gauge-head">
            <span className="live-gauge-title">第 3 层 · D1 截面过热缩放计</span>
            <span className="live-badge live-badge--violet mono">
              缩放系数 {(d1.scalar * 100).toFixed(1)}%
            </span>
          </div>
          <div className="live-progress-track">
            <div
              className="live-progress-fill live-progress-fill--violet"
              style={{ width: `${(d1.scalar * 100).toFixed(1)}%` }}
            />
          </div>
          <div className="live-gauge-meta muted mono">
            <span>14/21/28D 离散度: {formatPct1(d1.dispersion_14d)} / {formatPct1(d1.dispersion_21d)} / {formatPct1(d1.dispersion_28d)}</span>
            <span>252D 分位网格 P(70,75,80) 防高潮回撤</span>
          </div>
        </div>
      </div>

      <div className="live-leaderboard-wrap">
        <div className="live-subhead">
          <span>第 4 & 5 层 · Top-20 实时市值池动量与 A6 比特币跨栏选币榜</span>
          <span className="muted mono" style={{ fontSize: 11 }}>
            BTC Uni5 基准分: {formatSignedDecPct(funnel.btc_uni5_score)} · 前三合格均值:{" "}
            {formatSignedDecPct(funnel.top3_eligible_mean_score)}
          </span>
        </div>

        <div style={{ overflowX: "auto" }} role="region" aria-label="Top-20 选币榜滚动区">
          <table aria-label="Top-20 实时动量选币榜" className="live-table">
            <thead>
              <tr>
                <th>排名</th>
                <th>币种 / 合约</th>
                <th>最新收盘价</th>
                <th>Uni5 动量分 (10..42D)</th>
                <th>快线共振 (14/21/28D)</th>
                <th>相对 BTC 超额 (A6 跨栏)</th>
                <th>龙头梯队状态</th>
                <th>60D 年化波动</th>
                <th>目标仓位</th>
              </tr>
            </thead>
            <tbody>
              {(funnel.leaderboard ?? []).map((row) => (
                <LeaderboardRowView key={row.asset} row={row} gateOpen={g4p.gate_open} />
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </Card>
  );
}

function LeaderboardRowView({ row, gateOpen }: { row: LiveLeaderboardRow; gateOpen: boolean }) {
  const statusMeta = getFrontierBadge(row.top3_frontier_status);
  const fastCount = Math.round(row.fast_agree_ratio * 3);
  const isTargetActive = row.target_weight > 0.0001;

  return (
    <tr className={isTargetActive ? "live-row--active" : undefined}>
      <td className="mono muted">#{row.rank}</td>
      <td>
        <span className="mono" style={{ fontWeight: 700 }}>{row.symbol}</span>
        <span className="mono muted" style={{ fontSize: 11, marginLeft: 6 }}>{row.bitget_symbol ?? ""}</span>
      </td>
      <td className="mono">{row.close != null ? `$${formatPrice(row.close)}` : "—"}</td>
      <td className="mono">
        <span className={(row.uni5_score ?? 0) > 0 ? "live-pos-text" : "muted"}>
          {formatSignedDecPct(row.uni5_score)}
        </span>
      </td>
      <td className="mono">
        <span className="live-pips" aria-hidden="true">
          {[0, 1, 2].map((idx) => (
            <span
              key={idx}
              className={idx < fastCount ? "live-pip live-pip--on" : "live-pip"}
            />
          ))}
        </span>
        <span style={{ marginLeft: 6 }}>{Math.round(row.fast_agree_ratio * 100)}%</span>
      </td>
      <td className="mono">
        <span className={(row.vs_btc_excess ?? 0) >= 0 ? "live-pos-text" : "muted"}>
          {row.asset === "bitcoin" ? "基准 (BTC)" : formatSignedDecPct(row.vs_btc_excess)}
        </span>
        <span className="muted" style={{ fontSize: 11, marginLeft: 6 }}>
          ({row.hurdles_passed}/4 栏)
        </span>
      </td>
      <td>
        <span className={`live-badge live-badge--${statusMeta.tone}`}>
          {statusMeta.label}
        </span>
      </td>
      <td className="mono muted">
        {row.vol_60d != null ? `${(row.vol_60d * 100).toFixed(1)}%` : "—"}
      </td>
      <td className="mono">
        {isTargetActive ? (
          <span className="live-badge live-badge--gold">
            {(row.target_weight * 100).toFixed(1)}%
          </span>
        ) : (
          <span className="muted">
            0.0%{!gateOpen && row.top3_frontier_status === "TOP1_LEADER" ? " (门控休眠)" : ""}
          </span>
        )}
      </td>
    </tr>
  );
}

function PositionsBufferCard(props: {
  positions: LivePositionRow[];
  preCutoverNotice: string | null;
}) {
  return (
    <Card ariaLabel="持仓强平安全垫监控">
      <SectionHeader
        rightSlot={
          <span className="mono muted" style={{ fontSize: 11 }}>
            {props.positions.length} 条当前持仓 · 目标保证金率 51.5%
          </span>
        }
      >
        实盘持仓与 50% 强平安全垫 · POSITIONS & LIQ BUFFER
      </SectionHeader>

      {props.preCutoverNotice && props.positions.length > 0 ? (
        <div className="live-inline-notice">
          提示：以下为切换前旧轨 `LS104` 遗留空单快照，将于 <strong>09:05 北京时间</strong> 自动发出 `reduceOnly` 平仓单全数收回为 100% 现金。
        </div>
      ) : null}

      {props.positions.length === 0 ? (
        <div className="live-empty-cash">
          <span className="live-badge live-badge--emerald">100% 纯现金 · 0 持仓</span>
          <p className="muted" style={{ margin: "8px 0 0", fontSize: 13 }}>
            当前账户无任何合约持仓与强平风险，闲置资金可安心用于外部资金费率套利。
          </p>
        </div>
      ) : (
        <div style={{ overflowX: "auto" }} role="region" aria-label="持仓表滚动区">
          <table aria-label="实盘持仓强平缓冲表" className="live-table live-table--compact">
            <thead>
              <tr>
                <th>合约 / 方向</th>
                <th>数量 / 名义价值</th>
                <th>开仓价 → 标记价</th>
                <th>逐仓保证金率</th>
                <th>强平价 & 安全垫</th>
                <th>保护止损</th>
                <th>浮动盈亏</th>
              </tr>
            </thead>
            <tbody>
              {props.positions.map((pos) => (
                <tr key={`${pos.symbol}-${pos.side}`}>
                  <td className="mono">
                    <strong>{pos.symbol}</strong>{" "}
                    <span className={pos.side === "long" ? "live-badge live-badge--emerald" : "live-badge live-badge--amber"}>
                      {pos.side === "long" ? "做多" : "做空"} {pos.leverage.toFixed(0)}x
                    </span>
                  </td>
                  <td className="mono">
                    {pos.qty} · ${pos.notional_usdt.toFixed(2)}
                  </td>
                  <td className="mono">
                    ${formatPrice(pos.entry_price)} → ${formatPrice(pos.mark_price)}
                  </td>
                  <td className="mono">
                    ${pos.isolated_margin_usdt.toFixed(2)} ({pos.margin_ratio_pct.toFixed(1)}%)
                  </td>
                  <td className="mono">
                    <div>
                      {pos.liquidation_price != null ? `$${formatPrice(pos.liquidation_price)}` : "—"}
                      {pos.distance_to_liq_pct != null ? (
                        <span
                          className={pos.buffer_healthy ? "live-pos-text" : "live-neg-text"}
                          style={{ marginLeft: 6 }}
                        >
                          (+{pos.distance_to_liq_pct.toFixed(1)}%)
                        </span>
                      ) : null}
                    </div>
                  </td>
                  <td className="mono muted">
                    {pos.stop_loss_price != null ? `$${formatPrice(pos.stop_loss_price)}` : "无 (纯多头)"}
                  </td>
                  <td className={pos.unrealised_pnl_usdt >= 0 ? "mono live-pos-text" : "mono live-neg-text"}>
                    {formatSignedUsdt(pos.unrealised_pnl_usdt)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

function RecentFillsCard({ fills }: { fills: LiveFillRow[] }) {
  return (
    <Card ariaLabel="最近调仓成交与费率记录">
      <SectionHeader
        rightSlot={
          <span className="mono muted" style={{ fontSize: 11 }}>
            Maker 2.0 bps vs Taker 6.0 bps
          </span>
        }
      >
        最近调仓成交记录 · MAKER / TAKER FILLS
      </SectionHeader>

      {fills.length === 0 ? (
        <div className="muted" style={{ padding: "24px 0", fontSize: 13 }}>
          暂无最近成交记录
        </div>
      ) : (
        <div style={{ overflowX: "auto" }} role="region" aria-label="成交记录滚动区">
          <table aria-label="最近调仓成交表" className="live-table live-table--compact">
            <thead>
              <tr>
                <th>日期</th>
                <th>合约 / 动作</th>
                <th>均价 × 数量</th>
                <th>成交额</th>
                <th>执行角色</th>
                <th>实付费率</th>
              </tr>
            </thead>
            <tbody>
              {fills.slice(0, 10).map((fill, index) => (
                <tr key={`${fill.order_id}-${index}`}>
                  <td className="mono muted" title={fill.date} style={{ whiteSpace: "nowrap" }}>
                    {fill.date.length >= 10 ? fill.date.slice(5, 10) : fill.date}
                  </td>
                  <td className="mono" title={fill.symbol} style={{ whiteSpace: "nowrap" }}>
                    <strong>{fill.symbol.replace(/USDT$/, "")}</strong> · {fill.action}
                  </td>
                  <td className="mono" style={{ whiteSpace: "nowrap" }}>
                    ${formatPrice(fill.avg_price)} × {fill.qty}
                  </td>
                  <td className="mono" style={{ whiteSpace: "nowrap" }}>${fill.notional_usdt.toFixed(2)}</td>
                  <td style={{ whiteSpace: "nowrap" }}>
                    <LiquidityBadge fill={fill} />
                  </td>
                  <td
                    className="mono"
                    title={`实付手续费 $${fill.fee_usdt.toFixed(4)} USDT`}
                    style={{ whiteSpace: "nowrap" }}
                  >
                    <div className={fill.realized_fee_bps <= 3.0 ? "live-pos-text" : "muted"}>
                      {fill.realized_fee_bps.toFixed(2)} bps
                    </div>
                    <div className="muted" style={{ fontSize: 10 }}>
                      ${fill.fee_usdt.toFixed(4)}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

function LiquidityBadge({ fill }: { fill: LiveFillRow }) {
  if (fill.liquidity_role === "MAKER") {
    return (
      <span className="live-badge live-badge--emerald mono">
        MAKER 100%{fill.child_leg_count > 1 ? ` · ${fill.child_leg_count}腿` : ""}
      </span>
    );
  }
  if (fill.liquidity_role === "BLENDED") {
    return (
      <span className="live-badge live-badge--violet mono">
        混合 {fill.maker_share_pct.toFixed(0)}% Maker · {fill.child_leg_count}腿
      </span>
    );
  }
  return (
    <span className="live-badge live-badge--amber mono">
      TAKER{fill.child_leg_count > 1 ? ` · ${fill.child_leg_count}腿` : ""}
    </span>
  );
}

function AutomationGatesCard({ gates }: { gates: LiveGateStatus[] }) {
  return (
    <Card ariaLabel="自动化任务与安全审计健康状态">
      <SectionHeader
        rightSlot={
          <span className="mono muted" style={{ fontSize: 11 }}>
            08:18 预备 · 09:05 执行 · 19:00 巡检 (北京时间)
          </span>
        }
      >
        每日自动化流水线与六重安全门禁 · PIPELINE & AUDIT GATES
      </SectionHeader>

      <div className="live-gates-grid" role="list" aria-label="安全审计门禁列表">
        {gates.map((gate) => {
          const tone =
            gate.state === "ok" ? "emerald" : gate.state === "error" ? "rose" : "amber";
          const stateText =
            gate.state === "ok" ? "✓ 通过" : gate.state === "error" ? "✕ 异常" : "⏳ 待执行";
          return (
            <div key={gate.id} role="listitem" className="live-gate-tile">
              <div className="live-gate-tile__top">
                <span style={{ fontWeight: 600, fontSize: 13 }}>{gate.label}</span>
                <span className={`live-badge live-badge--${tone} mono`}>{stateText}</span>
              </div>
              <div className="live-gate-tile__detail">{gate.detail}</div>
              <div className="live-gate-tile__foot mono muted">
                <span>{gate.schedule}</span>
                {gate.checked_at ? <span>{formatUtcShort(gate.checked_at)}</span> : null}
              </div>
            </div>
          );
        })}
      </div>
    </Card>
  );
}

function getHandoffTheme(
  regimeState: LiveHandoffPayload["regime_state"],
  cutoverPending: boolean,
): {
  tone: "emerald" | "amber" | "rose" | "cyan";
  headline: string;
} {
  if (regimeState === "PRE_OPEN_RECLAIM_WARNING") {
    return {
      tone: "rose",
      headline: "08:18 盘前开仓预警 · 请于 09:05 前从套利回收保证金！",
    };
  }
  if (regimeState === "ACTIVE_TREND") {
    return {
      tone: "cyan",
      headline: "L106 趋势多头持仓运行中 · 套利按剩余配额运行 (PROPORTIONAL_CAP)",
    };
  }
  if (regimeState === "WARMUP_DRAIN") {
    return {
      tone: "amber",
      headline: "BTC 接近唤醒均线 (≥ -4.0%) · 套利进入只减不增排空期 (DRAIN_ONLY)",
    };
  }
  if (cutoverPending) {
    return {
      tone: "amber",
      headline: "待 09:05 自动平空切换至 100% 现金（L106 已处空仓信号 · 切换后全额套利）",
    };
  }
  return {
    tone: "emerald",
    headline: "100% 空仓安全期 · 可全额运行外部资金费率套利 (FULL_DEPLOY)",
  };
}

function getFrontierBadge(status: LiveLeaderboardRow["top3_frontier_status"]): {
  tone: "emerald" | "gold" | "cyan" | "muted" | "rose";
  label: string;
} {
  switch (status) {
    case "TOP1_LEADER":
      return { tone: "gold", label: "★ 榜首龙头" };
    case "TOP3_FRONTIER":
      return { tone: "emerald", label: "前三梯队" };
    case "HYSTERESIS_HOLD":
      return { tone: "cyan", label: "缓冲保留" };
    case "BELOW_FRONTIER":
      return { tone: "muted", label: "低于门槛" };
    case "FAIL_BTC_HURDLE":
      return { tone: "muted", label: "未跑赢BTC" };
    case "NEGATIVE_MOMENTUM":
      return { tone: "muted", label: "动量为负" };
  }
}

function formatUsdt(val: number): string {
  return val.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function formatSignedUsdt(val: number): string {
  const sign = val >= 0 ? "+" : "-";
  return `${sign}$${Math.abs(val).toFixed(2)}`;
}

function formatPrice(val: number): string {
  if (val >= 1000) {
    return val.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  if (val >= 1) {
    return val.toFixed(4).replace(/\.?0+$/, (m) => (m.startsWith(".") ? ".00" : ""));
  }
  return val.toFixed(5);
}

function formatSignedPctRaw(val: number): string {
  return `${val >= 0 ? "+" : ""}${val.toFixed(2)}%`;
}

function formatSignedDecPct(val: number | null | undefined): string {
  if (val == null) return "—";
  const pct = val * 100;
  return `${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%`;
}

function formatPct0(val: number | null | undefined): string {
  return val == null ? "—" : `${(val * 100).toFixed(0)}%`;
}

function formatPct1(val: number | null | undefined): string {
  return val == null ? "—" : `${(val * 100).toFixed(1)}%`;
}

function formatUtcShort(raw: string): string {
  const clean = raw.trim();
  if (clean.length >= 16) {
    return `${clean.slice(0, 10)} ${clean.slice(11, 19)} UTC`;
  }
  return clean;
}
