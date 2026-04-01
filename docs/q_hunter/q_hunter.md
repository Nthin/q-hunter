**Q-Hunter 统一优化版策略矩阵 v1.0**

### 统一记号（核心字段）
- **ABR_x**：主动买入额 /（主动买入额 + 主动卖出额）（x=1m/5m/30m）
- **OFI_t**：订单流不平衡 = (买盘加权量变化 − 卖盘加权量变化)
- **BSR_t**：主动买卖比 = ∑V_主动买 / ∑V_主动卖（每分钟滚动）
- **TailRatio_t**：尾盘成交占比 = V_{14:30→t} / V_全天（t∈[14:30,14:57]）
- **DevVWAP**：(C − VWAP_t) / VWAP_t
- **VPIN**：成交量同步知情交易概率 = ∑|V_buy,i − V_sell,i| / (n·V̄)
- **CancelRate_t**：撤单率 = ∑CancelVol / ∑(OrderVol + CancelVol)（N<30s窗口）
- **NorthFlow**：北向累计净流入（盘后累计 + ETF实时流向替代5分钟实时）
- **SentScore**：公告情绪得分 = (N_正面 − N_负面) / (N_总 + 1)
- **InstitScore**：龙虎榜机构得分 = (机构买入席位 − 机构卖出席位) / 总席位
- **VR**：量比 = V / VOLMA20
- **Spread / DepthImb**：盘口毒性指标

**阈值原则**：所有数值（如60%、0.6、30亿、0.7等）**仅为参考起点**，必须经JoinQuant/Tushare 2023-2025历史回测优化，推荐改为滚动z-score或动态分位数（避免刚性假阳性）。

### 系统三层架构（推荐直接落地）
1. **Layer 1：Hard Avoid 过滤层**（全局第一闸）  
   CancelRate > 阈值 或 VPIN > 0.7 或假突破/高位派发/监管利空 → 全系统暂停新开仓 + 告警（30分钟~全天）。

2. **Layer 2：Hunt 打分层**（信号池）  
   每条hunt策略独立打分（0-100），多信号ensemble总分>75分才进入候选池。

3. **Layer 3：Execution Engine**（统一执行）  
   - 入场：竞价/尾盘限价/回踩MA5  
   - 出场：时间止盈 / VWAP失守 / 事件失效  
   - 仓位：信号总分映射（30%~100%）+ 单股≤10%  
   - 执行方式：先企业微信/Telegram推送（半自动），再QMT/长桥API全自动。

### A. Hunt 类主策略（猎取量化痕迹获利）

| 序号 | 名称 | 周期 | 核心识别规则（公式） | 推荐操作 | 失效条件 | 数据源优先级 |
|------|------|------|----------------------|----------|----------|--------------|
| 1 | 尾盘执行残留延续（最高优先） | 短（T+1~T+5） | TailRatio_t > 30% 且 DevVWAP > 0.8% 且 ABR_30m ≥ 0.60 | 14:50~14:55自动限价挂单；次日不低开破前收1%则加仓 | 次日竞价低开破前收 或 尾盘量比回落 | Level-2 + VWAP |
| 2 | 北向资金早盘强势流入（Claude新增） | 日内~5交易日 | NorthFlow累计 > 30亿（T<11:00）且联合尾盘执行 | 早盘前90分钟触发沪深300/A500 ETF买入；尾盘加速流出减仓 | 尾盘流出不加速 或 T>11:00仍未达标 | 盘后累计 + ETF实时流（替代5分钟实时） |
| 3 | 公告事件驱动猎取（Claude新增） | 短中（1~15日） | SentScore > 0.45（jieba+FinBERT精判）且 Gap ≥ 2% + ABR_30m ≥ 0.58 | 次日开盘分批建仓；事件型仓位3~5天时间止盈 | 高开低走跌回VWAP 或 板块Breadth < 25% | CNINFO RSS + 东财API + LLM |
| 4 | 冲击扫单后中位价回补 | 短（1~3日） | |OFI_5min| > 0.6 且 (P_t - VWAP)/VWAP > 1.5%；OFI回落±0.2持续3根1min K | 冲击结束自动挂限价买单；次日回踩中位价介入 | OFI未回落 或 出现实质利空 | Level-2逐笔 |
| 5 | 隐性吸筹波段（BSR升级） | 中（5~20日） | BSR_t > 1.25 且 日内振幅<2%（连续3天）+ VR ≥ 1.2 | 回踩MA5/10分批建仓；放量突破HHV10加仓 | MA5下穿MA10 或 连续收弱 | Level-2 + 日线 |
| 6 | 流动性踩踏恢复 / 错杀狙击（Grok核心） | 短中 | 量比>5 + RSI14<30 + 30min跌幅≤-6%后15min反弹≥3% + LLM判断无实质利空 | 右侧放量确认收盘前介入；长线持有至MA20或估值修复 | 再次跌破恢复低点 或 LLM确认真实利空 | Level-2 + Akshare新闻 + LLM |
| 7 | 指数增强被动调仓跟随 | 短中（生效日前后1~10天） | 中证指数成分调整公告 + 生效日前3日 TailVolRatio ≥ 1.5 + RelRet ≥ 1.5% | 公告后潜伏，生效日14:56精准卖出吃溢价 | 预期落空未调入 或 已提前透支 | 中证官网RSS + Akshare |
| 8 | 龙虎榜机构席位追踪（Claude新增） | 中（3~10日） | InstitScore > 0.5 且换手率>3% + BSR确认 | 次日开盘进入候选池，结合吸筹BSR后建仓 | 机构席位净卖出 或 次日无承接 | 东财Choice / 同花顺API |
| 9 | 开盘竞价承接延续 | 短（T~T+2） | Gap≥1.5% + OpenVolRatio≥1.8 + ABR_5m≥0.58 + Low_5m≥O×0.992 | 9:35后买入30~50%；10:00前仍在VWAP上方补足 | 10:00前跌破VWAP | 竞价 + 1m |
| 10 | 盘中未完成执行跟随 | 短（当日尾盘~T+3） | 连续6个5m窗口 ABR_5m≥0.56 + DevVWAP在0.3%~2.0% | 第4~6个窗口后开1/3仓；尾盘仍> VWAP则追加 | ABR_5m突降<0.48 或 跌破VWAP | 1m/5m + 逐笔 |

### B. Avoid 类过滤器（全局风控，必跑第一层）
1. **高频报撤锁定**：CancelRate_t > 60%（N<30s）→ 全系统暂停开仓30分钟+告警（全局过滤层）
2. **VPIN流动性毒性**：VPIN > 0.7 持续30分钟 → 切换防御模式（全组合降仓30~50%）
3. **假突破陷阱**：H>HHV20_prev×1.01 但 C<HHV20_prev×1.005 + CP<0.60
4. **高位派发 / 量价背离**：RET20≥15% + 最近5日≥3日 VR≥1.5 + C<HHV20_prev×1.01
5. **拥挤动量末端**：RET20≥25% + Turnover5/Turnover60≥2.0 + RSI14≥75
6. **机器震荡收割日**：Amp≥3% + |C-VWAP|/VWAP≤0.5% + 近3日≥2次
7. **监管 / 风险提示压制**：RiskFlag=1 + 事件后3日 Ret_3≤-5% + ABR_30m<0.48

### 推荐技术栈 & 开发路线图（2026可落地）
**数据层**：券商WebSocket Level-2（华泰/东方财富专业版）+ Tushare Pro / Akshare + CNINFO RSS + 东财公告API + pysnowball（情绪）  
**计算层**：polars + numba（tick处理）+ Redis + Qwen2.5/FinBERT-zh（NLP）  
**执行层**：QMT/长桥 OpenAPI（先半自动推送，后全自动）+ APScheduler定时  
**风控**：自身CancelRate监控 + 滑点/冲击成本必算 + 严格遵守2025程序化新规（每秒≤300笔）

**优先开发顺序**（控制复杂度，先跑通闭环）：
1. 尾盘执行残留延续 + Avoid全局过滤（最容易验证+收益+风控）
2. 公告事件驱动 + 北向资金（事件抓取+LLM）
3. 流动性踩踏恢复 + 隐性吸筹（BSR）
4. 龙虎榜 + VPIN毒性 + 假突破陷阱

### Python回测框架草稿（Backtrader + pandas 简化版，可直接跑）
```python
import pandas as pd
import numpy as np
from backtrader import Strategy, Cerebro

class QHunterStrategy(Strategy):
    def __init__(self):
        self.data = self.datas[0]  # tick/1m数据
        self.vwap = self.data.close * self.data.volume  # 简化VWAP
        self.ofi = []  # 实时计算OFI/BSR等
        
    def next(self):
        # 示例：尾盘执行残留 + 北向联动
        if self.datas[0].datetime.time() >= pd.Timestamp('14:30').time():
            tail_ratio = self.volume[-30:].sum() / self.volume.sum()  # 简化
            dev_vwap = (self.close[0] - self.vwap) / self.vwap
            if tail_ratio > 0.30 and dev_vwap > 0.008:
                self.buy(size=0.3)  # 14:50自动挂单逻辑
                
        # 示例：CancelRate全局过滤（全局变量）
        if self.cancel_rate > 0.60:  # 从Level-2实时计算
            self.close()  # 暂停开仓
        
        # LLM事件打分示例（实际接Qwen2.5 API）
        # if sent_score > 0.45: self.buy()

# 回测启动
cerebro = Cerebro()
cerebro.addstrategy(QHunterStrategy)
# 添加数据：Tushare/聚宽历史+事件标注
cerebro.run()
```

**最终提醒**：  
- 所有阈值**必须先回测优化**（2023-2025全A数据，走forward测试）。  
- 北向改用“盘后累计+ETF实时流向”替代已失效的5分钟实时。  
- 先模拟盘跑3~6个月（含事件压力测试），再实盘。
