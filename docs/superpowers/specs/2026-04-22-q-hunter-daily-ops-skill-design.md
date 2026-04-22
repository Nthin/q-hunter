# Q-Hunter 日常运维巡检 Skill 设计

## 目标

为 q-hunter 建立一个可重复调用的日常运维 skill，用于 ali 服务器巡检，覆盖以下三类状态：

1. q_hunter 与 Windows 侧 gmtrade-bridge 的连通性与健康状态
2. 当日开盘后的模拟盘盘中执行状态，包括会话、成交、候选筛选、策略组执行摘要、数据源降级情况
3. 服务器磁盘空间、Docker 镜像与 build cache 占用情况

产出要求是统一的中文巡检结论，而不是零散命令输出。

## 设计原则

- **流程与采集分离**：`SKILL.md` 负责说明何时使用、如何判断异常、如何组织结论；脚本负责稳定采集。
- **最小依赖**：脚本只依赖本机已有 Python 标准库，通过 `ssh ali` 远程执行检查，避免新增第三方依赖。
- **结果结构化**：脚本输出标准 JSON，便于 skill 按固定结构生成中文摘要。
- **面向重复使用**：同一 skill 应能在今后每日巡检、盘中排障、部署后复核时重复调用。

## 方案对比

### 方案 A：纯流程型 Skill

只写 `SKILL.md`，由代理根据文档手工执行命令。

- 优点：实现成本最低
- 缺点：每次都要重复拼装命令，结果格式不统一，不利于稳定复用

### 方案 B：流程 + 一键采集脚本

`SKILL.md` 描述巡检流程、异常判定与结论模板；脚本统一采集远端状态并输出 JSON。

- 优点：执行稳定、结果一致、最适合日常运维复用
- 缺点：需要维护一个脚本文件

### 方案 C：纯脚本型 Skill

将 skill 退化成脚本入口，文档只保留极少说明。

- 优点：执行快
- 缺点：缺少“何时判定异常、如何汇总结论”的约束，skill 价值不足

## 推荐方案

采用 **方案 B：流程 + 一键采集脚本**。

## Skill 目录结构

目录位置：`~/.agents/skills/q-hunter-daily-ops/`

建议结构：

```text
q-hunter-daily-ops/
├── SKILL.md
└── scripts/
    └── check_ali_daily_ops.py
```

## SKILL.md 设计

### 元数据

- `name`: `q-hunter-daily-ops`
- `description`: 以触发条件为中心，描述为“当需要检查 q-hunter 在 ali 服务器上的日常运行状态、盘中模拟交易执行、gmtrade-bridge 连通性或服务器磁盘占用时使用”

### 主体内容

`SKILL.md` 只保留高价值说明，控制在 200 行以内，包含：

1. **Overview**
   - 说明该 skill 用于 q-hunter ali 现网日常巡检
2. **When to Use**
   - 盘中巡检
   - 部署后复核
   - bridge 可用性怀疑
   - 磁盘占用增长过快
3. **Checklist**
   - 运行采集脚本
   - 根据 JSON 判断 bridge / 应用 / 盘中执行 / 数据源 / 磁盘状态
   - 产出中文结论，按“正常 / 风险 / 建议处理”组织
4. **异常判定规则**
   - bridge 健康失败、代理接口超时、盘中心跳长时间不更新、活跃会话缺失、磁盘余量低、Docker cache 过大等
5. **输出模板**
   - 总体结论
   - bridge 状态
   - 模拟盘与盘中执行状态
   - 数据源降级与慢接口
   - 磁盘与清理建议

## 采集脚本设计

脚本文件：`~/.agents/skills/q-hunter-daily-ops/scripts/check_ali_daily_ops.py`

### 输入

- 默认无参数，直接执行标准巡检
- 可选支持：
  - `--timeout`：远端 HTTP 请求超时秒数
  - `--session-id`：指定巡检某个模拟盘 session；缺省时自动选 active session，否则退回最新 session

### 采集内容

#### 1. bridge 与应用健康

- `docker ps`
- `http://127.0.0.1:44000/health`
- `http://127.0.0.1:44000/api/system/config`
- `http://127.0.0.1:44000/api/bridge/health`
- 必要时容器内访问 `host.docker.internal:47001/health`

#### 2. 盘中模拟交易运行状态

- `http://127.0.0.1:44000/api/paper-trading/intraday/runtime`
- `http://127.0.0.1:44000/api/paper-trading/sessions`
- 活跃或最新 session 的：
  - `/api/paper-trading/sessions/{id}`
  - `/api/paper-trading/sessions/{id}/trades`
  - `/api/paper-trading/sessions/{id}/positions`
- 策略组状态：
  - `/api/strategy-groups/candidate-summary?group_ids=<group_id>`
  - `/api/strategy-groups/{group_id}/execution-candidates/preview?limit=10`
- 市场基础池：
  - `/api/market-universe/base-snapshot`

#### 3. 磁盘与 Docker 占用

- `df -h`
- `docker system df`
- `docker ps -s`
- `docker image ls`

### 输出 JSON 结构

脚本输出顶层 JSON：

```json
{
  "collected_at": "2026-04-22T10:30:00+08:00",
  "bridge": {},
  "paper_trading": {},
  "strategy_group": {},
  "market_universe": {},
  "disk": {},
  "risks": [],
  "suggestions": []
}
```

其中：

- `bridge`：应用健康、bridge 代理健康、调度器关键状态、容器状态
- `paper_trading`：活跃 session、盘中心跳、最近成交、持仓、未终态或异常订单
- `strategy_group`：候选数、执行预筛状态、selection filter 状态、候选预览接口耗时
- `market_universe`：基础池口径与 base snapshot
- `disk`：根分区使用率、可用空间、Docker 镜像与 build cache 可回收空间
- `risks`：脚本按阈值归纳的风险项
- `suggestions`：脚本按风险生成的建议项

## 异常判定规则

### bridge / 应用

- `/health` 非 200：应用异常
- `/api/bridge/health` 非 200 或返回非 `ok`：bridge 链路异常
- 调度器非 `intraday_active` 且当前处于 09:30-15:00 盘中时段：记为风险

### 盘中执行

- 无 active session：记为风险
- `last_intraday_tick_at` 相对当前时间滞后超过 `max(180 秒, 3 × interval_seconds)`：记为风险
- 当日无任何成交不直接判错，但需标注“当日暂未成交”与当前持仓状态
- 出现 `pending_cancel`、大量 `rejected`、卖单仓位不足等异常状态时列为风险项

### 策略组与数据源

- `execution_prefilter_status` 非预期状态：记为风险
- `selection_filter_status` 为降级：记为“已知降级”，若接口可用则不升级为阻断
- provider manifest 中出现 `unavailable`：列出但区分是否影响主链路；若仅 `itick=unavailable`，标记为已知降级，不单独判为阻断
- candidate summary 全量接口耗时 > 20 秒：记为性能风险

### 磁盘

- 根分区使用率 >= 80%：风险
- Docker build cache >= 5GB：建议清理
- 可回收旧镜像明显积累：建议清理

## 数据流

1. skill 触发
2. 运行 `check_ali_daily_ops.py`
3. 脚本通过 `ssh ali` 采集远端状态并输出 JSON
4. skill 读取 JSON
5. 按固定模板生成中文巡检结论

## 非目标

- 不直接修改 ali 服务器状态
- 不自动清理镜像、卷或 build cache
- 不自动重启服务
- 不生成额外文档或日报文件

## 验收标准

满足以下条件即认为该 skill 设计达标：

1. 能通过单次调用完成 3 大类巡检采集
2. 输出为结构化 JSON，便于稳定摘要
3. 可明确指出 bridge、盘中执行、数据源降级、磁盘空间四类问题
4. `SKILL.md` 足够短，可被稳定触发和读取
5. 不引入额外第三方依赖
