# THS / AkShare 增强数据接入 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将 THS / AkShare 的主营业务、板块语义、股东/高管行为、盈利预测按“真实启用优先、可验证因子补位”的原则接入 q-hunter，并完成 ali 部署与文档同步；全球资讯按既定范围明确跳过。

**Architecture:** 数据源能力统一收敛到 `AkshareProvider` 与 `EventDataProvider`；能进入现有启用链路的直接增强 `event_provider`、`paper_trading_service` 与现有策略上下文；不适合强行启用的部分沉淀为已注册、可计算但未启用的低频因子。部署后以 ali 服务正常启动、盘中模拟盘开启状态正常、文档与实现一致为交付标准。

**Tech Stack:** Python、FastAPI、SQLAlchemy、AkShare、现有 Paper Trading / Strategy Runtime 链路、SSH、deploy 脚本

---

### Task 1: 补齐 THS / AkShare provider 能力

**Files:**
- Modify: `app/services/data/akshare_provider.py`

- [x] **Step 1: 新增主营业务、THS 板块、股东/高管行为、盈利预测 provider 方法**

实现目标：

```text
1. get_stock_business_info(symbol)
2. get_ths_sector_members(...) / 或等价最小方法集合
3. get_management_change(symbol)
4. get_shareholder_change(symbol)
5. get_profit_forecast(symbol, indicator)
```

- [x] **Step 2: 统一返回 ProviderResult 并做最小字段规范化**

要求：

```text
- 成功态：status=OK，query_info 记录 symbol / trade_date / source
- 缺失态：status=MISSING_DATA，写 degrade_reason
- 错误态：不吞掉异常语义，要保留最小失败原因
```

- [x] **Step 3: 复用现有缓存模式，避免重复打外部接口**

要求：

```text
- 沿用 AkshareProvider 现有 _get_cache / _set_cache 模式
- 低频数据采用日级或更长 TTL
- 不引入新的缓存基础设施
```

### Task 2: 把主营业务、股东/高管行为、盈利预测事件接进事件流

**Files:**
- Modify: `app/services/data/event_provider.py`

- [x] **Step 1: 为单票事件抓取补入主营业务上下文与股东/高管行为事件**

实现目标：

```text
- fetch_events(symbol, trade_date)
  1. 保留现有公告抓取
  2. 补入主营业务摘要到 RawEventItem.extra
  3. 将 management/shareholder 变动转成 RawEventItem 并并入列表
```

- [x] **Step 2: 为单票事件抓取补入盈利预测事件**

实现目标：

```text
- fetch_events(symbol, trade_date)
  1. 调用 get_profit_forecast(symbol, indicator)
  2. 转成 symbol-scope RawEventItem
  3. 与公告/股东高管事件一起进入增量评分链路
```

- [x] **Step 3: 调整 score_events，使新增上下文真正参与评分输入**

要求：

```text
- 不能只把字段塞进 extra 却完全不消费
- 至少让主营业务上下文和新增事件文本进入现有关键词 / LLM 评分输入边界
- 保持冻结缓存机制不破坏
```

### Task 3: 用 THS 板块语义增强 sector_data 生成链路

**Files:**
- Modify: `app/services/paper_trading_service.py`
- Modify: `app/services/data/akshare_provider.py`

- [x] **Step 1: 引入 THS 板块映射查询并接到 _execute_daily_impl**

目标：

```text
- 在 need_sector=True 时优先构建更细粒度的 THS 板块映射
- 保留现有行业映射作为降级路径
```

- [x] **Step 2: 更新 _compute_sector_stats_simple 的输入与输出**

要求：

```text
- 仍输出 sector_breadth / leader / size / returns_sorted
- 补充 THS 板块名、板块类型、必要摘要信息
- 保持现有因子 compute_leader_strength / compute_sector_breadth 可消费
```

- [x] **Step 3: 核对 sector_leader_diffusion 真实消费的 detail 字段是否同步增强**

目标：

```text
- 不改策略语义
- 只增强其依赖的 sector_data 质量与可解释性
```

### Task 4: 新增但未启用的低频增强因子

**Files:**
- Modify: `app/domain/factors/event.py`
- Modify: `app/domain/factors/__init__.py`（如需要新增模块导入）
- Optionally Create: `app/domain/factors/ths_enrichment.py`

- [x] **Step 1: 新增可计算因子函数**

本轮目标：

```text
1. business_relevance
2. ths_sector_purity
3. holder_change_signal
4. earnings_expectation_delta
```

- [x] **Step 2: 完成注册并保证 compute_factor 可取到**

检查项：

```text
- 因子函数出现在 REGISTRY
- list_factor_names() 可见
- compute_factor(name, ctx) 不返回“未注册”
```

- [x] **Step 3: 不强行挂入已启用策略**

要求：

```text
- 若没有自然消费位，只保留为已注册可计算因子
- 不新增默认启用新策略
```

### Task 5: 代码级验证与伪接入审查

**Files:**
- Review: `app/services/data/akshare_provider.py`
- Review: `app/services/data/event_provider.py`
- Review: `app/services/paper_trading_service.py`
- Review: `app/domain/factors/*.py`

- [x] **Step 1: 核对真实调用链**

检查模板：

```text
provider 方法 -> service 调用点 -> context 写入点 -> factor/strategy 消费点
```

- [x] **Step 2: 跑 LSP 与必要命令确认代码可加载**

执行：

```bash
python -m compileall app
```

Expected: 无语法错误。

- [x] **Step 3: 对新增因子做最小可计算验证**

执行方式：

```text
在本地 Python 环境或现有服务上下文中调用 compute_factor，确认返回非“未注册”状态
```

### Task 6: 部署到 ali 并观察启动

**Files:**
- Use: `deploy_remote.sh`

- [x] **Step 1: 使用现有脚本部署到 ali**

Run:

```bash
bash deploy_remote.sh
```

Expected: 部署脚本完成，无显式失败。

- [x] **Step 2: 观察服务启动与健康状态**

Run:

```bash
ssh ali "docker logs --since 5m q_hunter_app"
ssh ali "curl -sf http://127.0.0.1:44000/health"
```

Expected: 服务正常启动，health 可返回成功。

- [x] **Step 3: 确认盘中模拟交易开启状态未异常**

执行方式：

```text
检查服务配置 / 健康接口 / 关键启动日志，确认盘中模拟交易相关调度未被禁用或异常报错
```

### Task 7: 更新相关文档

**Files:**
- Modify: `docs/datasource/data-source-registry.md`
- Modify: `docs/refactoring/architecture.md`
- Modify: 与 THS / AkShare 接入边界相关的其他文档

- [x] **Step 1: 更新数据源登记与真实启用边界**

要求：

```text
- 只写已验证的 provider / factor / strategy 链路
- 区分“真实启用”与“已接入未启用”
```

- [x] **Step 2: 更新架构文档中的调用链**

要求：

```text
- 标明 event_provider 与 paper_trading_service 的增强点
- 标明 THS 板块数据如何进入 sector_data
```

- [x] **Step 3: 更新数据质量与接入约束说明**

要求：

```text
- 写清 THS/AkShare 属低频增强源
- 不夸大为高频主行情源
```

### Task 8: 最终复核

**Files:**
- Review: 当前改动涉及全部文件

- [x] **Step 1: 逐项对照设计文档检查覆盖度**

检查项：

```text
1. 主营业务是否真实进入事件链路
2. THS 板块是否真实进入 sector_data 链路
3. 股东/高管行为与盈利预测是否真实进入 score_events
4. 盈利预测是否真实进入 symbol 级事件链，并完成因子注册与可计算
5. 文档是否与实际一致
```

- [x] **Step 2: 输出完成状态与未纳入项**

输出格式：

```text
完成：<真实生效项>
已接入未启用：<因子项>
跳过：<不适合或未证明生效的项>
```

## 实际交付结果

- 完成：主营业务上下文进入 `score_events()`；股东/高管变动与盈利预测进入 `build_symbol_event_view()`；THS 概念板块优先进入 `sector_data`。
- 已接入未启用：`business_relevance`、`ths_sector_purity`、`holder_change_signal`、`earnings_expectation_delta`。
- 跳过：全球资讯未纳入本轮接入范围，也未进入事件流。
- 部署验证：2026-04-16 已通过 `deploy_remote.sh` 发布到 ali；`/health` 返回 `{"status":"ok"}`；`docker logs --since 10m q_hunter_app` 显示启动完成；`/api/system/config` 返回 `paper_trading_intraday_enabled=true`、`paper_trading_intraday_runtime_enabled=true`。
