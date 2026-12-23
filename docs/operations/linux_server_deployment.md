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
   - 缓存键包含解析后的路径、inode、ctime、mtime、字节数、首尾摘要和请求列。原地修改文件中部后即使恢复 mtime，仍可通过 ctime 检出变化。`data/processed/.panel_cache/` 是主机本地缓存，迁移时跳过，首次读取时按需重建。
   - 跨进程全表读取 **153.06 ms -> 24.80 ms（`6.2x`）**、4 列读取 **95.17 ms -> 9.12 ms（`10.4x`）**、同进程命中 **0.66 ms（`233x`）**。
4. **Shell 包装层动态路径与 Linux `UTC` / `+0800` 双时区自适应**：
   - `ops/run_derivatives_prepare.sh`、`ops/run_derivatives_daily.sh`、`ops/run_live_monitor.sh`、`ops/run_dashboard_server.sh` 均从 `$0` 动态解析仓库根目录（默认 Linux 服务器部署目录 `/home/ubuntu/Atlas20`，支持 `ATLAS20_PROJECT_ROOT` 覆盖），无论部署在 `/home/ubuntu/Atlas20` 还是 `/opt/atlas20` 均开箱即用，且在 Linux `UTC (+0000)` 与 `Asia/Shanghai (+0800)` 下均干净通过（同时完整保留 macOS 本地 `+0800` `launchd` 保护）。

---

## 2. 从本地 macOS 迁移到东京 Ubuntu 24.04 的标准步骤

> **铁律：同一 Bitget 账户绝不允许本地 macOS `launchd` 与东京服务器 `systemd` 同时启用定时任务！** 先停本地 `launchd`，同步状态后，再启用云端 `systemd`。

### 步骤 1　在本地 macOS 停用 `launchd` 定时任务

先确认云端未启用同一账户的任务。避开盘前和交易窗口，等本地在途任务结束并核对最近一次执行结果，随后停用本地任务。`disable` 保证再次登录时仍然停用。

```sh
(
  set -eu
  domain="gui/$(id -u)"
  launchctl print "$domain" >/dev/null
  for label in com.atlas20.derivatives-prepare com.atlas20.derivatives-execute com.atlas20.live-monitor com.atlas20.keep-awake com.atlas20.protect-live-logs; do
    launchctl disable "$domain/$label"
    if launchctl print "$domain/$label" >/dev/null 2>&1; then
      launchctl bootout "$domain/$label"
    fi
    if launchctl print "$domain/$label" >/dev/null 2>&1; then
      echo "still loaded: $label" >&2
      exit 1
    fi
  done
  launchctl print-disabled "$domain"
)
```

确认全部任务已停用后再同步。若要迁回 Mac，先停用云端任务并反向同步、核对状态，再对相同标签执行 `launchctl enable` 并用 `make install-launchd` 恢复调度。

### 步骤 2　同步代码、凭据与实盘状态

在服务器部署同一版本的仓库，检查 `config/track.env` 指向当前轨道。以下示例以 `ubuntu` 运行服务。通过既有安全渠道单独上传两份凭据，确保该用户可进入目录并读取文件。安装器不会修改文件所有权。

```sh
sudo mkdir -p /etc/atlas20
sudo chown ubuntu:ubuntu /etc/atlas20
chmod 700 /etc/atlas20
# 以 ubuntu 上传后执行
chmod 600 /etc/atlas20/bitget.env /etc/atlas20/telegram.env
```

以下命令适用于从本地 Mac 向**尚未运行过该账户的空目标目录**迁移既有 L106 实盘。若目标已有状态，先备份并逐项核对两端新旧关系，避免覆盖更新的回执、账本或停机开关。迁移过程中不使用 `--delete`。请在仓库根目录执行。

```sh
(
  set -eu
  dest=ubuntu@hft.wwcloud.lol:/home/ubuntu/Atlas20/
  for file in data/l106_g125_execution_state.json reports/l106_live_g125_live/journal.csv \
              reports/l106_live_g125/manifest.json reports/top50_data_readiness/latest_ready.json; do
    test -f "$file" || { echo "review missing live evidence: $file" >&2; exit 1; }
  done
  rsync -avzR --progress --exclude='.panel_cache/' \
    data/processed/ data/raw/ reports/top50_data_readiness/ \
    reports/l106_live_g125/ reports/l106_live_g125_live/ "$dest"
  for file in data/top50_readiness_state.json data/l106_g125_execution_state.json \
              data/l106_g125_execution.KILL data/l106_g125_plan_state.json \
              data/l106_g125_telegram_state.json reports/derivatives_track_live/capital_flows.csv; do
    if [ -f "$file" ]; then rsync -avzR "$file" "$dest"; fi
  done
)
```

- 逐项核对 `ready/*.json`、`latest_ready.json`、完整目标与清单、`prepared.json`、`journal.csv`、旧轨订单登记、已确认重述和执行状态。若该账户从未成交、尚未创建流水或有文件缺失，先与源端记录核实原因。不要靠删除状态触发引导，也不要手工改写回执或摘要。确保首次自动执行前已在新主机完成当天的盘前审计。
- 两端任一 `data/l106_g125_execution.KILL` 存在时保留停机状态，解除需要操作员明确确认。回滚轨道按各自独立的 `data/ls45_g175_*`、`reports/ls45_live_g175*` 或 `data/ls45_g125_*`、`reports/ls45_live_g125*` 成组迁移，保留各自停机开关、流水和回执，禁止混用。
- L106 与 LS104 的盘前、信号和执行链固定使用 `data/raw/bitget_derivatives/merged_oos_20261112` 和 `reports/top50_data_readiness`。`DERIVATIVES_LIVE_RAW_DIR` 与 `TOP50_READINESS_REPORTS` 指向其他目录时，实盘目标会在刷新前退出。独立下载和离线诊断仍可自选目录。
- 执行锁默认位于 `data/derivatives_execution.lock`。如需指定其他路径，准备、执行和手工运维命令应统一使用 `ATLAS20_EXECUTION_LOCK_FILE`。该变量优先于各轨局部锁配置。systemd 服务使用 `PrivateTmp=true`，请选择各任务均可访问的同一持久目录，避免 `/tmp` 和 `/var/tmp`。锁文件无需跨机复制。

### 步骤 3：预览并一键安装 `systemd` 单元（零常驻 RAM 快照模式 + 3 个 UTC 定时器）

`--dry-run` 仅离线校验脚本、模板和渲染路径。正式安装会用实际服务用户检查凭据可读性、轨道配置、虚拟环境与工作目录写权限。新计时器启用前会核对 UTC 时间、触发服务与覆盖配置，并停用旧版 `atlas20-derivatives-{prepare,execute}.timer`。权限不足、旧任务无法停用或 systemd 状态无法核实时，先排查报错，保留停机状态。安装结束后，`make status-systemd` 会检查定时器同时处于 `enabled` 和 `active`、磁盘及加载配置一致、旧定时器未重新启用。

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

### 4.2 闲置资金交接与仪表盘快照（Schema `1.0`）

`HFTtraining` 的 `Atlas20HandoffController` 默认读取 `/home/ubuntu/Atlas20/reports/l106_live_g125_live/capital_handoff.json`。启用独立服务后，也可读取 `http://127.0.0.1:8788/api/live/handoff`。准备、执行和巡检结束后，导出器分别原子替换交接文件及同目录下的 `dashboard_snapshot.json`。接口和文件共用一套核算逻辑。每个轨道使用自己的目录。显式指定的 `ATLAS20_TRACK_PROFILE` 必须非空且已注册。使用已有的 `config/track.env` 时须有且仅有一个有效的配置项，否则导出失败。

| `regime_state` | 触发条件 | 套利侧操作 |
|---|---|---|
| `PRE_OPEN_RECLAIM_WARNING` | 在 `00:18 ≤ UTC < 01:05`（北京 `08:18–09:05`）的 47 分钟内，当日预备回执有效且目标总敞口大于已核实的现有敞口 | 停止新增套利，按 `incremental_reclaim_fraction` 提前回收保证金，争取在 `01:00 UTC` 前就绪 |
| `IDLE_CASH_READY` | 当日执行和账户核对成功，目标及持仓均为空，无锁定保证金，信号日 BTC 价格低于 `min(SMA75, SMA100, SMA125)` 超过 4% | 使用已核实的闲置余额。可用余额覆盖全部权益时，闲置比例才是 `1.0` |
| `ACTIVE_TREND` | 当日执行和账户核对成功，目标总敞口及实际持仓均为正 | 仅调配已扣除待补逐仓保证金和 10% 权益安全储备的余额 |
| `WARMUP_DRAIN` | 空仓且距 BTC 唤醒均线 `>= -4%`，或准备、当日执行、余额、持仓、巡检及必要行情未能核实 | 只平不开。切轨期间上一轨道的账户快照仅供展示，等待新轨道完成核对 |

`prepared_manifest_ok` 对应当日 `prepared.json`、轨道和规格、信号截止日、清单与目标文件哈希、数据指纹及目标账本的核验结果。执行器在交易前另行核验原始蜡烛文件。目标总敞口按最近一个完整目标事件的有符号权重绝对值求和。事件可以早于信号截止日，空表头表示现金目标。

盘前可依据前一日已核实的同轨道持仓估算回收额。新清单通过 `target_symbols` 冻结目标资产到 Bitget 合约的映射。改名币映射到同一合约且方向一致时合并计算，每条腿只抵扣一次，大小写统一处理。旧清单没有此映射时按执行记录中的资产 ID 匹配。已锁定的保证金只能抵扣同一合约、同一方向的需求。例如 BTC 已多锁 142.5 USDT，新增 ETH 腿需要 257.5 USDT 时，仍须回收 257.5 USDT。

初始保证金比例为 `min(轨道利用率上限, 0.515 × 目标总敞口)`，再计入已有持仓因浮亏和空头开仓价下限所需的补足额。回收额按腿求和，每条腿至少覆盖其现有持仓与目标持仓各自保证金缺口中的较大值。例如权益 1,000 USDT、目标 1 倍、已有 0.5 倍多头、浮亏 100 USDT、已锁定 257.5 USDT 时，应回收 `515 + 100 − 257.5 = 357.5 USDT`，对应 `incremental_reclaim_fraction = 0.3575`。缺少可用的前一日快照时，按目标初始保证金全额预警。

`idle_allocatable_usdt` 同时受实际可用余额及权益减已锁定保证金的限制，`idle_allocatable_fraction` 是该金额占权益的比例。盘前预警和暂停调配期间两者均为零。

执行后的资金调配需要当日同轨 `latest.json` 与执行状态 `runs` 末条记录共同确认。两者须能按运行时间、事件、目标和轨道核对，且均为 `mode=execution`、`status=ok`。按 `active_event` 核对方向和数量，发生风险缩量时采用有效数量。旧记录中的计划时间 `execution_hint` 只供展示。盘前抵扣昨日持仓时，核对的是昨日已提交的事件。

巡检使用当日同轨 `audit.json` 核对目标和清单摘要、时间、权益、可用余额、实际逐仓占用及逐腿持仓。只有执行与审计均确认空仓、零锁定时，才兼容缺少逐腿明细的旧版成功审计。只有新报告、尚未写入对应状态，或审计证据不一致时，暂停调配。

外部读取静态文件时应检查 `as_of_utc` 与当日时段，过期快照不能作为新增调配依据。Atlas20 不执行跨账户划转。
