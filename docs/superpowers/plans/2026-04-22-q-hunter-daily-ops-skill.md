# Q-Hunter 日常运维巡检 Skill Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 创建一个可重复调用的 q-hunter ali 现网日常巡检 skill，统一检查 bridge、盘中模拟交易执行与服务器磁盘/Docker 占用，并输出结构化 JSON 供中文结论汇总使用。

**Architecture:** skill 由 `SKILL.md` 与一个标准库 Python 采集脚本组成。`SKILL.md` 负责定义触发条件、巡检流程、风险判定和汇总模板；脚本负责通过 `ssh ali` 远程执行 HTTP/系统检查并输出统一 JSON。

**Tech Stack:** Markdown skill spec、Python 3 标准库（`subprocess`、`json`、`argparse`、`datetime`、`tempfile`）、SSH、远端 Docker/HTTP API。

---

### Task 1: 建立基线与 skill 文件骨架

**Files:**
- Create: `~/.agents/skills/q-hunter-daily-ops/SKILL.md`
- Create: `~/.agents/skills/q-hunter-daily-ops/scripts/check_ali_daily_ops.py`

- [ ] **Step 1: 记录无 skill 的基线缺口**

执行一个最小基线检查：说明如果没有 skill，日常巡检通常会缺少统一的检查顺序、异常阈值和结论模板。把这些缺口作为 skill 内容必须补齐的对象。

- [ ] **Step 2: 创建目录骨架**

创建以下目录结构：

```text
~/.agents/skills/q-hunter-daily-ops/
└── scripts/
```

- [ ] **Step 3: 编写最小可触发的 `SKILL.md` 初稿**

先放入 frontmatter 和最小章节骨架：

```markdown
---
name: q-hunter-daily-ops
description: Use when checking q-hunter on the ali server for gmtrade-bridge connectivity, intraday paper trading execution status, data-source degradation, or disk and Docker space pressure.
---

# Q-Hunter Daily Ops

## Overview

## When to Use

## Checklist

## Risk Rules

## Output Format
```

- [ ] **Step 4: 验证 skill 基本结构存在**

人工检查以下条件是否满足：

```text
1. 目录名只包含字母、数字、连字符
2. 存在 SKILL.md
3. 存在 scripts/check_ali_daily_ops.py 占位文件
4. frontmatter 包含 name 和 description
```

### Task 2: 完成 `SKILL.md` 内容

**Files:**
- Modify: `~/.agents/skills/q-hunter-daily-ops/SKILL.md`

- [ ] **Step 1: 写入完整 Overview 和适用场景**

将 `SKILL.md` 的 Overview 与 When to Use 完整化，覆盖：

```markdown
## Overview

这个 skill 用于 q-hunter 在 ali 服务器上的日常巡检。它要求先运行采集脚本，再根据结构化 JSON 输出桥接状态、盘中模拟交易状态、数据源降级情况和磁盘空间结论。

## When to Use

- 需要确认 q_hunter 与 Windows 侧 gmtrade-bridge 是否连通
- 需要检查当日盘中模拟交易是否在持续执行
- 需要确认策略组选股、候选摘要与数据源是否处于已知降级或异常状态
- 需要检查服务器磁盘、镜像和 build cache 是否需要清理
```

- [ ] **Step 2: 写入巡检 Checklist**

Checklist 要求先跑脚本，再按固定板块整理结论：

```markdown
## Checklist

1. 运行 `python3 ~/.agents/skills/q-hunter-daily-ops/scripts/check_ali_daily_ops.py`
2. 检查 `bridge`、`paper_trading`、`strategy_group`、`market_universe`、`disk`
3. 先判断阻断性问题，再判断已知降级与性能风险
4. 最终按“总体结论 / bridge / 模拟盘 / 数据源与筛选 / 磁盘与清理建议”输出中文总结
```

- [ ] **Step 3: 写入风险判定规则**

在 `SKILL.md` 中固化关键规则：

```markdown
## Risk Rules

- `/health` 非 200，视为应用异常
- `/api/bridge/health` 非 200 或 `status != ok`，视为 bridge 链路异常
- 当前处于 09:30-15:00 且调度状态不是 `intraday_active`，视为盘中风险
- `last_intraday_tick_at` 滞后超过 `max(180 秒, 3 × interval_seconds)`，视为盘中心跳风险
- `candidate-summary` 全量接口耗时超过 20 秒，视为性能风险
- `itick=unavailable` 仅记录为已知降级，不作为主链路阻断
- 根分区使用率 >= 80% 或 Docker build cache >= 5GB，需要给出清理建议
```

- [ ] **Step 4: 写入最终输出模板**

```markdown
## Output Format

- 总体结论：一句话说明是否可运行，以及最重要风险
- Bridge 状态：应用、bridge、终端或账户摘要是否正常
- 模拟盘与盘中执行：活跃会话、最近成交、持仓、未终态订单
- 数据源与筛选：候选摘要、预筛状态、数据源降级、慢接口
- 磁盘与清理建议：根分区使用率、Docker 镜像与 build cache 回收建议
```

### Task 3: 实现远端采集脚本

**Files:**
- Modify: `~/.agents/skills/q-hunter-daily-ops/scripts/check_ali_daily_ops.py`

- [ ] **Step 1: 写脚本入口与参数解析**

在脚本中实现参数：

```python
#!/usr/bin/env python3

from __future__ import annotations

import argparse


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="检查 q-hunter ali 日常运维状态")
    parser.add_argument("--timeout", type=int, default=12, help="远端 HTTP 超时秒数")
    parser.add_argument("--session-id", type=int, default=None, help="指定检查的模拟盘会话 ID")
    return parser.parse_args()
```

- [ ] **Step 2: 写 SSH 执行与远端 Python 运行封装**

实现一个统一 SSH 调用函数，将远端 Python 脚本通过标准输入传给 `ssh ali 'python3 -'`：

```python
import subprocess


def run_remote_python(script: str) -> str:
    proc = subprocess.run(
        ["ssh", "ali", "python3", "-"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "远端执行失败")
    return proc.stdout
```

- [ ] **Step 3: 写远端采集逻辑**

远端脚本至少采集这些内容：

```python
docker ps
GET /health
GET /api/system/config
GET /api/bridge/health
GET /api/paper-trading/intraday/runtime
GET /api/paper-trading/sessions
GET /api/strategy-groups/candidate-summary?group_ids=<group_id>
GET /api/strategy-groups/<group_id>/execution-candidates/preview?limit=10
GET /api/market-universe/base-snapshot
df -h
docker system df
docker ps -s
docker image ls
```

- [ ] **Step 4: 组装标准 JSON 输出**

将脚本最终输出组织为：

```python
{
    "collected_at": "...",
    "bridge": {...},
    "paper_trading": {...},
    "strategy_group": {...},
    "market_universe": {...},
    "disk": {...},
    "risks": [...],
    "suggestions": [...],
}
```

- [ ] **Step 5: 在脚本内计算风险与建议**

至少根据以下条件追加 `risks` / `suggestions`：

```text
1. app 或 bridge 健康失败
2. 无 active session
3. intraday tick 超时
4. pending_cancel / rejected 异常单存在
5. candidate-summary 慢于 20 秒
6. 根分区 >= 80%
7. Docker build cache >= 5GB
```

### Task 4: 本地自检与使用说明

**Files:**
- Modify: `~/.agents/skills/q-hunter-daily-ops/SKILL.md`
- Modify: `~/.agents/skills/q-hunter-daily-ops/scripts/check_ali_daily_ops.py`

- [ ] **Step 1: 检查 `SKILL.md` 是否低于 200 行且无占位符**

人工检查：无 `TODO`、`TBD`、空章节，且描述聚焦触发条件。

- [ ] **Step 2: 运行脚本并确认返回 JSON**

运行：

```bash
python3 ~/.agents/skills/q-hunter-daily-ops/scripts/check_ali_daily_ops.py
```

预期：标准输出为一个 JSON 对象，顶层包含 `bridge`、`paper_trading`、`disk`、`risks`、`suggestions`。

- [ ] **Step 3: 修正解析或输出格式问题**

如果输出不是合法 JSON，回到脚本中修正序列化和异常分支，确保失败场景也返回结构化结果或明确退出错误。

- [ ] **Step 4: 在 `SKILL.md` 中补充执行示例**

补充一段最小使用示例：

```markdown
### Run

```bash
python3 ~/.agents/skills/q-hunter-daily-ops/scripts/check_ali_daily_ops.py
```

先看 `risks` 和 `suggestions`，再根据 JSON 生成中文巡检结论。
```
