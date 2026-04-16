# Xueqiu Datasource API Validation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 梳理 `docs/datasource/xueqiu2s/` 中的雪球非官方公开 API 使用方式，并在 `ssh ali` 环境完成可用性实测，最终输出一份与 `docs/datasource/eastmoney-datasource-api.md` 风格一致的说明文档。

**Architecture:** 先从现有资料中提炼候选接口、访问前置条件与验证方法，再在 ali 服务器按接口逐条复测成功/失败模式，最后按“总览 → 可用接口 → 不可用/受限接口 → 接入建议”的固定结构整理结果。文档只记录真实实测结论，不扩写未验证能力。

**Tech Stack:** Markdown、Python 脚本、SSH、curl / Python requests、现有 xueqiu2s PoC 资料

---

### Task 1: 梳理现有雪球资料

**Files:**
- Read: `docs/datasource/xueqiu2s/README.md`
- Read: `docs/datasource/xueqiu2s/docs/api_inventory.md`
- Read: `docs/datasource/xueqiu2s/md5__1038_原理与会话预热说明.md`
- Read: `docs/datasource/xueqiu2s/xueqiu_md5_flow.py`

- [ ] **Step 1: 提炼候选接口清单与访问条件**

记录以下信息：

```text
1. 已有候选接口列表（fundx / quote / kline / hot_stock / screener / search）
2. 每个接口的用途、域名、关键参数
3. 公共访问前置条件：/hq 预热、匿名 cookie、是否可能需要 md5__1038
4. 成功判定：HTTP 200 + JSON + error_code 不存在或为成功态
```

- [ ] **Step 2: 固化待复测清单**

按下面模板列出待测项：

```text
- statuses/fundx/public/list.json
- v5/stock/quote.json
- v5/stock/chart/kline.json
- v5/stock/hot_stock/list.json
- v5/stock/screener/quote/list.json
- query/v1/search/status.json
```

### Task 2: 在 ali 环境逐条验证接口

**Files:**
- Use: `docs/datasource/xueqiu2s/xueqiu_md5_flow.py`
- Use: `docs/datasource/xueqiu2s/xueqiup.txt`
- Capture output into working notes before写正式文档

- [ ] **Step 1: 进入 ali 环境并确认运行位置**

Run:

```bash
ssh ali
pwd
python3 --version
node --version
```

Expected: 可以登录 ali，且具备 Python/Node 运行条件。

- [ ] **Step 2: 对每个候选接口执行一次真实探测**

每个接口都执行：

```bash
python3 docs/datasource/xueqiu2s/xueqiu_md5_flow.py
```

执行前把对应 URL 写入 `docs/datasource/xueqiu2s/xueqiup.txt` 第一行，记录：

```text
- 是否仅 /hq 预热即可成功
- unsigned 是否直接成功
- 是否触发 challenge HTML
- 是否需要 signer / md5__1038
- 最终是否返回真实业务 JSON
```

- [ ] **Step 3: 对失败接口补充失败模式记录**

记录模板：

```text
- HTTP 状态码
- Content-Type
- 返回前缀或 error_code
- 是否稳定复现
```

### Task 3: 产出雪球数据源说明文档

**Files:**
- Reference: `docs/datasource/eastmoney-datasource-api.md`
- Create or Modify: `docs/datasource/xueqiu-datasource-api.md`

- [ ] **Step 1: 按固定结构起草文档**

结构如下：

```markdown
# 雪球非官方 API 实测文档（ali 环境）

> 更新时间：YYYY-MM-DD
> 测试位置：ali 环境
> 测试方式：服务端直连 / 脚本验证
> 推荐请求头：User-Agent / Referer

## 1. 实测结论总览
### 1.1 可用接口
### 1.2 受限 / 不建议接入接口
### 1.3 总体判断

## 2. 可用接口说明
## 3. 受限接口说明
## 4. 对 q_hunter 的接入建议
## 5. 注意事项
```

- [ ] **Step 2: 每条接口只写真实实测结论**

每条接口至少写：

```text
- 请求地址
- 主要参数
- 实测可用条件
- 返回样例或关键字段
- 接入建议（辅助因子 / 不建议主链路使用）
```

### Task 4: 自检与收尾

**Files:**
- Review: `docs/datasource/xueqiu-datasource-api.md`

- [ ] **Step 1: 对照原始资料与实测结果自检**

检查项：

```text
1. 是否只写了已验证接口
2. 是否区分“可用”“受限”“失败”
3. 是否写清 /hq 预热 与 md5__1038 的边界
4. 是否给出 q_hunter 的接入建议与不建议事项
```

- [ ] **Step 2: 完成后汇报文档路径与核心结论**

输出格式：

```text
文档已更新：docs/datasource/xueqiu-datasource-api.md
核心结论：<2~4 条>
```
