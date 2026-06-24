> ⚠️ **非权威 PRD 灵感稿 / Grok / 2026-04**
>
> 本 md 是 Grok 对"6 大类策略 + LLM / 外部事件抓取增强 + 2025 程序化新规合规边界"的研究稿，**不是运行架构 contract**。
> 运行架构权威视图：`docs/common/architecture.md`。
> PRD 概念 → registry code → 实现状态统一对照：[`docs/q_hunter/README.md`](./README.md) 表 1。
>
> 速览：本 md 核心思路（"时间 + 基本面 + 事件早一步"）已在 `announcement_event` / `regulatory_risk_suppression` 策略 +
`event_provider` + LLM 评分链路落地；#1 流动性踩踏恢复 / #2 尾盘刚性执行（income 部分）完整落地为
`tail_execution_continuation` + `liquidity_crash_recovery`（后者占位）；#4 冲击扫单 = ❌ 未实现（依赖 L2 OFI）；#6
> 统计套利迟钝 = 🚫 不会单独实现（未纳入 Phase 1~2 路线图）。

### 1. 名称：极端流动性冲击与风控踩踏/止损猎杀错杀类

**类别**：income（主）+ avoid（短期追高）  
**周期**：中长线（数周至数月）  
**说明**：量化集体抛售+止损猎杀制造错杀。  
**手动版**：（同前版，略）  
**编程增强版（实时数据）**：WebSocket实时量比>5 + RSI<30 + 封单吃单速度监测 → 微信/Telegram推送。  
**外部事件抓取增强版（2026新增）**：

```python
# 每日抓取 + LLM分析
import akshare as ak
import requests
from openai import OpenAI  # 或本地LLM

news = ak.stock_info_global_em()  # 或东方财富新闻API
policy = requests.get("https://www.csrc.gov.cn/csrc/c101954/c7480579/content.shtml").text  # 证监会公告
announce = ak.stock_gdfx_free_holding()  # 基金减持公告

prompt = f"分析以下新闻是否触发量化踩踏/错杀：{news+policy}。输出：概率0-100%、利好/利空、关联个股"
llm_score = client.chat.completions.create(...).choices[0].message.content
if "踩踏" in llm_score and score > 70:
    trigger_buy("错杀买入信号")
```

**执行**：事件分>80分 + 实时量比>5 → 自动市价单买入，长线持有至估值目标。

### 2. 名称：机器T+0尾盘刚性执行/日内震荡收割类

**类别**：income  
**周期**：短中线（日内辅助至5个交易日）  
**说明**：尾盘平仓制造压差。  
**手动版** / **编程增强版**：（同前版）  
**外部事件抓取增强版**：抓取当日“量化T+0”相关雪球热帖/融资余额突变，LLM判断是否为伪T+0震荡 → 若“收割信号”则自动尾盘狙击或锁仓提醒。

### 3. 名称：指数增强基金定期被动调仓/期指交割日打压类

**类别**：income  
**周期**：短中线（1–3周）  
**说明**：成分股调整+交割日周期性打压。  
**手动版** / **编程增强版**：（同前版）  
**外部事件抓取增强版**：

```python
# 自动订阅公告
df = ak.stock_index_component(index_code="000300")  # 中证指数成分
announce = ak.stock_announcement()  # 巨潮/东方财富公告爬虫
if "成分股调整" in announce or "交割日" in policy:
    llm = "判断本次调仓是利好还是打压？关联个股权重变化"
    if "被动买入" in llm_score:
        auto_build_position()  # 提前建仓
```

**执行**：公告+交割日事件打分>85 → 自动建仓/尾盘派发/交割日前减仓。

### 4. 名称：短时冲击扫单与突破陷阱后回补类

**类别**：income  
**周期**：短中线（1–3个交易日）  
**说明**：冲击+假突破。  
**手动版** / **编程增强版**：（同前版）  
**外部事件抓取增强版**：结合当日“利好消息”或“研报”抓取（Akshare新闻+LLM），过滤真/假突破 → 事件为“非实质利好”时才做回补信号。

### 5. 名称：隐性吸筹/派发波段型

**类别**：income  
**周期**：中线（5–20个交易日）  
**说明**：中频分批执行。  
**手动版** / **编程增强版**：（同前版）  
**外部事件抓取增强版**：实时抓取东财人气榜/融资余额 + 雪球情绪API，LLM计算“吸筹情绪分” → 情绪低+量比1.5–3时自动分批建仓。

### 6. 名称：统计套利迟钝+动量拥挤/情绪动量+前置抢单风格反转类

**类别**：income（长线）+ avoid（高拥挤期）  
**周期**：中长线（1–12个月）  
**说明**：价差+拥挤+情绪+FOMO。  
**手动版** / **编程增强版**：（同前版）  
**外部事件抓取增强版**：  
抓取“量化拥挤报告”/政策利好 + 雪球/微信情绪 + 融资余额新高 → LLM输出“风格反转概率”，概率>75%时自动切换至大市值/ETF或触发长线底仓。

### 完整系统架构建议（2026年最新可落地方案）

**数据源多源融合**（实时+事件）：

- **实时交易**：券商WebSocket（华泰/东方财富/同花顺 Level-2 + 逐笔成交） + Tushare Pro / Akshare（500ms级）
- **外部事件**：
    - 公告/指数：巨潮资讯爬虫 + Akshare.stock_announcement + 中证官网RSS
    - 新闻/政策：东方财富/同花顺API + 证监会官网 + requests + BeautifulSoup
    - 情绪/社交：pysnowball（雪球API） + 东财人气榜 + LLM情感分析
    - 基金持仓/融资：Tushare fund holdings + 融资融券余额API
- **LLM智能层**：本地Qwen2.5 / 通义千问 / OpenAI API，对抓取文本自动打分（利好/踩踏/反转概率）

**技术栈**（全Python）：

- 实时流：asyncio + websocket-client + pandas + ta-lib（实时VWAP/RSI）
- 事件抓取：requests + BeautifulSoup + Selenium（防反爬） + APScheduler（每日9:00/14:30定时）
- 信号引擎：Redis缓存 + LLM融合打分
- 执行：券商Python SDK（华泰涨乐/东方财富OpenAPI）半自动/全自动下单
- 警报：WeChaty / Telegram Bot + 钉钉
- 回测/风控：Backtrader + 实时VPIN毒性监控 + 单股≤10%、总仓遇事件风险自动降仓

**合规与风控**：

- 严格遵守2024-2025程序化交易新规（避免高频报撤>300笔/秒）
- 所有爬虫加User-Agent + 随机延时 + 仅抓取公开信息
- 先模拟盘跑3个月（实时+历史事件回测），再实盘
- 核心护城河：**时间+基本面+事件早一步**，系统可24h监控，人工仅需确认高分信号
