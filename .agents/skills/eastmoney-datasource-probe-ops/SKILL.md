---
name: eastmoney-datasource-probe-ops
description: 每个交易日执行东财 datacenter 动态观测——业绩预告 first_seen_lag（PF，1-2 交易日）+ 财报预约变更追踪（RA，3-5 工作日）。用于填补能力卡 UNKNOWN 项并回写结论。含触发条件、进度记录、结论追加与中止规则。
---

# Eastmoney Datasource Probe Ops

补齐 `docs/datasource/eastmoney-capability-cards.md` 中 UNKNOWN 的两个周期性观测点。NH 已通过同族报表（`RPT_MUTUAL_HOLD_DET`）关闭，不在此 skill 范围。

## 触发条件

- **每个交易日执行一次**，建议开盘/午盘/收盘各一次以累积采样点（多采样可压缩 PF 观测期到 1 天）。
- PF 观测期：**1-2 个交易日**；RA 观测期：**3-5 个工作日**。
- 可选密集轮询：`--pf-watch-minutes N`（观测窗口内每 60 秒采样一次，用于确认公告在盘中的精确出现时间）。
- 非交易日（周末/节假日）无需执行；脚本会按观测日计数自动识别。

## 执行

```bash
python3 .agents/skills/eastmoney-datasource-probe-ops/scripts/run_daily_observation.py
```

可选参数：

```bash
# PF 密集轮询：执行后持续采样 N 分钟，观测最新 NOTICE_DATE 的精确出现时间
python3 .agents/skills/eastmoney-datasource-probe-ops/scripts/run_daily_observation.py --pf-watch-minutes 120
# 只跑 PF / 只跑 RA
python3 .agents/skills/eastmoney-datasource-probe-ops/scripts/run_daily_observation.py --only pf
python3 .agents/skills/eastmoney-datasource-probe-ops/scripts/run_daily_observation.py --only ra
```

脚本幂等可重复，每次执行追加一个采样点；依赖 `ssh qh` 与 `docker exec q_hunter_app` 可达。

## 下次执行时间建议

脚本每次执行结束会打印「下次执行时间建议」：

- **观测未完成**：按当前时段建议——早盘后执行 → 午盘；午盘后执行 → 收盘后；收盘后执行 → 次日开盘。早/午/晚各一次即可压缩 PF 观测期到 1 天。
- **周末**：建议下一交易日 09:30-10:00 开盘执行。
- **观测完成**（PF/RA 均达中止条件）：提示无需继续，结论已写入能力卡。

## 密集轮询触发判断（仅建议，不自动执行）

默认**不需要**每日常态执行 `--pf-watch-minutes`；首采已确认业绩预告前一日晚间上接口、盘前必然可见，早/午/晚采样足以判定边界。

仅在脚本检测到以下情况时输出建议（**仅建议，需你确认后才真实执行**，脚本不会自动运行）：

> 午盘（≥12:00）采样发现最新 NOTICE_DATE 仍为**昨日**（疑似当日公告尚未上接口或盘中才发布，与常态「前一日晚间可见」不符）。

此时建议补一次：

```bash
python3 .agents/skills/eastmoney-datasource-probe-ops/scripts/run_daily_observation.py --pf-watch-minutes 120
```

以定位当日公告的精确可见时刻。确认后手动执行。

## 进度记录

- `state/observation_state.json`：观测日列表、PF 采样点与 first_seen 事件、RA 快照 hash 与变更事件。
- 每次执行后脚本打印当前进度：已观测天数、PF 已确认 first_seen 的 NOTICE_DATE 数、RA 累计变更事件数。

## 结论记录

- 达到任一中止条件后，脚本自动把结论追加到 `docs/datasource/eastmoney-capability-cards.md` 的「动态观测结论」章节（含 first_seen_lag 分布、RA 变更语义）。
- 追加前请人工复核结论与能力卡既有四态标注的一致性。

## 观测完成后的文档同步 hook

达到中止条件后，脚本除追加能力卡外，会打印「文档同步 hook」清单（**仅建议，需你确认后更新，脚本不会自动修改这些文档**）：

1. `data-source-registry.md` §15 业绩预告备注⑤：按 first_seen_lag 实测值细化（当前文本为"前一日晚间已上接口，盘前必然可用"）。
2. `data-source-registry.md` §16 财报预约备注⑥：按观测变更事件数更新变更率。
3. `eastmoney-capability-cards.md` 四态标注：若观测把 UNKNOWN 落定为具体值，同步核对。

同步原则：能力卡是新结论的权威来源，registry/blocklist/eastmoney-api 三文档的事实描述需对齐能力卡；只对齐事实，不收窄既有 provider API 面。

## 中止条件

| 项 | 正常中止 | 提前中止 | 异常中止 |
|---|---|---|---|
| PF | 观测满 2 个交易日且确认 ≥2 个不同 NOTICE_DATE 的 first_seen | 单日多采样已确认当天公告可见性（早盘/盘中/收盘三时段）| 数据源连续 3 次不可达：暂停并人工核查，不自动下结论 |
| RA | 观测满 5 个工作日 | 捕获 ≥1 个预约变更事件且连续 3 个观测日无新事件 | 同上 |
| 通用 | — | — | 脚本连续 3 次采集失败：警告，暂停 |

## 风险规则

- 采集失败只记录，不覆盖已保存的快照；下次成功时重试 diff。
- first_seen 事件以 NOTICE_DATE 为业务日期口径，首次出现时间记 `first_seen_at`；lag = first_seen_at − NOTICE_DATE 0 点。
- RA 变更事件仅统计关键字段变化（`FIRST_APPOINT_DATE`/`APPOINT_PUBLISH_DATE`/`IS_PUBLISH`/`ACTUAL_PUBLISH_DATE`/`FIRST_CHANGE_DATE`），同一 (code,report) 的重复 diff 自动合并。
