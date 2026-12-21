# Atlas20 东京云服务器（Ubuntu 24.04 / 2GB RAM）部署、性能优化与 `HFTtraining` 套利共存指南

> 适用轨道：**`PR2026-12-L106-PURELONG-SMOOTH-G125-M090`**（`l106-purelong-g125-m090`，Bitget USDT-M 纯多头 1.25x / 4x 逐仓 / 50% 单腿缓冲，以及保留回滚轨道 `ls104-g175-m090` / `ls45-g125`）。
> 目标主机：**东京 AWS Ubuntu 24.04 LTS（`2GB RAM + 2GB Swap`，Nginx HTTPS 反向代理）**，与同机运行的 **`HFTtraining` 实时资金费率套利系统**（4 个实时 WebSocket 守护进程 + `tokyo_live_dashboard.py` 占用 `127.0.0.1:8787`）零端口冲突、零延迟抖动、零账本污染地长期稳定共存。

---

## 1. 东京 2GB RAM 云服务器端口与 cgroup 资源隔离拓扑

为确保 `2GB RAM + 2GB Swap` 主机上的 4 个实时 WebSocket 套利守护进程绝不因每日盘前刷新或 Web 访问产生延迟尖峰，Atlas20 从端口、内存上限、CPU 权重到磁盘 IO 优先级做了全链路硬隔离：

| 服务 / 进程 | 监听端口 | 调度与 cgroup 硬约束 | 内存预算 / 实测占用 |
|---|---|---|---|
| `tokyo_live_dashboard.py`（统一三栏总控台：`全局总控` \| `Atlas20 L106` \| `HFT 套利矩阵`） | `127.0.0.1:8787` | 原套利服务直接读取 `reports/l106_live_g125_live/dashboard_snapshot.json`（若 `:8788` 开启则优先走 HTTP） | 原套利预算（约 `~20 MB` RSS；**Atlas20 额外常驻内存 `0 MB`！**） |
| **`scripts/export_dashboard_snapshot.py`**（零常驻内存快照桥接器） | 无（原子写盘） | 每次部署及 `00:18` / `01:05` / `11:00 UTC` 结束后以 `tmp + os.replace` 原子刷新 `dashboard_snapshot.json` 与 `capital_handoff.json` | **常驻 `0 MB`**（冷启动 `<250 ms` 即退，较常驻 `uvicorn` 节省 `~110 MB` RAM） |
| **`atlas20-dashboard.service`**（可选独立 Web SPA + HTTP API，**默认关闭**） | **`127.0.0.1:8788`**（仅 `--enable-standalone-web` 启用） | `--workers 1 --no-access-log`、`ATLAS20_SERVE_WEB_DIST=1`、`ATLAS20_DISABLE_SCHEDULER=1`、`MALLOC_ARENA_MAX=2`、`Nice=5` | 默认 **`0 MB`（未启用）**；启用时 `MemoryHigh=140M` / `MemoryMax=180M`（约 `95–130 MB`） |
| **`atlas20-prepare.service`**（`00:18:00 UTC` / 北京 `08:18` 盘前准备） | 无（一次性 `oneshot`） | **`Nice=10`、`CPUWeight=25`、`IOSchedulingClass=best-effort`、`MemoryMax=600M`** | 运行时受限于 `600M`，完成后立即归 `0 MB` |
| **`atlas20-execute.service`**（`01:05:00 UTC` / 北京 `09:05` 实盘执行） | 无（一次性 `oneshot`） | `Nice=0`、`MALLOC_ARENA_MAX=2`（仅耗时数秒校验回执并执行 Maker/IOC 调仓） | 峰值约 `110 MB`，完成后立即归 `0 MB` |
| **`atlas20-monitor.service`**（`11:00:00 UTC` / 北京 `19:00` 只读巡检） | 无（一次性 `oneshot`） | **`Nice=10`、`CPUWeight=25`、`IOSchedulingClass=best-effort`、`MemoryMax=600M`** | 峰值约 `110 MB`，完成后立即归 `0 MB` |

### 1.1 针对 1–2 vCPU / 2GB RAM 的核心性能优化（已实测生效）

1. **`scripts/resolve_signal_end_date.py` 256 KB 尾部寻址 + 零 `pandas` 启动（`93.6x` 提速，内存下降 `80.1%`）**：
   - 优化前：每次导入 `pandas`/`numpy` 并从头扫描 28 MB `panel_daily.csv`（223,942 行）及 105 个 `*_mark.csv`，耗时 **486.94 ms**、峰值 RSS **100.38 MB**；
   - 优化后：纯标准库直接 `seek` 尾部 **256 KB** 数据块（配合 `0% / 25% / 50% / 75%` 四点单调性探针；若遇乱序或按币种分组文件自动无损回退全表扫描），进程内耗时降至 **`5.20 ms`**（单面板提取仅 **`1.73 ms < 15 ms`**），`python -S` 子进程峰值 RSS 降至 **`19.96 MB`**，结果与全表读取 **100% 零差异**。
2. **`scripts/audit_market_cap_gaps.py` $O(1)$ UTC ISO 过滤 + 4 列投影（`27.5x` 提速，内存下降 `49.3%`）**：
   - 优化前：对 39,395 条 CMC JSON 行逐条做标量 `pd.to_datetime` 正则推断（5,220 万次函数调用），耗时 **9,900 ms（9.90s）**、峰值 RSS **224.82 MB**；
   - 优化后：耗时降至 **`360 ms（0.36s）`**、峰值 RSS **`113.92 MB`**，输出 `market_cap_gaps.csv` 与 `market_cap_gaps.json` **SHA-256 字节级 100% 一致**。
3. **门禁安全的二进制面板缓存 `src/atlas20/data/fast_panel_cache.py`**：
   - 以 `(resolved_path, mtime_ns, byte_size, sha_head_tail)` 四元组强校验文件身份（默认位于已被 `.gitignore` 覆盖的 `data/processed/.panel_cache/`），`panel_daily.csv` 发生任何追加、时间戳更新或首尾字节修改均**即时自动失效**，零陈旧数据风险；
   - 跨进程全表读取 **153.06 ms -> 24.80 ms（`6.2x`）**、4 列读取 **95.17 ms -> 9.12 ms（`10.4x`）**、同进程命中 **0.66 ms（`233x`）**。
4. **Shell 包装层动态路径与 Linux `UTC` / `+0800` 双时区自适应**：
   - `ops/run_derivatives_prepare.sh`、`ops/run_derivatives_daily.sh`、`ops/run_live_monitor.sh`、`ops/run_dashboard_server.sh` 均从 `$0` 动态解析仓库根目录（默认 Linux 服务器部署目录 `/home/ubuntu/Atlas20`，支持 `ATLAS20_PROJECT_ROOT` 覆盖），无论部署在 `/home/ubuntu/Atlas20` 还是 `/opt/atlas20` 均开箱即用，且在 Linux `UTC (+0000)` 与 `Asia/Shanghai (+0800)` 下均干净通过（同时完整保留 macOS 本地 `+0800` `launchd` 保护）。

---

## 2. 从本地 macOS 迁移到东京 Ubuntu 24.04 的标准步骤

> **铁律：同一 Bitget 账户绝不允许本地 macOS `launchd` 与东京服务器 `systemd` 同时启用定时任务！** 先停本地 `launchd`，同步状态后，再启用云端 `systemd`。

### 步骤 1：在本地 macOS 停用 `launchd` 定时任务

```sh
for label in com.atlas20.derivatives-prepare com.atlas20.derivatives-execute com.atlas20.live-monitor com.atlas20.keep-awake com.atlas20.protect-live-logs; do
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
done
```

### 步骤 2：同步代码、凭据（`0600`）与实盘状态到东京服务器

```sh
# 在东京服务器准备凭据目录（权限 0700 / 文件 0600）：
sudo mkdir -p /etc/atlas20
sudo chown "$USER:$USER" /etc/atlas20
chmod 700 /etc/atlas20
# 上传 bitget.env 与 telegram.env 后锁死权限：
chmod 600 /etc/atlas20/bitget.env /etc/atlas20/telegram.env

# 在本地 Mac 通过 rsync 同步数据缓存与当前轨道状态/流水至 /home/ubuntu/Atlas20：
rsync -avz --progress data/processed/ ubuntu@hft.wwcloud.lol:/home/ubuntu/Atlas20/data/processed/
rsync -avz --progress data/raw/ ubuntu@hft.wwcloud.lol:/home/ubuntu/Atlas20/data/raw/
rsync -avz data/*_execution_state.json ubuntu@hft.wwcloud.lol:/home/ubuntu/Atlas20/data/
rsync -avz reports/l106_live_g125/ ubuntu@hft.wwcloud.lol:/home/ubuntu/Atlas20/reports/l106_live_g125/
rsync -avz reports/l106_live_g125_live/ ubuntu@hft.wwcloud.lol:/home/ubuntu/Atlas20/reports/l106_live_g125_live/
```

### 步骤 3：预览并一键安装 `systemd` 单元（零常驻 RAM 快照模式 + 3 个 UTC 定时器）

```sh
cd /home/ubuntu/Atlas20
# 1. 零副作用预检（自动推导 /home/ubuntu/Atlas20，校验 Persistent=false、UTC 时钟、MemoryMax=180M/600M 与脚本语法）：
sh ops/install_linux_server.sh --dry-run --config-dir /etc/atlas20 --service-user ubuntu

# 2. 推荐默认安装（东京 2GB 服务器零常驻内存模式：启用 3 个 UTC 定时器 + 立即原子导出 dashboard_snapshot.json & capital_handoff.json，默认不启动 :8788 uvicorn，立省 ~110 MB 常驻内存）：
sudo sh ops/install_linux_server.sh \
  --project-root /home/ubuntu/Atlas20 \
  --config-dir /etc/atlas20 \
  --service-user ubuntu

# （可选）若在大内存主机上需要额外开启独立 :8788 React SPA / FastAPI 守护进程，显式传入 --enable-standalone-web：
# sudo sh ops/install_linux_server.sh --project-root /home/ubuntu/Atlas20 --config-dir /etc/atlas20 --service-user ubuntu --enable-standalone-web

# 3. 核对运行状态、下次触发时刻与快照文件（随时也可手动执行 make export-dashboard-snapshot 刷新）：
make status-systemd
ls -lh reports/l106_live_g125_live/dashboard_snapshot.json reports/l106_live_g125_live/capital_handoff.json
```

| 单元 | UTC 触发时刻 | 北京时间 / 东京时间 | `Persistent` | 核心安全不变量 |
|---|---|---|---|---|
| `atlas20-prepare.timer` | `00:18:00 UTC` | `08:18 CST` / `09:18 JST` | **`false`** | 盘前刷新、审计、原子签发 `prepared.json` 并刷新 `dashboard_snapshot.json` / `capital_handoff.json`；**绝不下单** |
| `atlas20-execute.timer` | `01:05:00 UTC` | `09:05 CST` / `10:05 JST` | **`false`** | **严禁开机自动补发迟到市价单**；人工补跑须显式加 `--allow-late-execution`；执行后自动刷新快照 |
| `atlas20-monitor.timer` | `11:00:00 UTC` | `19:00 CST` / `20:00 JST` | `true` | 只读巡检对账（正常静默，异常发 Telegram），巡检后同步刷新快照 |
| `atlas20-dashboard.service` | 默认关闭（`--enable-standalone-web` 选装） | 常驻（`127.0.0.1:8788`） | `Restart=on-failure` | 默认由 `:8787` 直读 `dashboard_snapshot.json`（`0 MB` 额外常驻）；选装开启时单进程托管 SPA + API（`MemoryMax=180M`） |

---

## 3. 统一多策略面板（`:8787` 零常驻内存直读，默认）与可选 `:8788` 独立反向代理

在东京 `2GB RAM` 云服务器上，**默认无需修改现有 `https://hft.wwcloud.lol/` Nginx 配置，也无需常驻运行 `:8788`**：
- `HFTtraining` 的 `tokyo_live_dashboard.py`（`127.0.0.1:8787`，仅约 `~20 MB` RSS）已原生集成三视图统一面板（**`全局总控` | `Atlas20 L106 纯多头趋势总控台` | `HFT 熊市套利矩阵`**）：
  1. 若检测到本机 `http://127.0.0.1:8788/api/live/dashboard` 在线，优先拉取实时 API；
  2. 默认 `:8788` 关闭时，自动零延迟读取 `<ATLAS20_ROOT>/reports/l106_live_g125_live/dashboard_snapshot.json`（与 `LiveDashboardPayload` 100% 同构，`tmp + os.replace` 原子落盘，绝无半写脏读），直接省下 `~110 MB` 常驻内存！

仅当你显式通过 `--enable-standalone-web` 开启了独立 `:8788` SPA 时，才可按需配置以下 Nginx 子路径转发：

### 方案 A：同一域名 `https://hft.wwcloud.lol/atlas20/` 子路径挂载（推荐默认方案）

前端已配置相对静态资源路径（`base: "./"`）与基于当前页面 URL 的相对 `./api/...` 请求解析，编译后的 `apps/web/dist` 同时无缝兼容本机直连 `http://127.0.0.1:8788/` 与 Nginx `https://hft.wwcloud.lol/atlas20/`（可选在 `/etc/atlas20/dashboard.env` 设置 `ATLAS20_ROOT_PATH=/atlas20` 供 OpenAPI 文档使用）。

在现有 `hft.wwcloud.lol` 的 Nginx `server { listen 443 ssl; ... }` 配置块中（保留原有 `/` -> `127.0.0.1:8787` 不变）新增 `/atlas20/` 转发：

```nginx
# 既有东京资金费套利面板（保持原样）：
location / {
    proxy_pass http://127.0.0.1:8787;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}

# 新增 Atlas20 L106 实盘总控台（127.0.0.1:8788）：
location = /atlas20 {
    return 301 /atlas20/;
}

location /atlas20/ {
    # 强烈建议公网入口挂载与 :8787 相同的 auth_basic 口令保护：
    # auth_basic "Atlas20 Live Command";
    # auth_basic_user_file /etc/nginx/.htpasswd;

    proxy_pass http://127.0.0.1:8788/;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Prefix /atlas20;
    proxy_read_timeout 30s;
}
```

### 方案 B：独立子域名（如 `atlas20.your-domain.com`）或本机 SSH 隧道

- 若使用独立子域名，保持默认 `ATLAS20_ROOT_PATH=` 为空，直接 `proxy_pass http://127.0.0.1:8788;`；
- 若完全不对公网暴露，直接在本地电脑终端运行 `ssh -N -L 8788:127.0.0.1:8788 user@tokyo-vps`，浏览器打开 `http://127.0.0.1:8788` 即可。

---

## 4. 与 `HFTtraining` 资金费率套利系统的双账户隔离与 `08:18` 协同协议

### 4.1 Bitget 子母账户物理隔离（必选架构）

- **严禁在同一 Bitget UTA 子账户内混跑 `Atlas20` 与套利机器人**：`Atlas20` 的 `audit_live_track.py` 与 `19:00` 巡检执行严格的 **100% 订单级闭环对账**，任何不在 `journal.csv` / `prior_track_order_registry.json` 中的外部套利成交都会触发 `unrecorded external venue order` 阻断门禁。
- **标准配置**：
  - **Bitget 主账户 / 专用子账户 A** -> 供 `Atlas20`（`/etc/atlas20/bitget.env`）独占运行 `L106`；
  - **Bitget 套利子账户 B** -> 供 `HFTtraining` 独占运行资金费率套利；
  - 当子母账户间发生 USDT 本金划转时，在 `/home/ubuntu/Atlas20` 执行一行命令登记出入金，确保 `Atlas20` 净值与 PnL 台账零失真：
    ```sh
    # 划出 350 USDT 至套利子账户：
    make record-capital-flow AMOUNT=-350 NOTE='transfer to HFTtraining arb subaccount'
    # 08:18 收到开仓预警后划回 350 USDT：
    make record-capital-flow AMOUNT=350 NOTE='reclaim from HFTtraining arb subaccount'
    ```

### 4.2 `capital_handoff.json` 原子文件（默认零内存）与 `/api/live/handoff`（Schema `1.0`）状态机协同

`HFTtraining` 的 `Atlas20HandoffController` 默认直接读取原子落盘的 `/home/ubuntu/Atlas20/reports/l106_live_g125_live/capital_handoff.json`（若开启了 `:8788` 则同时兼容免密轮询 `http://127.0.0.1:8788/api/live/handoff`），根据 `regime_state` 自动完成两级平滑资金交接：

| `regime_state` | 触发条件 | `HFTtraining` 自动动作 |
|---|---|---|
| **`"IDLE_CASH_READY"`** | `target_gross_exposure == 0` 且 `btc_distance_to_wakeup_pct < -4.0` | **满额运行期**：`idle_allocatable_fraction = 1.0`，套利系统可正常开新仓并吃满资金费率 |
| **`"WARMUP_DRAIN"`** | `target_gross_exposure == 0` 且 `btc_distance_to_wakeup_pct >= -4.0`（BTC 距 `min(SMA75,100,125)` 不足 4%） | **提前 12–72h 温和排空期（`DRAIN_ONLY`）**：停止新开套利仓位，择优利用有利价差被动平仓，避免临时强平冲击成本 |
| **`"PRE_OPEN_RECLAIM_WARNING"`** | `00:18 UTC`（北京 `08:18`）当日 `prepared.json` 已就绪且 `prepared_target_gross > current_gross_exposure` | **47 分钟盘前回收窗口（`00:18–01:05 UTC`）**：在 `01:00 UTC` 前平除所需套利仓位并将 `incremental_reclaim_fraction` 对应 USDT 划回 Atlas20 |
| **`"ACTIVE_TREND"`** | `target_gross_exposure > 0`（`L106` 多头趋势持仓中） | 仅使用 `idle_allocatable_fraction = max(0, 1 - min(0.90, 0.515 * target_gross) - 0.10)` 对应的剩余闲置额度 |
