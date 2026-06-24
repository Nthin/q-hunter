# docs/q_hunter/ — 非权威 PRD 灵感稿

> ⚠️ **本目录下的 5 份 md 不是 contract，不是运行架构的权威视图。**
> 它们是 2026 年 4 月前产出的 LLM 研究稿（claude / gemini / gpt / grok / master v1.0），
> 包含大量 **依赖 L2 / tick_data、或依赖 qh 环境暂时不可用数据源** 的设计灵感，
> 其中 30%~40% 的核心信号不会在当前 Phase 1~2 内实现。
>
> **权威视图见**：
> - `docs/common/architecture.md` — 当前运行架构的唯一权威视图，包含 §6 内置策略清单、§13 Phase 1 Enable Matrix、§14
    核心故事线优化点；
> - `docs/common/strategy-enablement-analysis.md` — 每个策略是否已 enabled、是否已入盘中链路、是否拿到所需数据的事实状态；
> - `docs/datasource/data-source-registry.md` — 每条当前可用数据源的主链 / 缓存 / 验真状态，其中 §二"运行期隐形缺失 /
    近零贡献清单"记录"名义启用但近期实际近乎无贡献"的事实；
> - `docs/datasource/data-source-blocklist.md` — 数据源黑名单 / 不接入决策登记：承载已下线（原 registry
    §15/§15.1/§15.2/§15.5）、qh 验真失败、替代源告警、新闻覆盖采集下线等历史决策（2026-05-08 拆分落地，对应差距报告 §3.12）。
>
> **本目录下每份 md 顶部已加 banner**，提示该份稿件的身份与生效范围；表 1 集中登记 PRD 概念 → registry code → 实现状态的对照。
>
> 背景：`docs/common/Q-Hunter项目vs文档差距与可优化点分析报告.md` §3.2 明确"5 份 LLM 报告 + 架构文档 +
> 实现状况构成三层视图 / LLM 报告写的是设计灵感（含大量未实现内容） / 架构文档基于 LLM 报告'理论上落地' / 实际只有 13 个
> enabled 策略中 ~5 个真实贡献信号"，本 README 为 §3.2 整改的落地物之一。

---

## 表 1：PRD 概念 → registry code → 实现状态一览

图例：

- ✅ **已实现**：registry 中 `status=ENABLED`，有独立实现类，模拟盘主链实际消费。
- ⚠️ **已实现但降级 EXPERIMENTAL**：registry 中有独立实现类，但因 qh 环境数据源长期不可用，`status` 由 `ENABLED` 改为
  `EXPERIMENTAL`，当前不再占用策略组合权重；满足恢复条件后可改回。
- ❌ **未实现（Experimental 占位）**：registry 中登记可见但 `status=EXPERIMENTAL`，无独立实现文件，以 `UnimplementedStrategy`
  占位，`compute_abr()` / 相关 L2 因子均返回 `unavailable`。Phase 1~2 不实现。
- 🚫 **不会实现**：PRD 描述的信号或过滤器依赖 A 股免费源不可用的数据（如逐笔委托流 / VPIN / CancelRate），Phase 1~2 不纳入实现路线图。

### 1.1 Hunt 策略（PRD income / hunt 类）

| #  | PRD 概念（见各份 md）                                                                  | registry code                  | 实现状态                   | 备注                                                                                                                                                                                                                                                                                        |
|----|---------------------------------------------------------------------------------|--------------------------------|------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 1  | 尾盘执行残留延续（q_hunter.md A-1 最高优先 / claude #3 / gpt #3 / grok #2 / gemini "尾盘残余执行"） | `tail_execution_continuation`  | ✅ 已实现                  | 2026-05-08 Phase B-12 完整落地 PRD "14:50~14:55 自动限价挂单" 语义：`intraday_executable=True` + `intraday_windows=(("14:50","14:55"),)` + `execute_in_daily_flow=False`；依赖 minute_bars（pytdx 未启用时自动跳过）。详见 `architecture.md` 顶部"止血公告 3"。                                                               |
| 2  | 北向资金早盘强势流入（q_hunter.md A-2 / claude #10 / grok #3 涉及）                           | `northbound_flow`              | ⚠️ 已实现但降级 EXPERIMENTAL | 2026-05-08 止血：AkShare `stock_hsgt_hold_stock_em` 长期返回 2024-08-16 历史快照，provider 7 天 lag 阈值始终触发降级 → 100% `MISSING_DATA`。实现类保留，待接入雪球 / 东财 / 港交所替代源后可恢复 ENABLED。                                                                                                                              |
| 3  | 公告事件驱动猎取（q_hunter.md A-3 / claude #11 / gpt #6 / grok #3 / gemini "事件驱动"）       | `announcement_event`           | ✅ 已实现                  | 依赖巨潮公告 + LLM 评分；`LLM_PROVIDER_TYPE=disabled` 时退化关键词粗分；`llm_call_budget_per_run` 语义为事件条数（非 batch 数），超预算时按 `_LLM_PRIORITY_ORDER`（regulatory > announcement_negative > announcement_positive > index_rebalance）稳定排序截断（Phase B-18）；需靠 `target_symbols = execution_candidates ∪ positions` 过滤。 |
| 4  | 冲击扫单后中位价回补（q_hunter.md A-4 / claude #2 / gpt 未单列 / grok #4 "短时冲击扫单"）            | `impact_sweep_recovery`        | ❌ 未实现（Experimental 占位） | 依赖逐笔成交 OFI（Order Flow Imbalance），A 股免费源无 Level-2 逐笔委托，`compute_abr()` 返回 `unavailable`；Phase 3 再看。                                                                                                                                                                                        |
| 5  | 隐性吸筹波段 / BSR 升级（q_hunter.md A-5 / claude #5 / gpt #5 "多日吸筹波段" / grok #5）        | `hidden_accumulation`          | ✅ 已实现                  | PRD 原意用 Level-2 主动买卖比（BSR）精判；当前实现退而求其次用 `amp_5` + `turnover_rate` + `dev_vwap` 近似，属可接受的日线版降级。                                                                                                                                                                                             |
| 6  | 流动性踩踏恢复 / 错杀狙击（q_hunter.md A-6 / grok #1 "极端流动性冲击" / gpt #4 "流动性踩踏恢复"）          | `liquidity_crash_recovery`     | ❌ 未实现（Experimental 占位） | 依赖 1m 盘口 + 量比 + RSI + LLM 利空识别；当前无 L2 盘口源，无 LLM 新闻利空识别器。Phase 3 再看。                                                                                                                                                                                                                       |
| 7  | 指数增强被动调仓跟随（q_hunter.md A-7 / claude #7 / gpt #7 / grok #3 子项）                   | `index_rebalance`              | ⚠️ 已实现但降级 EXPERIMENTAL | 2026-05-08 止血：仅有当日指数成分快照，没有稳定的成分 diff 事件源 → 100% `NOT_TRIGGERED` 0 分。实现类保留，待接入指数调仓事件源（成分 diff 公告解析或交易所定期发布）后可恢复 ENABLED。                                                                                                                                                                  |
| 8  | 龙虎榜机构席位追踪（q_hunter.md A-8 / claude #12）                                         | `dragon_tiger`                 | ✅ 已实现                  | 依赖 T-1 龙虎榜缓存；当前 `min_net_buy_m=3000` 对应 `min_strength=0.06`，实测样本强度分布偏 0，建议改为横向分位阈值（待做）。                                                                                                                                                                                                   |
| 9  | 开盘竞价承接延续（q_hunter.md A-9 / gpt #1）                                              | `opening_auction_continuation` | ✅ 已实现                  | 日线 + bridge `/quotes/snapshot` / pytdx 实时快照。                                                                                                                                                                                                                                              |
| 10 | 盘中未完成执行跟随（q_hunter.md A-10 / gpt #2 / claude "盘中执行跟随"）                          | `intraday_execution_follow`    | ❌ 未实现（Experimental 占位） | 依赖连续 6 个 5m 窗口的 `ABR_5m`；当前 `compute_abr()` 返回 `unavailable`，无精确逐笔主动买卖方向源。Phase 3 再看。                                                                                                                                                                                                     |
| 11 | 龙头带动的板块扩散（gpt #8 / claude "板块扩散"）                                               | `sector_leader_diffusion`      | ✅ 已实现                  | BaoStock 证监会行业分类主路径（原东财行业链路已 2026-04-10 收口）+ 15 分钟板块统计缓存 + bridge/pytdx 涨跌幅 + 北向/龙虎榜辅助。                                                                                                                                                                                                   |

### 1.2 Avoid 策略（PRD avoid 类）

| # | PRD 概念                                                            | registry code                  | 实现状态                   | 备注                                                                                                                                             |
|---|-------------------------------------------------------------------|--------------------------------|------------------------|------------------------------------------------------------------------------------------------------------------------------------------------|
| 1 | 高频报撤锁定 / CancelRate（q_hunter.md B-1 全局第一闸 / claude #1 "高频报撤盘口闪烁"） | —                              | 🚫 不会实现                | 需要 L2 逐笔委托流（撤单 / 报单分量），A 股免费源（AkShare / 雪球 / 东财公开）均不提供撤单维度；Phase 1~2 不纳入实现路线。                                                                  |
| 2 | VPIN 流动性毒性（q_hunter.md B-2 / claude #9）                           | `liquidity_toxicity_alert`     | ❌ 未实现（Experimental 占位） | 依赖 L2 成交流 buy/sell 量差，`compute_abr()` 返回 `unavailable`；Phase 3 L2 接入后再看。                                                                       |
| 3 | 假突破陷阱（q_hunter.md B-3 / gpt #9 / grok #4 部分）                      | `false_breakout_trap`          | ✅ 已实现                  | 日线 + 实时快照 + HHV20 结构。                                                                                                                          |
| 4 | 高位派发 / 量价背离（q_hunter.md B-4 / gpt #10）                            | `high_distribution_divergence` | ✅ 已实现                  | 日线 + 分钟线（GM Provider → pytdx → BaoStock），pytdx 未启用时降级不加载。                                                                                      |
| 5 | 拥挤动量末端（q_hunter.md B-5 / gpt #11 / grok #6 avoid 部分）              | `crowded_momentum_terminal`    | ✅ 已实现                  | 日线慢变量，不入盘中白名单（`intraday_executable=False`），daily 结盘后运行。                                                                                        |
| 6 | 机器震荡收割日（q_hunter.md B-6 / gpt #12）                                | `machine_oscillation_harvest`  | ✅ 已实现                  | 日线 + 分钟线，pytdx 未启用时降级不加载。                                                                                                                      |
| 7 | 监管 / 风险提示压制（q_hunter.md B-7 / gpt #13）                            | `regulatory_risk_suppression`  | ✅ 已实现（hard_exit）       | 2026-05-08 Phase B-14：`avoid_severity="hard_exit"`，命中且 `has_position=True` 时强制 EXIT，覆盖组级 `avoid_policy=block_only`；实现 PRD "hard avoid 第一闸" 语义。 |

### 1.3 PRD 因子与系统架构层的未实现项

| PRD 因子 / 架构描述                                      | 当前代码状态                                                                                                                                       | 类别                                                            |
|----------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------|---------------------------------------------------------------|
| `ABR_x`（主动买入比，1m/5m/30m）                           | `compute_abr()` 返回 `unavailable`                                                                                                             | 🚫 不会实现（需 L2 主动买卖方向）                                          |
| `OFI_t`（订单流不平衡）                                    | 无因子注册                                                                                                                                        | 🚫 不会实现（需 L2 买卖盘加权量变化）                                        |
| `BSR_t`（主动买卖比）                                     | 无因子注册                                                                                                                                        | 🚫 不会实现（需 L2 主买主卖分量）                                          |
| `TailRatio_t`（尾盘成交占比）                              | 已实现为 `tail_volume_ratio`                                                                                                                     | ✅ 已实现                                                         |
| `DevVWAP`（VWAP 偏离度）                                | 已实现为 `dev_vwap`                                                                                                                              | ✅ 已实现                                                         |
| `VPIN`（成交量同步知情交易概率）                                | 无因子注册                                                                                                                                        | 🚫 不会实现（需 L2 成交流）                                             |
| `CancelRate_t`（撤单率）                                | 无因子注册                                                                                                                                        | 🚫 不会实现（需 L2 逐笔委托 + 撤单回报）                                     |
| `NorthFlow`（北向累计净流入）                               | 已实现为 `northbound_flow` 因子，但数据源长期 stale                                                                                                       | ⚠️ 因子存在，数据链断裂；策略级已降级 EXPERIMENTAL                             |
| `SentScore`（公告情绪）                                  | 已实现为 `event_score`（命名差异）                                                                                                                     | ✅ 已实现（jieba 关键词 + LLM 精判）                                     |
| `InstitScore`（龙虎榜机构得分）                             | 已实现为 `dragon_tiger_strength`（命名差异）                                                                                                           | ✅ 已实现                                                         |
| `VR`（量比）                                           | 已实现为 `turnover_rate` / 相关衍生                                                                                                                  | ✅ 已实现                                                         |
| `Spread` / `DepthImb`（盘口毒性）                        | 无因子注册                                                                                                                                        | 🚫 不会实现（需 L2 盘口）                                              |
| `IndexAddProb`（指数调入概率）                             | 无因子注册；registry 里 `index_rebalance` 策略使用 `index_rebalance_score` 替代                                                                           | ⚠️ 替代因子存在，当前 100% 0 分（缺稳定事件源）                                 |
| 系统三层架构（Hard Avoid 过滤 / Hunt 打分 / Execution Engine） | 已实现：`signal_aggregator.aggregate_signals` + `strategy_runtime.evaluate_symbol_strategies` + `paper_trading_daily` / `paper_trading_intraday` | ✅ 已实现（与 q_hunter.md "系统三层架构" 对齐）                              |
| PRD "先 1/3 仓 → 承接确认后加仓" 分批入场                       | Phase B-15 落地 `initial_size_fraction` 等语义                                                                                                    | ✅ 已实现（见 `Q-Hunter项目vs文档差距与可优化点分析报告.md` §2.5 "已落地 Phase B-15"） |

---

## 每份 md 的定位

| 文件                         | 时点         | 定位                                                                          | 当前仍有参考价值的内容                                                               |
|----------------------------|------------|-----------------------------------------------------------------------------|---------------------------------------------------------------------------|
| `q_hunter.md`（master v1.0） | 2026-04    | "统一优化版策略矩阵"，A + B 表格最完整，是其它 4 份 LLM 稿的归并结果                                  | A / B 策略矩阵、系统三层架构（与当前实现最接近）、推荐开发路线图                                       |
| `q_hunter-claude.md`       | 2026-03~04 | Claude 对 9 个 PRD 概念的公式升级（升级为 OFI / BSR / VPIN）+ 新增北向 / 公告 / 龙虎榜 3 个"代码专属"类别 | 公告情绪得分公式、龙虎榜机构得分公式（当前实现为 `event_score` / `dragon_tiger_strength`，命名不同）    |
| `q_hunter-gemini.md`       | 2026-03~04 | 行业格局研究（量化资金体量、百亿私募占比）+ 微观特征识别（幌骗交易 / 动量点火）                                  | 量化行为学背景；对"为什么需要 avoid 策略"提供研究底色                                           |
| `q_hunter-gpt.md`          | 2026-03~04 | 14 策略最完整版（8 income + 6 avoid），字段口径最严谨                                       | 系统层建议（三层拆分、先做 4 个、配置字段表、3 阶段开发路线）在 2026-04 起已分别落地到 `architecture.md` 与注册表 |
| `q_hunter-grok.md`         | 2026-03~04 | 6 大类 + LLM / 外部事件抓取增强 + 合规风控                                                | 外部事件源思路（2025 程序化新规、证监会公告爬取等合规边界）                                          |

---

## 与架构文档的引用规则

1. **新策略设计稿**：可在本目录下新增，但必须以 `q_hunter-<topic>.md` 命名 + 头部 banner 声明"非权威灵感稿"；落地前由
   `architecture.md` 的 §6 / §13 收敛。
2. **修改既有 md**：只允许补正表 1 的 registry code / 实现状态列；原文 PRD 正文不回写代码事实（保留作为设计历史快照）。
3. **FAQ 排序**：开发者读到这里时，阅读顺序应当是 `architecture.md` → `strategy-enablement-analysis.md` →
   `data-source-registry.md`（当前主链）→ `data-source-blocklist.md`（已下线 / 不接入决策）→ 本 README 的表 1 → 对应 md
   原文（仅作为研究背景）。
