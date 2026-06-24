> ⚠️ **非权威 PRD 灵感稿 / Claude / 2026-04**
>
> 本 md 是 Claude 对"9 个 PRD 概念的公式升级（OFI / BSR / VPIN）+ 3 个代码专属新增类别（北向 / 公告 / 龙虎榜）"的研究稿，*
*不是运行架构 contract**。
> 运行架构权威视图：`docs/common/architecture.md`。
> PRD 概念 → registry code → 实现状态统一对照：[`docs/q_hunter/README.md`](./README.md) 表 1。
>
> 速览：本 md 的 #1 CancelRate / #9 VPIN 依赖 L2 逐笔委托流，A 股免费源不提供，🚫 不会实现；#2 OFI / #10 北向 / #11 公告 /
> #12 龙虎榜，公告与龙虎榜 ✅ 已实现（registry code: `announcement_event` / `dragon_tiger`），北向 ⚠️ 已实现但数据源长期 stale
> 降级 EXPERIMENTAL（`northbound_flow`），OFI ❌ 未实现（`impact_sweep_recovery` 占位）。

### 1 · 高频报撤 / 盘口闪烁（avoid）→ 升级最大

之前靠肉眼观察，现在可以用 Level-2 逐笔委托数据精确计算 **撤单率
**： [cloud.tencent](https://cloud.tencent.com/developer/article/2643720?policyId=1004)

\[
\text{CancelRate}_{t} = \frac{\sum_{\tau=t-N}^{t} \text{CancelVol}_\tau}{\sum_{\tau=t-N}^{t} (\text{OrderVol}_\tau +
\text{CancelVol}_\tau)}
\]

当 \(\text{CancelRate} > 60\%\) 且窗口 \(N < 30\text{s}\) → 触发禁入锁定（推送告警或冻结自动下单模块 30
分钟） [cloud.tencent](https://cloud.tencent.com/developer/article/2643720?policyId=1004)

**新增联动**：可将此信号接入其他 8 个模块作为全局过滤层——任何策略在 `CancelRate > 60%` 期间自动暂停开仓。

***

### 2 · 冲击扫单后回补（income）→ 公式升级

可实时计算 **订单流不平衡 OFI**（Order Flow
Imbalance）： [cloud.tencent](https://cloud.tencent.com/developer/article/2643720?policyId=1004)

\[
\text{OFI}_t = \frac{V_{\text{buy},t} - V_{\text{sell},t}}{V_{\text{buy},t} + V_{\text{sell},t}}
\]

\[
\text{冲击确认} = |\text{OFI}_{5\text{min}}| > 0.6 \quad \text{且} \quad \frac{P_t - \text{VWAP}_t}{\text{VWAP}_t} >
1.5\%
\]

冲击结束判定：`OFI` 回落至 `±0.2` 区间内持续 3 根 1min K 线 →
自动挂限价买单 [cnblogs](https://www.cnblogs.com/itHub/p/18783950)

***

### 3 · 算法尾盘执行节奏（income）→ 实时化

之前需要人守到 14:30，现在可以全自动。实时计算 **尾盘成交占比**：

\[
\text{TailRatio}_t = \frac{V_{14:30 \to t}}{V_{\text{全天累计}}} \quad (t \in [14:30, 14:57])
\]

配合实时 VWAP 偏离监控，当三条件同时触发时（尾盘量比 >30%、P>VWAP、回撤<1%）→ 系统自动在 14:50~14:55
挂单，无需人工干预 [cnblogs](https://www.cnblogs.com/itHub/p/18783950)

***

### 4 · 动量因子拥挤跟随（income）→ 因子实时化

可接入聚宽/掘金因子库，实时更新 **全市场动量因子暴露度
**： [blog.csdn](https://blog.csdn.net/hiwangwenbing/article/details/154988482)

\[
\text{FactorCrowding}_{sector} = \frac{\text{同向涨跌股数}}{N_{sector}} \quad \text{每 5 分钟刷新}
\]

超过阈值 80% 时自动发送减仓信号，不再需要人工"
周复盘" [blog.csdn](https://blog.csdn.net/hiwangwenbing/article/details/154988482)

***

### 5 · 隐性吸筹/派发（income）→ 增加 Level-2 精度

升级为基于逐笔成交的 **主动买卖比（Buy-Sell Ratio）** 计算：

\[
\text{BSR}_{t} = \frac{\sum V_{\text{主动买}}}{\sum V_{\text{主动卖}}} \quad \text{（每分钟滚动）}
\]

吸筹特征升级为：`BSR > 1.3` 且 `日内振幅 < 2%` 连续 3 天 →
更精确，减少误判 [cloud.tencent](https://cloud.tencent.com/developer/article/2643720?policyId=1004)

***

### 6 · 风控踩踏/流动性黑洞（income）→ 增加新闻联动

升级最大亮点：**抓取实时新闻判断是否为基本面利空**，区分"量化踩踏"与"
真实利空"： [blog.csdn](https://blog.csdn.net/qq_64978731/article/details/149175315)

```
事件判断流程：
触发跌停 → 抓取东财/同花顺公告/新闻
  → NLP情感分析：负面关键词（"业绩暴雷/违规/ST"）→ 放弃买入
  → 无实质性利空 → 监测封板松动 → 触发买入信号
```

***

### 7 · 指数增强被动调仓（income）→ 完全自动化

自动抓取中证指数公司公告（`http://www.csindex.com.cn`），解析成分股调整列表，自动建仓 。生效日当天在 14:56 通过券商 API
精准触发卖出，整个流程无需人工介入。 [blog.csdn](https://blog.csdn.net/hiwangwenbing/article/details/154988482)

***

### 8 · 统计套利迟钝（income）→ 实时 Z-score 监控

Spread 计算升级为 **实时 tick 级**，不再是日K数据，Z-score 计算窗口可缩短至 5~15 天滚动，捕捉更快的价差扩张机会。

***

### 9 · 高拥挤风格（avoid）→ 接入 VPIN

升级为标准的 **VPIN（成交量同步知情交易概率）**
代理指标： [ppl-ai-file-upload.s3.amazonaws](https://ppl-ai-file-upload.s3.amazonaws.com/web/direct-files/attachments/103935732/cb96b92a-6a39-45a9-8452-7d20e404c291/quan_afterhand-gpt.md)

\[
\text{VPIN} = \frac{\sum_{i=1}^{n} |V_{\text{buy},i} - V_{\text{sell},i}}{n \cdot \bar{V}}
\]

VPIN > 0.7 持续 30 分钟 → 流动性毒性告警，全组合切换防御模式

***

## 新增解锁类别（代码专属）

***

### 10 · 北向资金实时追踪（income）

**类别：** income｜**周期：** 中（日内~5交易日）

**说明：**
北向资金（沪深港通）具有显著的趋势跟随特性，且其日内流向数据是少数可实时公开获取的机构行为信号之一 [blog.csdn](https://blog.csdn.net/hiwangwenbing/article/details/154988482)

**数据源：** 上交所/深交所沪深港通每 5 分钟公布净买入额，可直接抓取

**识别公式：**
\[
\text{NorthFlow}_{累计} = \sum_{t=9:30}^{T} \Delta F_t
\]
\[
\text{信号触发} = \text{NorthFlow}_{累计} > 30\text{亿} \quad \text{且} \quad T < 11:00 \text{（早盘大幅流入）}
\]

**推荐操作：**

- 早盘前 90 分钟净流入超 30 亿 → 自动触发大盘 ETF（沪深 300/中证 A500）买入信号
- 尾盘 14:00 后净流出加速（每 5 分钟流出 >5 亿）→ 当日触发减仓信号
- 与类别 3（尾盘执行节奏）联合使用效果最佳

***

### 11 · 公告事件驱动（income）

**类别：** income｜**周期：** 中（公告后 1~15 交易日）

**说明：** 量化 NLP 模型处理公告有固定的"反应时间窗口"
，在窗口前提前获取解析结果可抢占入场优势 [blog.csdn](https://blog.csdn.net/qq_64978731/article/details/149175315)

**技术实现：**

```
数据源：
  - 巨潮资讯网 (cninfo.com.cn) 公告 RSS
  - 上交所/深交所公告接口
  - 东方财富公告推送 API

处理流程：
  公告到达 → jieba分词 → 关键词命中表
    正面词：["超预期", "大幅增长", "定增", "回购", "高送转"]
    负面词：["亏损", "违规", "ST", "立案调查", "大股东减持"]
  → 情绪得分 > 阈值 → 生成买/卖信号
```

**识别公式（情绪得分）：**
\[
\text{SentScore} = \frac{N_{\text{正面词}} - N_{\text{负面词}}}{N_{\text{正面词}} + N_{\text{负面词}} + 1}
\]

SentScore > 0.4 → 次日开盘分批建仓；SentScore < -0.4 →
已持仓则触发止损检查 [blog.csdn](https://blog.csdn.net/qq_64978731/article/details/149175315)

***

### 12 · 龙虎榜机构席位追踪（income）

**类别：** income｜**周期：** 中（3~10 交易日）

**说明：** 龙虎榜数据（每日 18:00 后公布）包含机构席位净买入，是量化机构"暴露行踪"的少数公开渠道，具有显著的 3~5
日超额收益效应 [blog.csdn](https://blog.csdn.net/hiwangwenbing/article/details/154988482)

**数据源：** 东方财富 Choice API / 同花顺龙虎榜接口（每日定时抓取）

**识别公式：**
\[
\text{InstitScore} = \frac{N_{\text{机构席位买入}} - N_{\text{机构席位卖出}}}{N_{\text{总席位}}}
\]

InstitScore > 0.5 且当日换手率 > 3% → 次日开盘进入候选池，结合类别 5（吸筹确认）后建仓

***

## 推荐技术栈

```
数据层
├── Level-2 实时数据：iTick（免费）/ 掘金 MyQuant / Infoway.io
├── 历史回测数据：聚宽 JoinQuant / Tushare Pro
├── 公告/新闻抓取：cninfo.com.cn RSS + 东方财富公告API
├── 北向资金：上交所/深交所 沪深港通实时数据
└── 情绪数据：雪球热帖 / 东财股吧（requests + BeautifulSoup）

计算层
├── 实时指标引擎：Python + pandas / polars（tick数据处理）
├── 信号计算：numpy向量化 OFI、VPIN、BSR、Z-score
└── NLP 情感分析：jieba分词 + 预训练金融情感模型（FinBERT-zh）

执行层
├── 信号推送：企业微信/Telegram Bot（半自动）
└── 自动下单：长桥 OpenAPI / 富途 OpenAPI / QMT（全自动，需券商开通）
```

***
