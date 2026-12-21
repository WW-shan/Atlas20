# Atlas20 Bitget USDT-M 衍生品实盘 Runbook

> 当前启用的默认实盘 track：**`PR2026-12-L106-PURELONG-SMOOTH-G125-M090`**
> （`l106-purelong-g125-m090`），伴随极简影子轨道 **`PR2026-12-L106-PURELONG-MINDOF-G125-M090`**（`make shadow-l106-mindof`）。
> `ls104-g175-m090`（`PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090`）与 `ls45-g125`（`PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21`）完整保留为独立可回滚 profile，状态文件与成交流水绝不跨轨道共用。
>
> - 标的：Bitget **USDT-M 永续**；当前 `L106` 为**纯多头（Pure Long-Only）**（`direction=long_only`、`short_scale=0.0`、`short_stop_loss_pct=null`；目标账本为空时为 **100% USDT 现金**）；执行器底层保留完整有符号 `CLOSE` 平仓与空头止损归一化能力，用于切换期平除遗留空头及多空回滚轨道；
> - `L106-Smooth` 信号内核：`Uni5 = (10,14,21,28,42)D` 五周期等权动量 × `{14,21,28}D` 连续快周期正收益比例、`1D` 日度评估 + `Top-3 Mean` `(0.80,0.95,1.10)` 领涨前沿均值迟滞、`score > 0` 绝对正动量 + `{0,1,2,3%}` 四阈值平滑相对 BTC 回退、`G4p` 正盈余波动率归一化 `(75,100,125)D × (1,2,3)σ_60` BTC 斜坡、`B2` 双账本 `(40,50,60)D` `[0.40,0.60]` 广度斜坡、`D1` `(14,21,28)D × P(70,75,80)` 平滑离散度乘数、`P0 = None`（零事后止盈锁、零 `STRONGER21` 再分配）；
> - `L106` 敞口限制：多头 `1.25x`、空头 `0.0x`、目标 **gross 硬上限 1.25x 权益**；
> - 交易所杠杆配置 **4x isolated**，单腿逐仓保证金目标采用统一三项式 `uPnL` 感知 **50%** 缓冲；
> - 组合 isolated-margin utilization 硬上限 **0.90**；
> - 盘前准备在 **00:18 UTC（北京 08:18）** 运行并签发内容寻址 `prepared.json` 及 Schema `1.0` 闲置资金交接快照 `capital_handoff.json`（不下单）；信号账本、live-parity 回测和实盘统一使用 **T+1 01:05 UTC（北京 09:05，收盘后 +1h5m）**；独立只读巡检在 **11:00 UTC（北京 19:00）** 运行；同时支持 macOS `launchd` 与 Linux `systemd`（`ops/systemd/`、`ops/install_linux_server.sh`，见 `docs/operations/linux_server_deployment.md`）；旧 03:00 UTC 报告只作为 legacy 对照；
> - 实盘执行路由：Bitget UTA v3（`/api/v3/*`，Maker `2.0 bps` / Taker `6.0 bps`）默认启用 **Smart Maker-First**（`--execution-mode auto`：`L106` 解析为 `post_only -> ±15 bps IOC collar -> market`，回滚轨道解析为 `ioc_collar`）；保守回测成本口径 20 bps，funding 使用 Bitget exact（`missing=error`）；
> - 研究记录：`RESEARCH.md` §00.172–00.173（原 LS104 记录见 §00.152 / §00.171，执行与数据链硬化见 §00.153–00.155 / §00.166–00.171）；
> - 当前实盘冻结账本：`reports/l106_live_g125/`；执行态、成交流水与套利交接/统一看板快照：`reports/l106_live_g125_live/`（含 `capital_handoff.json`、`dashboard_snapshot.json` 与 `GET /api/live/handoff`）、`data/l106_g125_execution_state.json`。
>
> 本文只描述执行与恢复，不允许在实盘中临时改参数。运行时代码和状态优先于本文摘要。

三个 profile 的隔离文件（状态、journal、prepared 回执与 `.KILL` 互不共享，仅共用进程级执行锁 `data/derivatives_execution.lock`）：

| Profile | Spec | 方向 | Leverage | Gross cap | Margin cap | Targets / live reports / state / kill |
|---|---|---|---:|---:|---:|---|
| **`l106-purelong-g125-m090`** *(当前默认)* | `PR2026-12-L106-PURELONG-SMOOTH-G125-M090` | Pure Long (`0.0x` short) | 4x | 1.25x | 0.90 | `reports/l106_live_g125/`, `reports/l106_live_g125_live/`, `data/l106_g125_execution_state.json`, `data/l106_g125_execution.KILL` |
| `ls104-g175-m090` *(保留回滚)* | `PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090` | Long-Short (`0.50x` short) | 4x | 1.75x | 0.90 | `reports/ls45_live_g175/`, `reports/ls45_live_g175_live/`, `data/ls45_g175_execution_state.json`, `data/ls45_g175_execution.KILL` |
| `ls45-g125` *(保留回滚)* | `PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21` | Long-Short (`0.25x` short) | 2x | 1.25x | 0.85 | `reports/ls45_live_g125/`, `reports/ls45_live_g125_live/`, `data/ls45_g125_execution_state.json`, `data/ls45_g125_execution.KILL` |

持久选择写入仓库内、无凭据的 `config/track.env`：

```sh
ATLAS20_TRACK_PROFILE=l106-purelong-g125-m090
```

wrapper 只在环境没有显式设置 `ATLAS20_TRACK_PROFILE` 时读取该文件；文件缺失或变量为空会直接
`exit 1`，不会静默回退到旧轨道。

### 0.1 `LS104 -> L106` 首轮 Bootstrap 切换平空行为与一行回滚规程

1. **首轮 `--bootstrap-track` 自动平除遗留空头**：
   - 在 `l106-purelong-g125-m090` 首次 `09:05` 实盘执行前，磁盘上不存在 `data/l106_g125_execution_state.json` 与 `reports/l106_live_g125_live/journal.csv`，`Makefile` 的 `execute-live-plan-l106` 会通过 `L106_BOOTSTRAP_ARG` 自动传入 `--bootstrap-track`；
   - 即便 `reports/l106_live_g125/oos_targets.csv` 当前最新状态为 **100% 现金空仓**（全部资产目标权重为 `0.0`，或为纯多头账本），计划器与执行器仍会将 Bitget 账户实时持仓与 `L106` 目标账本逐合约比对，对原 `LS104` 遗留的全部在持空头腿（如 `BTCUSDT, NEARUSDT, SOLUSDT, ZECUSDT`）发出 `CLOSE`（`buy`, `reduceOnly`）市价平仓单，并在成交确认后撤销/清理残留的交易所策略止损单；
   - `frozen_config.short_stop_loss_pct = null` 在纯多头/空仓状态下干净通过计划、执行、数据/会计审计、`audit-live-l106` 与 `monitor_live_track.py`；原 `LS45 + LS104` 时期已成交的历史订单精确登记在 `reports/l106_live_g125_live/prior_track_order_registry.json`，不混入 `L106` 的 PnL/funding 台账，同时原 `data/ls45_g175*`、`reports/ls45_live_g175*`、`data/ls45_g125*`、`reports/ls45_live_g125*` 保持 **100% 原样不动**。
2. **一行回滚至 `ls104-g175-m090` 或 `ls45-g125`**：
   - 持久回滚只需将 `config/track.env` 改回 `ATLAS20_TRACK_PROFILE=ls104-g175-m090`（或 `ATLAS20_TRACK_PROFILE=ls45-g125`）；单次命令级临时覆盖可直接执行：
     ```sh
     # 一行回滚执行至 LS104-G175-M090（4x isolated / 1.75x gross / 0.90 margin cap）：
     ATLAS20_TRACK_PROFILE=ls104-g175-m090 ops/run_derivatives_prepare.sh && ATLAS20_TRACK_PROFILE=ls104-g175-m090 ops/run_derivatives_daily.sh ARGS=--allow-late-execution

     # 一行回滚执行至 LS45-G125（2x isolated / 1.25x gross / 0.85 margin cap）：
     ATLAS20_TRACK_PROFILE=ls45-g125 ops/run_derivatives_prepare.sh && ATLAS20_TRACK_PROFILE=ls45-g125 ops/run_derivatives_daily.sh ARGS=--allow-late-execution
     ```
   - 回滚注意事项：若 `L106` 运行期间产生了新的交易所成交，回滚前须将这些 `L106` 成交订单补充登记入目标回滚轨道的 `prior_track_order_registry.json`（或先完成对账），且回滚至低杠杆/低上限轨道（如 `ls45-g125` 2x / 1.25x）时必须确认账户持仓已满足目标轨道的风险与杠杆约束，不得只切配置留下超限仓位。

---

## 1. 当前自动化拓扑

### 1.1 08:18 准备、09:05 执行 + 独立只读巡检

| 节点 | 北京时间 | 作用 | 日志 |
|---|---|---|---|
| 准备阶段 | 08:18 | CMC/交易所面板 → Bitget 输入 → Top50 → 冻结信号 → 全部必要审计 → 发布绑定 receipt；**不下单** | `~/Library/Logs/atlas20-derivatives-prepare.log` |
| 执行阶段 | 09:05 | 验证 receipt 后进入原执行器，刷新报价、复核数据/账户/幂等并下单 | `~/Library/Logs/atlas20-derivatives-execute.log` |
| 只读巡检 | 19:00 | 独立核对账户、止损、保证金、执行状态与数据；不下单 | `~/Library/Logs/atlas20-live-monitor.log` |

准备阶段设在 08:18（00:18 UTC，对齐 CMC T90 ≈ 00:20 UTC 终态窗口）为数据发布和计算留出充足余量（正常准备耗时 <2 分钟，最坏重试仍在 08:40 前完成），不是把成交时间提前。只有全部准备步骤成功，
`scripts/live_execution_preparation.py` 才原子发布 `prepared.json`。它绑定 track/spec、
数据日、执行日、targets/manifest/data/warmup/market_fill 指纹；任一文件变化、执行日不符或 receipt 无效，
09:05 执行都会失败关闭。不会重新生成另一份信号替代准备失败的结果。

```text
08:18  ops/run_derivatives_prepare.sh
         -> hold data/derivatives_execution.lock across full pipeline
         -> make prepare-live-l106  (rollback profile dispatches prepare-live-ls104 / ls45)
         -> refresh -> Bitget -> Top50 -> frozen L106 signal
         -> data/symbol/contract/signal audits (panel lag <= 0d)
         -> make publish-live-preparation-l106  (writes prepared.json + capital_handoff.json; no order executor)

09:05  ops/run_derivatives_daily.sh
         -> wait for data/derivatives_execution.lock if prepare overran
         -> make execute-live-plan-l106
         -> --require-prepared --prepared-receipt reports/l106_live_g125_live/prepared.json
         -> Smart Maker-First (post_only -> ±15 bps IOC collar -> market) + updates capital_handoff.json
         -> existing data/account/quote/idempotency/margin/stop gates

19:00  ops/run_live_monitor.sh
         -> scripts/monitor_live_track.py --notify
```

调度宿主兼容 **macOS `launchd`**（`make install-launchd` / `make status-launchd`）与 **Linux 云服务器 `systemd`**（`ops/systemd/atlas20-{prepare,execute,monitor}.{service,timer}`，通过 `ops/install_linux_server.sh` 或 `make install-systemd` / `make status-systemd` 安装；2GB 服务器默认由 `:8787` 统一看板零常驻内存直读 `dashboard_snapshot.json` / `capital_handoff.json`，独立 `atlas20-dashboard.service` `127.0.0.1:8788` 可通过 `--enable-standalone-web` 按需启用并受 `MemoryMax=180M` 约束；`prepare` 与 `execute` timer 强制 `Persistent=false` 严禁晚重启自动补单，批处理单元绑定 `MemoryMax=600M`、`Nice=10`、`CPUWeight=25` 以保障同机低延迟进程零抢占；详见 `docs/operations/linux_server_deployment.md`）。

### 1.2 执行时钟

- 回测、target ledger 和实盘统一使用 **T+1 01:05 UTC = 北京 09:05**；
- 回测成交价使用 Bitget 01:00 UTC 的 1H market open；
- 日线信号只依赖已完成的日线数据，不等待 01:00 的 mark bar；
- 执行器仍拒绝未来执行时间，但不再因“晚于 09:05 若干小时”拒绝当前计划；
  人工补跑也必须通过同一份数据、指纹、实时报价、幂等和账户安全校验；
- 01:00 的 fill bar 由执行器现场校验，而不是让一个独立信号任务等待它。

### 1.3 信号与数据边界

- 08:18 的准备链全程持有进程级 `data/derivatives_execution.lock`（内部 `top50-readiness` 通过 `ATLAS20_EXECUTION_LOCK_HELD=1` 可重入复用同一把锁，避免自死锁），刷新上一完整 UTC 日的 CMC 面板、Bitget mark/market/funding
  与 Top50 readiness。`refresh_daily_data.py` 在 08:18 准备阶段启用有限次重试
  （默认 5 次、间隔 240 秒），在仍有重试机会时先快速检查锚点资产（`bitcoin`/`ethereum`）的 CMC `D-1` 收盘是否已终态落盘，未就绪则跳过耗时的全量 JSON 重建直接等待下一轮重试；并对 CoinGecko 历史整点收盘做累积合并及早间滞后绕过
  3 小时 TTL；某资产最终仍缺真实行、或末日成交量不完整时，宁可保持面板在完整日并停止交易，
  也不能填零、沿用陈旧价格或伪造市值；`prepare-live-l106`（及回滚 `prepare-live-ls104`）中的 `audit-data-chain` 显式启用 `--max-panel-lag-days 0`，禁止慢日滞后 1 天的面板流入准备回执；
- `derivatives-live-data` 与 `audit-data-l106`（及回滚 `audit-data-ls104`）均对齐到当日 01:05 UTC 成交时钟的
  funding 结算截止线（要求 00:00 UTC 结算已发布），同时校验 `candles/*_market.csv` 成交 K 线完整性与新鲜度，并对短暂延迟的合约执行有限轮询，
  避免 08:18 准备通过而 09:05 执行因缺少 00:00 UTC funding 硬失败；`audit_derivatives_data.py` 对 `target_weight == 0` 的平仓目标行不再要求全杠杆/新鲜度门禁阻塞退场；
- 08:18 准备链与 09:05 执行链在 macOS 上均校验本机时区偏移必须为 `+0800`（`Asia/Shanghai`），任一步失败时，`ops/run_derivatives_prepare.sh` 与 `ops/run_derivatives_daily.sh` 都会立刻通过
  `scripts/notify_live_failure.py` 发送 Telegram 告警并保持非零退出码；`ops/protect_live_logs.sh` 在维持 `uappnd` 防清理保护的同时提供按文件大小受控轮转；
- 09:05 包装脚本与执行器在启动前会对 `data/derivatives_execution.lock` 做有限等待（包装脚本排空唤醒合并的 prepare，执行器默认 60 秒）；
  若等待后锁仍被占用，改为 fail closed 并发送 Telegram 告警（不覆盖 `latest.json`），
  不再静默返回 0；
- 新上市/新纳入资产只从实际首个有效观测日起参与；需要指标自身有足够观测时才
  发出该指标信号，不能要求它拥有上市前历史，也不能回填不存在的 OOS 历史；
- 同一个准备进程先构建 READY Top50，再构建冻结 targets/manifest。上一步成功退出就是
  下一步的开始边界，不再生成、等待或检查 `derivatives_data_ready.json`；
- Top50 生成后不再紧跟一次重复的 `top50-readiness-check`；target 的
  executable-universe 承诺、输入指纹与回测等价审计仍必须一致；
- 执行器下单前重新读取真实数据、报价和账户，并重新计算输入指纹，防止构建完成后
  文件被替换。它验证逐仓、杠杆、保证金缓冲、20% mark-price 止损、订单幂等、
  实际成交数量/费用及止损归一化；
- 任何 kill switch、真实数据不完整、manifest 不一致、报价不新鲜、账户异常或止损
  未确认都会停止新风险。纯粹“现在太晚”不再被当作数据或账户不安全。
### 1.4 失败处理

数据、信号或执行任一节点失败时：

1. 不安装自动重试计时器，也不执行旧 prepare/finalize 回退链；
2. 19:00 巡检读取真实账户、state、journal 和审计，报告异常；
3. 负责人确认后运行 `ops/run_derivatives_prepare.sh`，再以
   `ops/run_derivatives_daily.sh ARGS=--allow-late-execution` 显式人工补跑；
   `make derivatives-live-l106`（回滚轨道对应 `make derivatives-live-ls104`；均已默认向执行步传入 `--allow-late-execution` 并将其与准备步隔离）会串行完成同样两步；
4. 补跑重新刷新并验证真实数据、当前报价和账户，不能改变回测冻结的 01:05 时钟或绕过幂等。

## 2. 信号与执行时点

事件账本每行包含权威字段 `execution_hint`。当前 `L106`（及保留回滚轨道 `LS104` / `LS45`）账本固定为：

```text
signal_date D 00:00 UTC
execution_hint D+1 01:05 UTC
```

这个字段描述**该事件行**的统一执行口径（T+1 +1h5m），与 live-parity 回测和
实盘执行一致。每日自动执行不能直接拿事件行当窗口：如果账本连续多日没有新事件，
它会被误判为“数天前的任务已过期”。
执行器改为从 manifest 的最新已完成数据日计算：

```text
daily_execution_hint = manifest.signal_end_date + 1 day + 1 hour 5 minutes
                     = signal_end_date + T+1 01:05 UTC
```

live-parity 回测的 `engine_end` 必须覆盖这个执行点。由于引擎区间是右开区间，且
`01:05` 会 floor 到 `01:00` mark bar，runbook 使用：

```text
engine_end = signal_end_date + 1 day + 1 hour 5 minutes + 1 second
           = signal_end_date + T+1 01:05:01 UTC
```

若仍以 `signal_end_date + 1 day 00:00` 结束，目标账本虽然存在，最后一批 OPEN/CLOSE
却不会进入回测成交、持仓、量化和止损统计；`audit-signal-l106`（及 `audit-signal-ls104`）会因此硬失败。

目标事件第一次应用时，计划器按当时真实权益 × 目标权重下单，并把每个腿的
`target_quantities` 冻结到 `active_event`。此后：

- 没有新目标行时，保留同方向持仓的价格漂移，不按旧权重每天重新贴回目标；
- 只关闭方向错误、计划外风险，并维护逐仓保证金和止损；
- 上次 OPEN/INCREASE 失败、事件仍为 `partial` 时，重试按冻结币数量补齐，不按今日权益重算；
- 某条腿已经被交易所策略止损平掉时，本事件剩余期间该 symbol 的目标强制为 0，
  不重新开仓；只有新的目标事件才解除；
- 止损校验、实际数量审计、账户对账和 journal 每天都按 `daily_execution_hint` 运行。

因此事件信号可以显示旧信号日，但定时任务不会因为“今天没有新交易事件”而失效。

实盘主任务在 01:05 UTC 开始，信号只使用 D 日收盘及之前的数据。全天只有一个执行时点：

```text
01:05 UTC = 09:05 北京  single execution attempt
```

定时任务每天只在 01:05 UTC 启动，不安装自动重试计时器。真实数据、当前报价与幂等检查通过的
人工补跑不再被 01:20 UTC 的纯时间门槛拒绝；失败日不能被误记为已完成。人工补跑不会自动
发生，仍须先核对账户与计划。

---

## 3. 两阶段链幂等与失败处理

1. **准备入口** `ops/run_derivatives_prepare.sh`：按固定 profile 完成数据、Top50、
   信号与必要审计并发布 receipt；**执行入口** `ops/run_derivatives_daily.sh` 只调用执行器。
2. **巡检入口** `ops/run_live_monitor.sh`：只读核对账户、目标、止损、journal、审计和新鲜度；
   异常才告警，不能下单或重建目标。

执行器自身保留的安全门禁：

- 持有 `data/derivatives_execution.lock` 的进程级 `flock`（L106/LS104/LS45 共用）；另一个实例直接退出；
- mark 新鲜度硬阈值 30h；日线信号只要求上一完整日线收盘，不要求 00:00 hourly mark bar；
- 目标账本评估日必须等于数据最新可判定日；
- `manifest.targets_sha256` 必须与 `oos_targets.csv` 字节哈希一致，防止“新账本 + 旧 manifest”
  或进程中断留下的半写账本被当成完整目标；
- 实时 ticker 不得超过 120s、价格必须可用；
- account equity 不低于 20 USDT；
- kill switch 文件存在时拒绝一切操作；
- 每个 run day + `targets_sha256` 只允许一个 `ok`；`partial` 不会在当天自动补跑，留给
  19:00 巡检告警和负责人决定；
- `active_event` 保存事件日、最终应用时间、冻结方向/价格/币数量、应用状态和已止损腿；
  若硬 gross/margin cap 触发了风险缩减，额外保存 `risk_overlay.target_quantities` 作为**有效**
  数量锚点，原始事件目标仍保留在 `target_quantities`，不会静默改写 alpha 目标；
- `stop_reconciliation_through` 保存已经完整扫描过的止损历史高水位；`last_run_mode` 区分
  `execution` / `protect_only` / `reconcile_only`，防止把补账运行误读成 alpha 执行；
- 已止损腿在旧事件中永久保持目标 0，新目标事件才会重新授权同 symbol 开仓；
- 同一 run day 的 clientOid 稳定；请求超时或缺少 `orderId` 时按 clientOid 回查，避免重启
  把“已接受但响应丢失”的订单再下一遍；
- 同日手工重跑会按 `orderId/clientOid` 合并已有成交，不会用当前轮的空 `trades` 覆盖已落账成交；
- 若订单已在交易所成交、但进程在写 journal 前崩溃，下一次运行会从当日 `order-history`
  找回当前 prefix 的成交并补入 journal；
- journal/state/latest/audit/monitor/capital-flow 写入均为同目录临时文件 + `fsync` + `os.replace`；
- 成交、journal、latest.json、通知全部成功后才写 `ok`；
- journal 或 Telegram 写失败时不会把 run 标记为完成，下一次运行可以继续；
- 未捕获的顶层异常会写 `latest.json(status=error)` 并尝试发 Telegram 告警，不写 `ok`。

kill switch：

```bash
touch data/l106_g125_execution.KILL   # L106 当前默认 track：立即阻止新的执行
rm data/l106_g125_execution.KILL      # L106 当前默认 track：恢复

touch data/ls45_g175_execution.KILL   # LS104 rollback only
rm data/ls45_g175_execution.KILL      # LS104 rollback only

touch data/ls45_g125_execution.KILL   # LS45 rollback only
rm data/ls45_g125_execution.KILL      # LS45 rollback only
```

kill switch 路径必须与当前激活 profile 一致，不能误以为 LS104 或 LS45 的开关会阻断 L106。

注意：kill switch 阻止完整执行链和 `--protect-only` 的风险维护，不会自动平仓；已有仓位仍由交易所
止损及人工操作管理。只有 `--reconcile-only` 可在 kill switch 存在时运行，因为它只补记已经发生的
交易所止损与 journal，不计划、不调用下单函数。

### 3.1 Smart Maker-First 被动优先执行与外部套利闲置资金交接（Schema `1.0`）

1. **Bitget UTA v3 Smart Maker-First（`post_only -> ±15 bps IOC collar -> market`）**：
   - `scripts/execute_live_plan.py` 默认 `--execution-mode auto`（`--ioc-collar-bps 15`）：在 `PR2026-12-L106-*` 轨道自动解析为 **`maker_first`**（利用 Bitget UTA v3 `/api/v3/*` 实测 `2.0 bps` Maker vs `6.0 bps` Taker 费率），在回滚轨道（`LS104` / `LS45`）解析为 `ioc_collar`；`EMERGENCY_CLOSE`、附带 `stop_loss` 的空头单或盘口价差 `> 50 bps` 时立即旁路 `post_only`；
   - **追单与扫单边界**：被动 `post_only` 贴靠盘口挂单（最多追单 `30s`、每 `6s` 复核 BBO、最多改价 `4` 次，BBO 未变时保留原单 FIFO 队列优先级，中间价逆向漂移 `> 25 bps` 提前中止；撤单后必须 `5s` 内确认终态，未终态立即 `halt_all_orders = True` 失败关闭）→ 剩余未成交量经 **`±15 bps` `IOC` 限价保护领口**扫单 → 仍有残余再由 `market` 兜底（部分成交后 `< $5` 尾单仅在 `_minimum_trade_would_improve` 为真时补扫，且 `REDUCE` 扫单量严格不超过实时剩余持仓量）；
   - **多子单守恒对账**：部分 Maker + IOC/market 组合填写为单条逻辑父成交并附带 `child_order_ids`、`child_client_oids` 与 `child_fills`；`known_order_identities()` 与 `audit_live_track.py` 逐笔校验父子数量、加权均价、手续费总和守恒及 UTA v3 零成交撤单空 `feeDetail` 安全解析。
2. **闲置资金外部套利交接与统一看板零内存快照（`capital_handoff.json`、`dashboard_snapshot.json` & `GET /api/live/handoff`）**：
   - `08:18` 准备完成、`09:05` 执行完成及 `19:00` 巡检后均通过 `scripts/export_dashboard_snapshot.py`（及执行器内置写出）原子刷新 `reports/l106_live_g125_live/capital_handoff.json`（Schema `1.0`）与 `reports/l106_live_g125_live/dashboard_snapshot.json`（`LiveDashboardPayload` 全量快照，供同机 `:8787` 统一多策略总控台以 `0 MB` 额外常驻内存直接挂载，亦可由可选 `ops/run_dashboard_server.sh` / `make serve-dashboard` 在 `127.0.0.1:8788` 通过免鉴权 `GET /api/live/handoff` 与 `GET /api/live/dashboard` 提供 HTTP 读取），输出四态状态机：`IDLE_CASH_READY`（空仓且远离唤醒均线，可全额调配闲置现金）、`WARMUP_DRAIN`（`BTC` 距唤醒均线 `>= -4.0%`，停止新开套利并顺价差减仓）、`PRE_OPEN_RECLAIM_WARNING`（**`00:18 UTC` 提前 47 分钟预警 `01:05 UTC` 即将回收的 `incremental_reclaim_fraction` 保证金**）与 `ACTIVE_TREND`（趋势持仓期仅开放剩余闲置比例）；
   - 执行器**不内置**任何跨账户划转或 Simple Earn 自动申赎（以严格保持 UTA `usdtEquity` 对账恒等式完好；闲置抵押品仅可通过外部交接或网页端 UI `UTA Auto-Earn` 计息）。

---

## 4. 仓位方向、切轨平空与空头止损（回滚轨道保留）

### 4.1 有符号账本与纯多头 `L106` 行为

当前默认轨道 `l106-purelong-g125-m090` 为**纯多头**（`target_weight >= 0`，`short_scale = 0.0`，`short_stop_loss_pct = null`），稳态运行时从不开立或加仓空头；执行器底层完整保留有符号账本能力，以支持 `LS104 -> L106` 切轨时平除存量空头及随时回滚至多空轨道：

`target_weight > 0` 为多，`target_weight < 0` 为空。执行器：

- 开多：`buy + posSide=long`（hedge）或 `buy`（one-way）；
- 开空：`sell + posSide=short`（hedge）或 `sell`（one-way）——仅多空回滚轨道启用，`L106` 稳态不触发；
- 平多：`sell`；
- 平空：`buy`（含 `LS104 -> L106` `--bootstrap-track` 切轨时对全部无目标遗留空头腿发出的 `reduceOnly` 平仓，并在成交确认后撤销残留策略止损单）；
- 方向翻转始终先 `CLOSE`，再 `OPEN`；
- gross 使用 `Σ abs(signed_notional)`，不是净头寸；
- 目标 gross 硬上限：当前默认 **`l106-purelong-g125-m090` 为账户权益 × 1.25**（保留回滚 profile `ls104-g175-m090` 为 1.75，`ls45-g125` 为 1.25）；
- 没有新目标事件时仍保留同方向价格漂移，但如果**实际 gross 已超过硬上限**，执行器按现有
  各腿名义比例做风险降低，只发 reduce/close，不重新开仓、不加仓；这是风险 overlays，不是 alpha 再平衡；
- 若达到 cap 所需的最小减少量低于交易所最小下单额，则使用交易所允许的最小减仓量；只有连最小减仓
  也不可行时才平掉该腿，仍不得跳过 gross 硬上限。

### 4.2 空头 20% 止损（切换清理与 `ls104-g175-m090` / `ls45-g125` 回滚保护）

> 注：纯多头 `l106-purelong-g125-m090` 无空头开/加仓（`short_stop_loss_pct = null`），稳态账户无空头策略止损单；以下规则在切换至 `ls104-g175-m090` / `ls45-g125` 回滚轨道，或账户存在任何空头仓位时完整生效。

空头开/加仓时，订单本身附带：

```text
stopLoss    = 预计成交后的加权入场价 × 1.20
slTriggerBy = mark
slOrderType = market
```

计划器会按现有空头数量、已有入场价和新增订单数量计算预计加权入场价，因此加仓后止损不会停留在旧仓位的价格。

执行器成交后必须从交易所 `order-info` 回读 `stopLoss`：

- 同时核对 `stopLoss / slTriggerBy / slOrderType`，必须等于请求价格、`mark`、`market`（UI 文案仍称 mark-price）；
- 回读一致：把三字段和 `position_side / client_oid / status` 一并记录到 journal；
- 未确认：立即市价买回平掉该空头（`EMERGENCY_CLOSE`），并把本次 run 标记为 `partial`；
- 空头加仓的止损未确认时，平掉该 symbol 当前完整空头腿，而不只是新加的数量；
- 下一次运行会重新读取真实账户，不会重复开仓；
- `audit-live` 会核对 journal 中带止损的空头成交与交易所订单历史的 `stopLoss / slTriggerBy / slOrderType`。
- `audit-live` 必须独立确认实际止损价格严格早于逐仓强平价；`liquidationPrice` 缺失、非法或
  `stop >= liquidationPrice` 都硬失败。执行器在最终保护判定中也使用同一约束，不会把晚于强平的
  stop 当作有效保护。

Bitget 的策略止损是**按入场订单/加仓订单保留**，不会自动合并：

- 空头 2 → 4 加仓后，交易所会同时保留旧 `qty=2` 和新 `qty=2` 两张止损策略单；
- 空头 4 → 2 部分减仓后，交易所不会自动把两张策略单缩成一张，仍可能保留总 `qty=4`；
- 因此每轮执行在最终验仓前会把当前空头归一为**一张策略单**：`qty = 当前空头数量`，
  `stopLoss = 最新加权入场价 × 1.20`（向上取整），`slTriggerBy=mark`，`slOrderType=market`；
- 归一使用 Bitget `modify-strategy-order` 调整保留单，再用 `cancel-strategy-order` 取消重复单；
- 若同一 symbol 出现无法识别的策略单，不猜测、不修改，直接按空头止损未证实处理并 emergency close；
- 归一后重新查询交易所；必须恰好一张、数量等于当前仓位、价格等于目标止损，否则本次 run 为 `partial`；
  `audit-live` 另有“每个空头只有一张降险策略单”的独立硬检查，不能用多张合计数量绕过。

止损保护按当前空头开仓周期维护。平仓后旧 journal 中的历史 stop 不会继续保护后续重开的空头；
当前空头若没有完整的当周期入场 stop 记录，会先被 `EMERGENCY_CLOSE`。

Bitget 的策略止损行和真正平仓单不是同一个 order id：策略行变成 `status=success` 后，实际
market close 会以另一张普通订单出现，`clientOid` 也由交易所生成。执行/对账逻辑因此必须：

- 按 symbol、`side/posSide`、请求数量、触发时间 ±10 秒唯一匹配，不做模糊猜测；
- 匹配成功才写 `reason=venue_strategy_stop` 的 CLOSE，保存策略 order id、执行 order id、均价和费用；
- 多候选、零候选或数量不一致一律 hard failure；
- `active_event.stopped_symbols` 记录该事件已经止损的腿；旧事件重试时目标数量置 0，禁止重开；
- 完整止损和部分止损都落 journal；部分止损的剩余仓位由下一次风险降低路径处理并保持 `partial`；
- 只有止损历史完整扫描成功才推进 `stop_reconciliation_through`，失败不得跳过高水位。

空头止损阈值与回测一致：`entry_price × 1.20` 先按 Bitget 合约价格步长向上取整，再由
mark price 触发。回测、计划器、成交后归一化与 `audit-live` 必须使用同一价格网格。

---

## 5. 保证金与交易所限制

当前规格要求 **isolated**。自动链使用 `--require-isolated`：

- 逐仓杠杆设置失败：跳过该腿并写失败，不降级为 crossed；
- 下单时交易所拒绝逐仓：不重试 crossed，直接失败；
- 执行前持仓回读不是 isolated：阻断全部新开/加仓，只允许 reduce/close；
- 执行后持仓回读不是 isolated：增加硬失败，状态不会是 `ok`。

生产路径只设置目标方向的 isolated leverage，不要求 crossed leverage 设置成功。

若 API key 是“精英交易/跟单”类型，可能不支持逐仓、`set-margin`、one-way 或持仓模式切换。正确做法是换普通 API key，不是放宽执行器。

**2026-11-14 账户迁移与当前 key 真钱 venue drill：**

- 旧 elite/copy 账户已关闭，API 返回 `40037 Apikey does not exist`；旧账户的
  drill 报告已归到 `reports/archive/ls45_live_elite_20261113/`，不再作为当前账户证据；
- 新账户指纹 `cb05dac7a33ea24f`，`accountMode=unified`、`assetMode=multi_assets`；
  `traderType=trader`，但权限只有 `uta_trade` / `uta_mgt`，**没有**
  `copy_futures_*`；
- `traderType=trader` 本身不是 isolated 禁用条件；真正阻断的是 copy-futures 权限。
  该判断已由 `tests/test_derivatives_account.py` 固定；
- 2 NEAR 多头：2x isolated 开仓、方向/保证金/杠杆回读、立即平仓，通过；这是 LS45 时代的
  venue capability drill，LS104 的 4x 回读由独立 executor 和 audit 固化；
- 2 NEAR 空头：2x isolated 开仓，附带 `stopLoss=entry×1.20`、`slTriggerBy=mark`、
  `slOrderType=market`；交易所策略单回读通过；
- 空头 2 → 4 加仓后出现两张 `qty=2` 策略单，执行器归一为一张 `qty=4`；
  4 → 2 部分减仓后缩为 `qty=2`；清仓后策略单自动消失，全程无 emergency close；
- `set-margin(add/remove)` 在 isolated 短仓上往返成功，保证金余额回读一致；
- 所有演练完成后为 0 持仓、0 普通挂单、0 策略单；演练后权益
  **499.6296 USDT**，作为新账户 journal baseline；
- 证据：`reports/ls45_live_g125_live/account_migration.json`；
  精确 drill `orderId` 登记在
  `reports/ls45_live_g125_live/venue_drill_order_registry.json`（当前 6 笔），
  不混入生产 journal。

当前账户已在真实交易所验证满足 isolated 规格。执行状态文件带账户指纹；
`audit-live` 会拒绝旧账户或未绑定的 legacy state。

> 2026-11-14 22:14 北京，负责人明确授权使用 `--force` 做了迟到补跑，已真实成交四腿空头并
> 通过 `audit-live`；本次历史空仓状态已被 `RESEARCH.md` §00.143 取代。自动任务仍必须先通过
> 窗口、数据和全部执行门禁，不能把这次人工授权当作常规迟到交易许可。

保证金路径：

1. Symbol 先设置当前 profile 的 venue leverage；当前默认 `L106`（及回滚 `LS104`）为 **4x isolated**（回滚 `LS45` 为 2x isolated），现有持仓和待开腿都要在风险订单前做 set + readback；
2. 成交后交易所按 4x 初始占用约 25% 名义；
3. 执行器与回测统一按**三项式 `uPnL` 感知逐仓保证金目标**重算并调用 `set-margin(add/remove)`：
   `target_margin = max(0.515 * Q * P_mark, 0.515 * Q * P_mark - uPnL, I_short * 0.515 * Q * P_entry)`
   （在纯多头 `L106` 中 `I_short = 0`，退化为前两项取大），确保多头或空头浮亏（`uPnL < 0`）按 `1:1` 补足逐仓缓冲，绝不会因市值缩水反被抽走保证金侵蚀 50% 缓冲（也不会在回滚空头腿上把强平价推入 `1.20 * P_entry` 止损线之内）；
   杠杆切换可能改变 `positionBalance`，所以不能只使用下单前的静态 delta；
4. `set-margin` 对瞬时网络抖动前先重读 `current_positions()` 判定余额是否已达标（避免非幂等重复扣补），交易所拒绝 `set-margin` 时同时记录 margin note 和失败；本次 run 必须是 `partial`，后续窗口重试
   会重新读取账户并再次尝试，不能写成 `ok` 后被当日幂等跳过。若持仓模式本身不是 isolated，则按上面的硬失败处理。

---

## 6. 关键文件与状态

| 路径 | 内容 |
|---|---|
| `reports/l106_live_g125/oos_targets.csv` | **当前默认 `L106`** 冻结的纯多头目标账本（空账本行代表 `100%` 现金） |
| `reports/l106_live_g125/manifest.json` | `L106` 数据覆盖、`PR2026-12-L106-PURELONG-SMOOTH-G125-M090` 冻结参数、评估日、`4x / 1.25x / 0.90` pins |
| `reports/l106_live_g125/data_audit.json` | `L106` 数据输入、funding cadence/publication 与合约规格门禁的完整检查 |
| `reports/l106_live_g125/accounting_audit.json` | `L106` 独立回测会计与三项式逐仓保证金重放审计 |
| `reports/l106_live_g125_live/prepared.json` | `L106` 08:18 准备阶段原子签发的内容寻址绑定回执 |
| `reports/l106_live_g125_live/capital_handoff.json` | `L106` Schema `1.0` 外部套利闲置现金交接快照（08:18/09:05/19:00 原子刷新，对应 `GET /api/live/handoff`） |
| `reports/l106_live_g125_live/dashboard_snapshot.json` | `L106` `LiveDashboardPayload` 全量总控快照（`scripts/export_dashboard_snapshot.py` 原子导出，供 `:8787` 统一看板零常驻内存直读） |
| `reports/l106_live_g125_live/latest.json` | `L106` 最近一次真实执行或对账的计划/报告与状态 |
| `reports/l106_live_g125_live/journal.csv` | `L106` 每日权益、仓位、成交、资金费、notes（首次 `09:05` 实盘前不存在，以触发 `--bootstrap-track`） |
| `reports/l106_live_g125_live/audit.json` | `L106` 只读对账输出 |
| `reports/l106_live_g125_live/health.json` | `L106` 19:00 只读巡检快照 |
| `reports/l106_live_g125_live/signal_equivalence.json` | `L106` 冻结目标账本与回测引擎逐事件等价证明 |
| `reports/l106_live_g125_live/venue_symbol_audit.json` | `L106` 映射合约 `4x` 杠杆、报价与规格审计输出 |
| `reports/l106_live_g125_live/prior_track_order_registry.json` | `L106` 切换前已成交的 `LS45 + LS104` 历史生产订单精确 `orderId` 清单；只豁免历史反向对账，不继承旧轨道 PnL/funding |
| `reports/l106_live_g125_live/acknowledged_restatements.json` | `L106` 已确认重述登记表（初始为空 `{"restatements": []}`） |
| `data/l106_g125_execution_state.json` | `L106` 幂等 key/status、`active_event`、风险 overlay、止损高水位（首次 `09:05` 实盘前不存在） |
| `data/l106_g125_telegram_state.json` | `L106` Telegram 播报幂等状态 |
| `data/l106_g125_execution.KILL` | `L106` kill switch（存在即停止新执行） |
| `data/derivatives_execution.lock` | `L106 / LS104 / LS45` 共用的进程级执行锁，防止多实例或多 profile 并发下单 |
| `reports/derivatives_track_live/capital_flows.csv` | 账户级外部资金流；入金/出金不能计为策略 PnL |
| `data/raw/bitget_derivatives/merged_oos_20261112/funding_publication.json` | 每个合约的 publication request time、rate relation、interval 和文件哈希 |
| `data/raw/bitget_derivatives/merged_oos_20261112/contract_snapshots/index.json` | 合约规格变化点索引 |
| `reports/ls45_live_g175/*`、`reports/ls45_live_g175_live/*`、`data/ls45_g175_*` | 独立保留的 **`ls104-g175-m090`** 回滚轨道产物与状态（`L106` 绝不覆盖） |
| `reports/ls45_live_g125/*`、`reports/ls45_live_g125_live/*`、`data/ls45_g125_*` | 独立保留的 **`ls45-g125`** 回滚轨道产物与状态（`L106` 绝不覆盖） |

`ls104-g175-m090` 与 `ls45-g125` 的全部同名文件完整保留为独立回滚 profile，`L106` 不修改、不覆盖它们。

`data/` 是本地运行状态，不随 git 部署。**同一账户**迁移机器时必须同步 credentials、
当前 profile 的 execution state、telegram state、journal 和
所需 raw/processed 数据，否则会重复执行或重复播报。换 Bitget 账户时必须归档旧 state/journal
并建立新 baseline，不能让旧账户的 `account_fingerprint` 混入新账户。

---

## 7. 常用命令

### 7.1 只读检查与伴随影子评估

```bash
make audit-live-l106
make audit-data-chain                   # CMC 缓存 → canonical panel → PIT universe 全链审计
make audit-data-l106                    # L106 数据、market 成交柱、funding 与市值缺口审计
make audit-symbols-l106                 # 全部映射合约：4x 杠杆、方向、翻转、止损和报价
make audit-contract-specs-l106          # L106 目标涉及合约的规格快照一致性审计
make audit-signal-l106                  # L106 冻结账本与回测引擎逐事件等价审计
make audit-accounting-l106              # L106 独立回测会计与 1.25x 逐仓保证金重放审计
make derivatives-notify-l106 ARGS=--dry-run   # L106 Telegram 文本 dry-run
make execution-plan-l106                # 当前 L106：给定权益（EQUITY=500）只算计划，不下单
make execution-plan-live-l106           # 当前 L106：读真实账户，只发计划，不下单
make shadow-l106-mindof                 # 运行伴随极简影子轨道 PR2026-12-L106-PURELONG-MINDOF-G125-M090
make serve-dashboard                    # 启动本地 127.0.0.1:8788 实盘总控台与 GET /api/live/handoff 服务
make export-dashboard-snapshot          # 原子导出 dashboard_snapshot.json 与 capital_handoff.json（零常驻内存桥接 :8787）
make status-systemd                     # Linux 服务器核验 systemd 定时器（Persistent=false）与服务状态（安装用 make install-systemd）
.venv/bin/python scripts/verify_live_maker_execution.py   # Maker-First + IOC 领口只读预检（显式加 --live 才执行 ~$5.25 XRP 往返演练）
ops/run_live_monitor.sh                 # 只读巡检（按 config/track.env 自动解析当前 L106 profile），异常才发 Telegram
```

若需只做减仓/保证金保护维护（`--protect-only`，禁止开仓/加仓）或只从交易所历史补记 journal（`--reconcile-only`，不计划、不下单），必须显式绑定当前 `L106` 的路径、spec 与 `1.25x / 4x / 0.90` 参数（回滚至 `LS104` 时才使用保留的 `make protect-live-ls104` / `make reconcile-live-ls104`）：

```bash
# L106 只读保护性维护（--protect-only）与只补账（--reconcile-only）：
.venv/bin/python scripts/execute_live_plan.py --live --notify --require-isolated --protect-only \
  --spec PR2026-12-L106-PURELONG-SMOOTH-G125-M090 \
  --targets-file reports/l106_live_g125/oos_targets.csv \
  --manifest-file reports/l106_live_g125/manifest.json \
  --state-file data/l106_g125_execution_state.json \
  --journal-file reports/l106_live_g125_live/journal.csv \
  --json-out reports/l106_live_g125_live/latest.json \
  --kill-switch data/l106_g125_execution.KILL \
  --lock-file data/derivatives_execution.lock \
  --leverage 4.0 --max-gross-multiple 1.25 --max-margin-utilization 0.90

.venv/bin/python scripts/execute_live_plan.py --live --notify --reconcile-only \
  --spec PR2026-12-L106-PURELONG-SMOOTH-G125-M090 \
  --state-file data/l106_g125_execution_state.json \
  --journal-file reports/l106_live_g125_live/journal.csv \
  --json-out reports/l106_live_g125_live/reconcile.json \
  --kill-switch data/l106_g125_execution.KILL \
  --lock-file data/derivatives_execution.lock
```

裸跑无参数 `scripts/execute_live_plan.py` 会使用脚本内保留的 `LS45` 回滚默认值，不是当前 `L106` live track。

### 7.2 手动执行

```bash
ops/run_derivatives_prepare.sh                              # 08:18 准备链：按 config/track.env 调 prepare-live-l106 写 prepared.json，不下单
ops/run_derivatives_daily.sh                                # 09:05 执行链：校验当日 L106 prepared.json 回执后真实调仓（首轮自动带 --bootstrap-track 平除旧空头）
ops/run_derivatives_daily.sh ARGS=--allow-late-execution    # 09:05 之后显式人工补跑（接受晚于 09:05 生成的当日 receipt）
make derivatives-live-l106                                  # 串行执行 prepare-live-l106 + execute-live-plan-l106（默认向执行步传 --allow-late-execution）
make execution-plan-live-l106                               # 只读真实账户的计划预览；不下单
```

自动流程不安装 09:05 之后的额外重试计时器。负责人确认需要人工补跑时，若单独运行 `ops/run_derivatives_daily.sh` 且 `prepared.json`
是在 09:05 之后重新生成的，必须显式传入 `ARGS=--allow-late-execution`（一体式手工入口 `make derivatives-live-l106` 已默认内置该补跑参数）。`--force` 也不是
“强制重复交易”，不会绕过数据审计、manifest、isolated、风险、对账或幂等门禁。

进程在状态落盘前崩溃时，下一次手工运行复用确定性 `clientOid`，以便从订单历史恢复已成交订单；
若前一次失败已经写入 state，则下一次 attempt 使用新的确定性前缀，避免交易所把新补单误判为旧
幂等键。同日手工重跑按前一次同日 journal 的 `run_at_utc` 只追加新的外部资金流；旧资金流/
数据新鲜度提示会被本轮提示替换，不会重复记账。来自公网的瞬时连接、TLS 或 429/5xx 会做有限
次指数退避；响应成功但内容无效仍然 fail closed。

权益跌到 20 USDT 以下或非正数时，执行器不再整体拒绝运行：它会抑制所有新开/加仓和保证金追加，
但仍允许 reduce/close、止损核对、记账和告警。这样不会因为“余额太小”把现有风险锁在仓位里。
任何已存在的异常策略单（例如无持仓的 TP/SL、long 上的策略单、short 上非 mark/market stop）
都会在真实下单前阻断新风险；策略单接口不可用时，开仓同样 fail closed，减仓/平仓仍继续。
同一轮中任何下单失败、未终态或成交数量/价格回读异常，都会阻断后续所有 OPEN/INCREASE；已经
发出的 reduce/close 仍可继续执行，下一窗口按真实账户重新规划。若空头止损无法确认而触发紧急平仓，
执行器会先撤销该 symbol 的活动策略单，再市价买回整条空头腿，避免留下孤立止损单。
保护性维护路径同样允许持有腿使用交易所 `markPrice` 作为平仓/减仓定价兜底；公开 ticker 缺失
或过期不会阻断风险降低，但新开/加仓仍必须使用新鲜报价。

### 7.3 资金流

任何入金/出金后：

```bash
make record-capital-flow AMOUNT=400 NOTE='入金'
make audit-live-l106
```

资金流从当日 PnL 中剔除；不要把它算成收益或亏损。

---

## 8. `audit-live` 的硬校验

`scripts/audit_live_track.py` 只读。2026-11-15 真实账户输出为 **40 项硬检查 + 1 项非硬告警**；
下面按检查族归纳：

实盘执行器还会把执行起点、报价最大年龄、权益下限、最小调仓额和 mark 最大陈旧度钉在 profile
默认值上；`--live` 下禁止 `--prices-file` / `--instruments-file` 离线覆盖。`--protect-only` 还必须
验证 `active_event.targets_sha256` 与当前 manifest 完全一致。

1. 冻结目标都有唯一 Bitget 合约映射；
2. venue drill 精确 `orderId` 登记表可读；只豁免登记过的 drill 订单；
3. 账户 API 必需字段完整且有限；
4. 账户权益不低于执行下限 20 USDT；
5. 持仓 API 必需字段完整、方向合法，且 `markPrice` / `avgPrice` 有限；
6. 同一合约没有重复或反向对冲腿；
7. 当前没有未成交普通订单；
8. `equity = USDT-equivalent collateral + isolated margin + unrealisedPnl`；multi-assets 账户的非 USDT
   抵押品按交易所 `usdValue` 计入；
9. 交易所 `positionValue` = `Σ abs(qty) × markPrice`；
10. 所有持仓合约都能在冻结 symbol map 中唯一映射；
11. 每腿 `marginMode=isolated`、杠杆为 profile 的 **4x（L106 / LS104）** 或 **2x（LS45）**、保证金缓冲不低于 45%；
12. API key/账户分类未命中 copy-trading/elite 逐仓限制；
13. 执行状态带账户指纹，且与当前 Bitget 账户一致；`last_key` 和每个 `runs[*].key` 的 track spec
    都必须等于当前 profile，`runs` 必须是完整数组；旧/未绑定/跨 track state 全部失败；
14. journal 最新权益按实时 mark 和外部资金流折算后等于账户；专用对账容差为
    `max(0.10 USDT, 权益的 2bps)`，只吸收两次交易所请求之间的 mark 快照差，不改变策略风险门禁；
15. journal PnL 链在剔除 capital flow 后连续；
16. journal `funding_total` 等于持仓未变化区间的累计资金费差；
17. journal 每笔成交都能在交易所订单历史对上数量、均价、手续费（对 Smart Maker-First 拆分的 `child_order_ids` / `child_fills` 同时核对父子数量和、加权均价、手续费和守恒及逐笔子单一致）；
18. 交易所当前 prefix 的已成交 Atlas20 订单（含 `known_order_identities` 登记的全部 `child_order_ids`）全部已记账（反向核对）；
    唯一例外是 drill registry 以及当前轨道 `prior_track_order_registry.json`（如 `reports/l106_live_g125_live/prior_track_order_registry.json` 登记的切换前 `LS45 + LS104` 精确历史 `orderId`）；未登记订单仍然硬失败；
19. 每个当前空头都必须能由交易所 `avgPrice × 1.20` 和实时合约价格步长**独立重算**预期止损；缺 `avgPrice`、缺合约规格或无法重算都硬失败，不允许回退到 journal 旧值；
20. 每个实际空头止损必须严格早于 Bitget 逐仓 `liquidationPrice`；缺强平价、非法强平价或 `stop >= liquidationPrice` 都硬失败；
21. 空头 journal 入场必须记录已确认止损；
22. 当前每个空头仓都有交易所**当前可见**的 mark-price market 策略止损单；
23. 每个空头只能有一张活动降险策略单；多张合计数量即使覆盖仓位也不能绕过检查；
24. 策略单必须与当前空头止损/数量对应，不能有孤立策略单；
25. 有符号目标 vs 有符号实际仓位：多头正、空头负；先按 1 USDT、目标名义 1% 和 1.5 个合约步长三者取大判定。若略超容差但方向一致，且交易所**最小可成交订单**会让偏差变大（通常由最小下单额导致），允许该不可修复残差；只要存在一张可改善偏差的最小订单，仍然硬失败；
26. 无计划外持仓；
27. 冻结目标 gross 不超过 profile cap：**L106 为 1.25x**（LS104 为 1.75x，LS45 为 1.25x），且纯多头 `L106` 不允许出现负向目标权重；
28. 实际 gross = `Σ abs(notional)` ≤ profile cap × equity；**L106 与 LS104** 的组合 isolated margin 同时 ≤0.90×equity（LS45 ≤0.85×equity）；
29. mark 数据 ≤ 30h，且 manifest 必须有真实 `last_mark`；
30. 账本评估日 = 数据最新可判定日；
31. manifest 的 `tracked_spec`、`frozen_config`、成本、funding source、venue leverage、margin cap 和 gross cap 与当前 profile 完全一致；
32. `oos_targets.csv` 的 SHA-256 与 manifest `targets_sha256` 完全一致；manifest 缺少
    `targets_sha256` 也是硬失败；
33. `audit-data` 必须 0 hard failure / 0 warning；输入指纹覆盖 panel、symbol map、contracts、coverage、funding manifest、全部 mark CSV 和全部 funding CSV，并同步校验存在的 `candles/*_market.csv` 完整性与新鲜度；
34. manifest 的 `data_fingerprint` 必须等于当前输入指纹，且 `prepared.json` 额外绑定并核验磁盘上的 `warmup_data_fingerprint` 与 `market_fill_fingerprint`；
35. journal 信号日 = 冻结账本最新信号日。

另有 1 项非硬告警记录最近交易事件距今天数；事件驱动账本长期没有新事件是正常的。若 journal 为空，会先报“台账存在”硬失败并跳过依赖 journal 的检查。

少一头空头止损、方向搞反、把净仓当成 gross、把 old L125 账本混入 LS45，或出现未成交普通单/重复对冲腿，都会让 `audit-live` 失败。

---

## 8.1 已登记的 LS104 历史目标事件重述（2026-11-27，仅属保留回滚轨道）

> 注：当前默认轨道 `l106-purelong-g125-m090` 的 `reports/l106_live_g125_live/acknowledged_restatements.json` 初始为空（`{"restatements": []}`）。本小节记录保留回滚轨道 `ls104-g175-m090` 的历史归档事项：

`reports/ls45_live_g175_live/acknowledged_restatements.json` 登记了 `LS104` 时期唯一一次已确认的
目标事件重述：2026-11-27 的账本先被当时的信号代码错误构建为"全部平仓"
（`ea13cf92`），随后按正确信号重建为"继续持有 UNI/ZEC 并新开 AVAX/XMR"（`87e9b758`）。

- **当时账本与 3 条空头是该历史时点的正确状态（现已由 2026-12-22 `L106` 纯多头默认轨道取代，保留文件仍严禁手工篡改）。**
- `audit-live-ls104` 的"目标事件历史不可重述"与"冻结目标数量锚点不可改写"两项检查会把它
  显示为已登记 note，而非硬失败。
- 该登记**不是总开关**：未登记的重述、hash 对不上、同日期出现第三个 hash、或缺 `reason`
  仍然硬失败。新增登记前必须先复核。
- **2026-11-28 与 11-29 两日的成交与 PnL 是缺陷往返造成的非策略成本**，不得用于衡量
  策略表现。详见 `RESEARCH.md` §00.166 第 6 节。

## 8.2 手动复跑 `audit-data-l106`（或 `audit-data-ls104`）的正确顺序

该审计在数据刷新后的生产时点为绿。在 04:00 UTC 之后直接复跑会
得到 42 项 funding `settlement_coverage` 硬失败——这是**真实陈旧缓存**，不是缺陷：

- 数据节点刷新 funding 后，最新结算为 `00:00`；Bitget 之后在 `04:00` 发布新结算；
- 审计的期望上界随当前时间推进到 `04:00`，故报缺失。

正确顺序：

```sh
make derivatives-live-data        # 刷新 mark/market/funding
make derivatives-l106-signal      # 重建当前 L106 manifest（funding CSV 参与 data_fingerprint；LS104 回滚时用 derivatives-ls104-signal）
make audit-data-l106              # 此时才应全绿（LS104 回滚时用 audit-data-ls104）
```

**禁止**只刷新数据树就跑审计或执行：funding CSV 参与 `data_fingerprint`，指纹变化会让
执行器与 `audit-live` 的 `manifest data_fingerprint = 当前输入指纹` 硬失败。
**禁止**为让审计变绿而放宽 `settlement_coverage` 的期望上界。

## 9. 日常监控

每周至少看一次：

| 指标 | 位置 | 动作 |
|---|---|---|
| 执行状态 | `reports/l106_live_g125_live/latest.json` | `status` 必须是 `ok`；`partial` 查 failures |
| 对账 | `reports/l106_live_g125_live/audit.json` | `hard_failures = 0` |
| 巡检 | `reports/l106_live_g125_live/health.json` | `issues` 为空 |
| journal | `reports/l106_live_g125_live/journal.csv` | 每日一行；同日重跑覆盖 |
| Top50 readiness | `reports/top50_data_readiness/latest.json` | `ready=true` 且 50 个成员全 READY；否则查 `failure_details`，不能手工改 status |
| Top50 ready pointer | `reports/top50_data_readiness/latest_ready.json` | 只应指向最近一个 50/50 READY 的 as-of；日期落后即阻断新 executable-universe 风险 |
| Top50 notifications | `data/top50_readiness_state.json` | 08:18 准备链默认不带 `--notify` 以避免每日 Top50 变动刷屏，`pending` 仅作离线记录；如需手动派发才运行 `make top50-readiness ARGS=--notify` |
| 数据覆盖 | `reports/l106_live_g125/manifest.json` | 当前 OOS `mark_coverage.missing_hours = 0`，mark 新鲜 ≤ 30h；历史 warmup 缺口已由 `repair_bitget_mark_gaps.py` 修到 0（87 个合约，25,555 → 0），不能和 live OOS 覆盖混为一谈 |
| 策略单清零 / 空头止损 | `audit-live-l106` 输出 | `L106` 纯多头稳态须无孤立策略止损单与空头残仓（回滚多空轨道则所有空头必须有唯一 `stop_loss`） |
| funding | Bitget `position-history.totalFunding` + journal | 当前持仓每日只记 `本次累计 - 上次累计`；平仓日从 position history 取最终累计并扣除上次基线；同一天多次开平分开归属；同日 retry 不得把已有 funding 覆盖成 0 |

---

## 10. 故障处置

### 09:20（北京）后仍未成功

```bash
launchctl print gui/$(id -u)/com.atlas20.derivatives-prepare
launchctl print gui/$(id -u)/com.atlas20.derivatives-execute
tail -100 ~/Library/Logs/atlas20-derivatives-prepare.log
tail -100 ~/Library/Logs/atlas20-derivatives-execute.log
make audit-live-l106
```

自动流程不会在 09:05 之后另起定时重试。负责人确认需要修复时，检查同一条生产日志，
再按上面的两步人工补跑；当前输入、报价、账户与幂等通过即可补跑，不再使用 01:20 UTC 的纯时间上界。
定时执行不接受 09:05 后才生成的 receipt；`--allow-late-execution` 只用于人工显式恢复。

### 全链路核对失败

先运行 `--protect-only`（或只补账时 `--reconcile-only`），再跑 `make audit-live-l106`（回滚轨道对应 `make audit-live-ls104` / `make audit-live`）并查看
`audit.json.checks` / `health.json.issues`；
不要只看退出码。常见原因：

- mark / panel 数据过期；
- journal 和交易所订单不一致（或切轨前历史单漏记入 `prior_track_order_registry.json`）；
- 残留孤立策略单（或回滚多空轨道下空头没有附带止损）；
- 目标账本与数据评估日错位；
- 外部资金流未记录；
- 权限或 API key 类型不支持 isolated。

### Top50 readiness 为 BLOCKED

1. 打开 `reports/top50_data_readiness/latest.json`，按成员查看 `failure_details`；
2. `VENUE_UNAVAILABLE` 只会出现在 skipped 列表，不占 Top50 名额；
3. 有合约成员的 mark/market/funding/venue 缺口必须修复，不能把第 51 名自动补进来；
4. 只为失败层重跑原工具：`make top50-readiness`（warmup 失败才重建 warmup；live mark/market/funding
   或成员级 full-audit funding failure 才重建 OOS）；
5. 若仍阻塞，保留 `latest_ready.json` 的旧日期并禁止消费为今日 ready；
6. Telegram pending 不因重跑丢失；负责人确认后运行 `make top50-readiness ARGS=--notify`；
   同日先 BLOCKED 后 READY 时，未发送的相反状态会收敛为最终状态，避免重复噪音；
7. 任何 universe 规则变化必须另立 track/spec，不能借 readiness 修复静默改当前冻结轨道。

### 出现强平、止损失效或 gross 超限

1. 立即 `touch data/l106_g125_execution.KILL`（`L106` 当前默认；`LS104` 回滚时用 `data/ls45_g175_execution.KILL`，`LS45` 回滚时用 `data/ls45_g125_execution.KILL`）；
2. 人工核对并平掉风险腿；
3. 修复原因；
4. 重跑 `make audit-live-l106`；
5. 在 `RESEARCH.md` 记录事故与恢复；
6. 经负责人确认后再移除 kill switch。

---

## 11. 研究依据与已知限制

- **当前默认 `L106-Smooth`（`PR2026-12-L106-PURELONG-SMOOTH-G125-M090`）** 在严格 `01:05 UTC` live-parity + 三项式 `uPnL` `50%` 逐仓缓冲口径（`2022-01-01..2026-12-20`，`1,815d`）下：
  - `6 / 20 / 50 bps` 全样本终值：**`71.28x / 56.24x / 33.67x`**（`20bps` **Sharpe `1.750` / Sortino `3.785` / MDD `-31.78%` / Calmar `3.929`**，平均在险总敞口仅 `0.254x`、5 年日均闲置可调配现金 `79.95%–81.90%`，`0` 强平，`0` 空头止损）；叠加零额外参数的 Bitget UTA v3 **Smart Maker-First（`2.0 bps` Maker vs `6.0 bps` Taker）** 后，`3.5 bps` 预期混合终值升至 **`74.48x`**（`2.0 bps` 纯 Maker **`76.23x`**），**MaxDD 收紧至 `-28.40%..-28.57%`、Calmar `4.83–4.90`**，独立 `$500 2026-OOS` 升至 **`1.0136x–1.0148x`**（详见 `RESEARCH.md` §00.173）；
  - 独立 `$500` 现金起点 `2026-OOS`（`2026-09-22..2026-12-20`）：**`1.0118x / 1.0012x / 0.9781x`**（OOS MaxDD `-13.3%`）；
  - 全参数同时 `±20%` 500 次联合蒙特卡洛：**均值 `41.62x`（中心比 `0.740`）、P10 `24.57x`、`98.0% >= 20x`**（对比未平滑 `B1_LS45` 崩塌至均值 `16.41x`、P10 `7.54x`、`26.0% >= 20x`）；`1,451` 个滚动 12M 窗口亏损率 **`0.00%`（`0 / 1,451`）**；同时剔除 `SOL+ZEC+AVAX` 前三大神币因果 LOO 仍达 **`20.69x`**；经验贝叶斯多重检验收缩后前瞻期望 **Sharpe `~0.90`、几何 CAGR `~39%–41%`**；
- **伴随极简影子 `L106-MinDOF`（`PR2026-12-L106-PURELONG-MINDOF-G125-M090`）**：`6 / 20 / 50 bps` 终值 **`97.54x / 76.54x / 45.53x`**（Sharpe `1.660`、MDD `-38.78%`、`$500 OOS` `1.0364x / 1.0265x / 1.0010x`、500 次联合 MC 均值 **`57.40x` / `100.0% >= 20x`**）；Phase 5 对 `160` 组正交结构与永续资金费率候选的独立裁判终审（含拦截 `F2a` 缺失费率静默填 `0.0` 伪增益、归档零参数双速 `G4p` 影子基准 `Syn1` / `Syn4`）确认 `L106-Smooth` 信号层保持 **100% 冻结**，权威研究全文见 `RESEARCH.md` §00.172–00.173；
- 保留回滚轨道历史对照：原 `LS104`（含 3 项式 `uPnL` 修复 `1A`）在 `2022-01-01..2026-12-20` `6 / 20 / 50 bps` 为 `106.97x / 77.96x / 40.67x`（Sharpe `1.885` / MDD `-40.51%` / `33` 次空头止损；2026-11-15 立项快照见 `reports/ls104_g175_m090_20261115/`）；`LS45-G125` 对照为 `86.84x / 68.22x / 40.14x`（Sharpe `1.918` / MDD `-33.83%`）；
- 仍需持续观察：多头实际成交滑点、funding、逐仓权限与保证金重算、资产上下架、数据缺口，以及窄幅震荡期趋势回撤；
- 最后一轮 06:35 UTC 执行后若交易所止损才触发，Bitget 会立即执行止损并关闭风险；journal 补记由
  19:00 巡检告警、人工 `--protect-only`/`--reconcile-only` 或下一交易日执行器完成。该窗口是
  自动维护频率限制，不是仓位失保。
- 交易所 UI、风控或人工操作产生的外部成交通常不带 Atlas20 clientOid；`--reconcile-only`/
  `--protect-only` 会把未匹配成交导入为 `EXTERNAL_OPEN`/`EXTERNAL_CLOSE`，audit 对全部 tracked
  symbol 的已成交订单做反向核对。monitor 用 `active_event` 的冻结数量检查漂移，不用旧权重乘
  今日权益；外部成交必须补账后才能重新声明 `ok`。
- 任何参数变更都必须新建 track/spec，不得静默改写本账本。

---

## 12. 2026-11-17 实跑复核记录

本次生产复核不是只跑单元测试：

- `make audit-live-ls104` 42/42 通过；
- `audit-data-ls104` 3466 checks、0 hard failure、0 warning；
- `audit-data-chain` 52 PASS / 0 WARN / 0 FAIL；
- `audit-accounting-ls104` 44 PASS / 0 FAIL；
- `audit-signal-ls104` 72 行冻结账本 = 72 行重建账本，0 differences；
- `audit-symbols-ls104` 88/88 online，4x / long / short / flip 全部支持；
- `audit-contract-specs-ls104` 5 份快照通过；`SANDUSDT.maxLever 10 -> 20`
  是 non-material observation（所有值均支持 4x）；
- `audit-funding-semantics-ls104` 4 个真实 position cycle 通过；
- 当时的 `com.atlas20.derivatives-refresh` 与 `com.atlas20.derivatives-execute` 两个
  LaunchAgent 均以 exit 0 收尾；前者已由后续统一执行拓扑取代；2026-12-10 起进一步拆分为 08:05 准备与 09:05 执行。

### 12.1 2026-11-17 可执行 Top50 真实构建与审计

- CMC as-of：**2026-11-15**；排名候选 **52** 个，最终可执行 **50/50 READY**；
- 无合约递补：`htx-dao`（原始 32）与 `mantle`（原始 35）跳过；`optimism`（原始 51）、
  `gala`（原始 52）进入最终 49/50；
- Top20 handoff：**20/20 READY**；
- 最终增量 refresh 覆盖 88 个已映射合约、177 requests；50 个选中合约的 mark/market 均覆盖
  **2026-09-01 00:00Z → 2026-11-16 21:00Z**，各 1846 rows，全量审计 0 duplicate / 0 interior gap；
- 原 `repair_bitget_mark_gaps.py`：50 个合约 `0 missing → 0`；
- scoped `audit_derivatives_data`：0 hard failure / 0 warning；
- 修复 warmup market 后的 readiness 数据指纹：
  `sha256:f36d22f966f97a9be8e112e4c4e87e4b0568c9442ca8712eba4354f05f816ecd`；
  同输入重复运行 fingerprint 不变；manifest 的 `executable_universe.fingerprint` 必须与它一致；
- 指纹逐成员提交 5 类原始文件、合计 250 个 SHA-256；ready payload 强制 50 个唯一
  coin_id/合约、连续 final rank 和 Top20=Top50 前 20，CSV 使用原子写；
- 指纹同时提交完整 CMC `panel_daily.csv`、`metadata.csv`、`symbol_map.csv` 的文件哈希；
- 自动回填命令非零退出或抛异常时，先持久化受影响成员的 `BLOCKED` 报告/state 并排队
  Telegram，再向上返回失败；不允许静默跳过新成员或掩盖为第 51 名；
- CMC 历史 32 个 provider-zero cap 行由现有 `audit_market_cap_gaps.py` 明示为
  `provider_zero_supply`，其中 4 个当前 Top50 成员只作为 warning，不使用 carry/stale cap；
- 旧 warmup market 缓存的分页边界共漏 **15,565** 个小时，其中 **712** 个是 01:00Z 执行 bar；
  downloader 已改为对 `partial` 缓存自动重取，历史缺口只通过 Bitget API 原子补齐；
- 修复后 50/50 warmup market 的内部小时缺口为 **0**，共 **1,584,383** 行；新旧文件重叠
  **952,801** 行 0 mismatch；每合约抽 3 个 200h 窗口回源共 **30,000** 根 K 线、
  **180,000** 个数值字段，0 mismatch；readiness 新增内部小时连续性硬门禁；
- 3 个合约的 warmup market 首笔成交晚于首条 mark（INJ/LDO/OP），保留合同起点 warning；
  首条之后的小时连续性已全部通过；
- 无合约与 rebrand 导致的重复合约会分别记录 `VENUE_UNAVAILABLE` / `DUPLICATE_CONTRACT`
  并顺延；新合约没有已完成 live bar、回填失败或 Top20/Top50 状态不同步都会 fail closed；
- `oos_targets.csv` 哈希不变：`2ef4e701...`；execution state 与 journal 哈希不变；
  manifest 因 `market_fill_fingerprint` 从旧值更新为
  `sha256:f67d80499e580991a2520508bf1ec16e1a49e008fbf23a8c5586447e0971212c`；
- `audit-signal-ls104`：72 行冻结账本 / 72 行重建账本，重叠信号日 32，0 differences；
- `audit-data-ls104`：PASS，0 hard failure，0 warning；data fingerprint
  `sha256:416de82815c8116e01d7c0a9f0f21790544b47ab22086e50d5f6e2f0f21678a4`；
- 最终日频尾部检查发现 13 个 4h funding 成员缺 20:00Z settlement；修复成员级 audit
  funding 回填分层后，13 个成员以 599 requests 补齐，mark repair `0 missing -> 0`，
  最终 50/50 READY；
- `audit_market_cap_gaps.py`：PASS，32 行 all `provider_zero_supply`，0 unexplained。
- 历史上 `reports/ls45_live_g175_live/prepared.json` 曾属于旧 prepare/finalize 链；
  **2026-12-10 新双阶段拓扑已重新启用内容寻址 `version=1` 的 `prepared.json`**，作为
  08:05 准备链成功发布、09:05 执行器 `--require-prepared` 强制核验的绑定回执（`derivatives_data_ready.json` 已永久退役）；
- `audit-accounting-ls104`：44 PASS / 0 FAIL；55 日权益与 1322 小时 gross 独立重放一致；
- 最终代码门禁：Python 2705 passed / 1 skipped，前端 249 passed；lint、typecheck、build
  和新模块 strict mypy 均通过。

最终真实账户审计 `audit-live-ls104` 已通过 42/42：权益 490.9142 USDT、4 条当前持仓腿、
逐仓/4x/保证金缓冲、账户恒等式、订单历史与 journal、空头 20% stop 及其唯一性、
目标 gross 0.5000x、实际 gross 0.552x、isolated margin 0.279x 全部核对一致。
`audit-funding-semantics-ls104` 的 4 个 position cycle 也通过，最大绝对 funding
误差 3.89997e-05。

部署闭环已验证：运行时代码已推送 `origin/main`；旧的
`com.atlas20.top50-readiness` 09:45 兜底 job 已卸载并删除，不再进入生产拓扑。
2026-12-10 起正式由 `com.atlas20.derivatives-prepare`（08:05）完成数据、Top50、信号、
必要审计并签发 `prepared.json`，由 `com.atlas20.derivatives-execute`（09:05）核验回执并执行。

2026-11-19 的 09:15 执行报告复盘：调度仍是 09:05，09:15 只是回退链完成时间。旧缓存规则
把 8h funding 的 freshness 宽限到 `interval + 1h`，导致 00:35/00:55 两次 prepare 在 00:00
settlement 已到期时仍跳过 funding 请求，信号在 08:43/08:57 北京因缺 BCH 00:00 settlement
失败，09:05 的完整回退链在 09:15 才完成。规则已改为 settlement 一到即请求 history 与
current-fund-rate；另加 publication evidence 完整性检查，CSV 虽新但 interval/current-rate/
发布时间证明不完整时也会主动重查。修复后用真实 Bitget 接口在隔离目录补齐 BCH/HYPE/
NEAR/ZEC，四条均为 history/current rate match；Top50 全 50 成员 6 小时 mark/market
共 600 根 K 线回源 0 mismatch，11 个成员各 5 个 funding settlement 重叠区 0 mismatch。

操作注意：结算后到下一次数据节点前，funding CSV 可能尚未包含新 settlement。
当前定时拓扑只有一条 09:05 生产链；若它失败，19:00 巡检会报告 settlement coverage 或
funding freshness 问题。负责人确认后直接手工运行 `ops/run_derivatives_daily.sh`，不需要
分别调用已删除的数据/信号入口。
若 `latest.json` 为 `status=error`，不要手工改写；按本文故障处置重新运行并让
下一次真实成功覆盖。
