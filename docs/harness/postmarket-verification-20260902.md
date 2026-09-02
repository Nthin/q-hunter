# 模拟盘盘后验证报告 2026-09-02

> 对齐：P0 结构修正（`paper-trading-order-behavior-correction-plan-20260831.md`）上线后首个完整交易日；本日同时为 mutex 独立族（`abr_tick`）live 生效首日。

## 结论

**A1~A6 全部 PASS，0 FAIL，无 P0 静默失败；本日验证通过。**

- 槽位自愈实证：09-01 收盘 occupied=11（历史超限）→ 09-02 开盘 11 笔交易日 time-stop 卖出 → 收盘 occupied=10 = max_positions，`query_ok=true`。
- mutex 独立族在真实盘中命中：3 笔决策快照实测同族多 ABR 同时触发并被正确收口（raw > independent，`mutex_suppressed_trigger_codes` 非空）。
- 当日交易 21 笔全部 `filled`，10 笔 OPEN 决策全部 `dispatch.outcome=ordered` 且精确链回 trade（无 blocked、无静默失败、无 pending）。
- 当日成交结构：09:32 CST 一笔清仓 11 只（持有 1 交易日）→ 09:42~09:48 新开仓 10 只，10/10 槽位全为 ABR 族（primary trigger = impact_sweep_recovery）。

## 验证环境

| 项 | 值 |
|---|---|
| 服务 | `q_hunter_app` Up 24h；API 经 ssh 隧道访问（本机不在 192.168.100.x 网段，`/health` 直连超时）|
| session | 5（active，group 4，08-02 启动）|
| 当日交易 | buy=10 / sell=11，全部 `filled` |
| 归因 | `attribution_v2` 累计 delta=0（addressed 469 / unattributed 336，历史正常）|
| Profit Sweep | principal=100,000，high_water=113,026. 3，swept=6,000，`last_settled_trade_date=2026-09-02`，未受影响 |

## Phase 1 · P0 验证证据矩阵

| 检查 | 判定 | 证据 |
|---|---|---|
| A1 V5 score 审计活体 | PASS | 当日 10 笔买单 `score_method_unknown_count=0`、`score_method_audit_ok=true`；三 ABR（impact/liquidity/intraday）在快照中 class 均为 `rule_based`；`input_manifest.score_audit.unknown_triggered=0` |
| A2 OPEN/ADD 收口 | PASS | 10 笔 `final_action=open` 全部 `dispatch.outcome=ordered` 且 `dispatch.trade_id` 关联成立；`entry_dispatch`: actionable=0 = ordered(0)+submission_unknown(0)+Σblocked(0)，`pending_after_finalize=0`（最近一次运行口径）|
| A3 槽位自愈 | PASS | `entry_slot.occupied=10` ≤ `max_positions=10`，positions=10，`query_ok=true`；occupied_before/after 序列 1→10 逐个递增，最后 `after=10` |
| A4 §6 运行计数守恒 | PASS | `signal_ensemble.raw=164 = independent(139) + mutex_suppressed(25)`；occupied=10 = positions(10) ∪ open_uncertain(0)；`query_ok=true` 非失败态 |
| A5 mutex 独立族语义 | PASS | 实测 3 笔同族命中：id 15106（raw=3>indep=2，压 `liquidity_crash_recovery`）、id 15108（压 `intraday_execution_follow`）、id 15110（双压）；`triggered_signal_families` 中 `abr_tick` 只计 1 族；10 笔 OPEN 全部 independent=2（abr_tick+sector_leader_diffusion）满足 min=2，无单族开仓 |
| A6 交易日 time stop | PASS | 11 笔 time-stop 卖出全部带 `time_stop`: holding_trading_days=1、buy_date=2026-09-01、calendar_source=gm_provider；manifest：status=ok、source=gm_provider、coverage_complete=true、skipped=false；无自然日退化 |
| 归因守恒 | PASS | 三维度 gross/net delta=0；`unattributed` 336 笔未变，08-12 前历史，非回归 |

> A6 脚本层 WARN 仅为枚举口径：manifest `time_stop_calendar_status` 实值 `ok`（脚本期望字面 `available`），二者同义（日历可用），不构成缺陷。

## Phase 2 · §8 六问当日数据采集

| 问 | 当日数据 | 结论 |
|---|---|---|
| 1 impact 资金/槽位占比 | 当日 10/10 新开仓全部经 ABR 族，primary=`impact_sweep_recovery`；收盘持仓 10 只。累计（P0 前）：strategy_contribution 维度 impact gross=-1,103.98 / n=298 / win=43.4%；entry_route 维度 impact -22,54.93 / n=262 / win=39.5%（口径不同，仅记录）。**mutex 上线后首日，无前缀对比基线** | 单日数据不足；继续按日观测 |
| 2 tail 阻断主因 | 当日 0 笔决策以 `tail_execution_continuation` 为 primary；无 tail 相关 blocked 样本 | 数据不足（需累计 ≥5 交易日）|
| 3 分数-收益单调性 | 当日 10 笔买入 final_score∈[0.5897, 0.8025]，均值 0.6496，**未平仓无已实现收益**；卖出 11 笔为昨日买入（盈利单 -987.98 由 09-01 持仓 T+1 承接） | 数据不足（需要持仓到 next 平仓才能分桶） |
| 4 tail 预留槽位/现金必要性 | 依赖问 2 | 数据不足 |
| 5 调参证据（abr_min/权重/sizing/repricing） | 依赖问 1/3 | 无数据，不提前调参 |
| 6 持有期结构 | 交易日口径首日：11 笔持仓均持有 1 个交易日（09-01 买 → 09-02 卖）；自然日口径同为 1 天，两口径暂不可区分 | 需多日积累再对比 |

额外事实：当日 impact 族净实现 -987.98（09-01 买入价承接 09-02 开盘价），sector 族 -8.02；09-01 与 09-02 两个月 impact 合计 +591.93。

## 记录与后续

- 无 FAIL → 未触发 §5.3「失败即阻断 / 回滚」，本日不修改任何 session/持仓/参数。
- 遗留点 A 活体现已全部兑现（A1~A6 均经真实当日数据读回，非仅代码审查）。
- 遗留点 C：累计 ≥5 个交易日后回补问 2/4/5；问 1/3/6 需 3~5 个交易日形成基线，届时按 §8 流程产出调参建议（只建议、不自动调参）。

## 数据与命令留痕

- 检查脚本：`.agents/skills/q-hunter-postmarket-review/scripts/postmarket_check.py --date 2026-09-02 --base-url http://127.0.0.1:44000 --session-id 5` ⇒ PASS=11 FAIL=0 WARN=1（口径）SKIP=1（A4 键名带点号，人工补查）
- 数据源：`GET /api/paper-trading/sessions/5`（input_manifest）、`/trades`（全量 805，当日 21）、`/positions`（10）、`/strategy-attribution`（维度×3 + daily）、`/sweep/status`、`/sweep/ledger`