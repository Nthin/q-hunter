# Q-Hunter Daily Ops 当下状态化重构方案

## 目标

将 daily-ops 从按历史接入任务和阶段验收组织，改为按 q-hunter 当前 IT 与业务状态组织。报告应能直接回答：服务是否可用、交易业务是否正常、数据源是否可信、策略是否有效运行、账户当前浮盈与资金状态如何、需要立即做什么。

## 裁决

1. 删除资源巡检：不再采集或报告根分区、Docker build cache、镜像 tag、容器大小等资源数据，也不再生成资源类风险或建议。
2. 删除历史任务口径：移除“本轮接入质量”“观测期”“2026-08-13 部署验收”“D0/Phase 1/Phase 2 阶段对照”等按历史任务组织的章节、基线和待验收项。
3. 保留仍然影响当前生产判断的硬护栏，但改写为当前状态规则：API/bridge/gm-api agent、盘中调度与订单、候选池、StockDB、东财兜底、tick、龙虎榜、事件评分、日级任务、Profit Sweep。
4. 正常预期状态不进入动作清单：例如 15:35 前尚未产生日级结果、变现执行器已启用、已退役数据链路的预期 fail-closed，不再作为 suggestion 重复提示。
5. 输出固定分为七个当前维度：
   - 总体结论
   - API 与服务连接
   - 交易业务状态
   - 数据源质量
   - 策略与事件健康
   - 当前浮盈与资金
   - 日级任务与动作清单
6. 采集脚本输出结构同步改为当前业务语义：`service_connectivity`、`trading_business`、`data_source_quality`、`strategy_health`、`profit_and_capital`、`operational_health`、`actions`；不再输出 `disk`、`new_data_quality`、`p0_governance` 等历史命名。
7. Profit Sweep 只按现网状态和资金不变量检查，不再重复阶段启用前置条件；禁止巡检自动开关 realization。

## 保留的阻断判定

- 应用、bridge、终端、账户或 gm-api agent 不可用；agent 队列异常积压。
- 连续竞价时无 active 会话、调度阶段错误或盘中心跳过期；订单异常或 submission_unknown 偏高。
- 候选池接口不可用、主链 provider 不可用。
- StockDB 不可用、数据陈旧、日线/股本字段契约异常。
- 东财出现 RemoteDisconnected/ConnectionReset/RST；tick 新鲜度拒绝比例超过 50%。
- 龙虎榜运行池 recall 低于 90%、事件 LLM 调用失败比例异常。
- 日级任务卡死、决策超过 30 分钟、预热超过 15 分钟、下单门不变量异常。
- Profit Sweep 台账、结算目标、占用、订单静默或 capital_hold 不变量异常。

## 输出要求

报告只描述采集时点的当前事实。历史日期仅可作为“最近一次成功/失败时间”出现，不得再作为部署验收任务、阶段里程碑或旧方案基线展开。动作清单必须分为“必须处理”和“观察”，正常状态不得伪装成动作项。
