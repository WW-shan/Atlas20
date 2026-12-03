# LS105：多头 Top20、熊市空头 Top50

| 项目 | 内容 |
|---|---|
| 日期 | 2026-12-03（Asia/Shanghai） |
| 状态 | 研究预注册；不接实盘；不改变 LS104 |
| 主候选 | `PR2026-12-LS105-H5-LONG20-SHORT50` |
| 机制对照 | `PR2026-12-LS106-H5-LONG20-SHORT21TO50` |
| 基线 | LS104 的 LS45 信号：多空 Top20、S050/G175/M090、4x isolated |
| 执行 | T+1 01:05 UTC、Bitget market 1h open、20bps；50/100bps 为压力口径 |
| 数据 | 当前最新完整 READY Top50 输入、逐日 CMC 排名、Bitget mark/market/funding |
| 止损 | 每腿 20% adverse mark stop；不作为本试验自由变量 |

## 1. 假设与冻结改动

检验扩大可交易空头池是否能改善熊市 weak-four 空头，而不把“小市值”直接等同于下跌。

- 多头 H5、LS22/LS45 21D stronger-holder redistribution、BTC 200D regime、funding-exit 空头不变；
- 熊市 weak-four 仍使用 14D trailing return 从弱到强、每 7 天重排、最多四腿、每腿 0.125x；
- 空头候选仍须有当时可交易的 Bitget 合约、真实 mark、可执行 market fill、funding 过滤和合约量化；
- 当前 H5 多头所持资产从空头候选中排除；空缺不通过重复杠杆补偿；
- LS105 使用 Top50 全部；LS106 只使用原始 CMC 排名 21–50；
- 其他资金费、50% buffers、G175/M090、4x isolated、20% stop、01:05 UTC 均不变。

## 2. 时间与成员证据

历史每日 Top50 由当时的 CoinMarketCap market cap 和价格/成交额/历史门槛重建，禁止用当前名单倒填。自
2026-11-15 起的已认证 READY 快照固定当日 Top20 多头和 Top50 空头池，缺少已覆盖日的快照则失败。
Bitget 可交易历史覆盖 2026-09-22 起的 OOS；2022 起主样本另用当前完整数据重放并明确标为 warmup 研究
证据，不把不存在的早期 Bitget funding 或新上市资产伪造成完整交易所历史。早期 funding 只能用已登记的
Binance proxy + skip 口径，和近期 exact Bitget funding 分开报告。

## 3. 预注册比较

1. 最新 exact-funding OOS：2026-09-22 → 2026-12-02，20bps；基线、LS105、LS106。
2. 全历史：2022-01-01 → 2026-09-21，20/50/100bps，Binance funding proxy + skip。
3. 固定同一目标池/行情/成本，比较终值、Sharpe、MDD、收益日、费用、funding、强平、止损、gross breach。
4. 全历史按年、滚动 365D、空头成员与入选收益归因；若结果依赖单一年度或少数空头则明确拒绝稳健结论。
5. 邻域只检验候选声明内的 14D lookback ±7D，不扫描空头数量、止损、权重、持有带或池子大小。

## 4. 接受与拒绝

LS105 必须同时满足：20bps 全历史终值和 Sharpe 优于基线、MDD 不深于基线 1pp、50bps 终值和 Sharpe
不劣于基线、无新增 short liquidation、无 gross breach，并且改善不是只由单一年度或一笔交易驱动。
否则记为 rejected 或 provisional，不因单次 ZEC 回落而更改生产策略。LS106 是机制拆解，不单独晋级。
任何候选不得自动修改 live targets/state/journal 或撤销当前 venue stop。
