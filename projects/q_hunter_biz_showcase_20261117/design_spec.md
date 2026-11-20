<!-- ppt-master-schema: design-spec/v1 -->
# q_hunter_biz_showcase_20261117 - Design Spec

## I. Project Information

| Item | Value |
| --- | --- |
| Project Name | q_hunter_biz_showcase_20261117 |
| Canvas Format | PPT 16:9 (1280 × 720) |
| Page Count | 12 |
| Primary Language | zh-CN |
| Target Audience | 有 A 股实战炒股经验但无编程开发背景的个人投资者、策略跟单订阅者与投资合伙人；熟悉竞价、龙虎榜、主力吸筹、量价背离、回撤止盈等交易概念，关心“怎么抓机会、怎么防收割、怎么控仓落袋”，不关心底层代码与数据源技术细节。 |
| Communication Intent | 先剖析当前 A 股量化资金主导下主观交易者“易被假突破与震荡收割、难盯全市场机会、盈利易坐过山车回吐”的核心痛点，再系统展示 Q-Hunter“先排雷（Avoid）再猎机（Hunt）、三档风格组合编排、盘中+盘后全天候纪律执行、浮盈落袋（Profit Sweep）锁利、手机实时跟单推送与多维收益归因”的完整业务能力，说服受众使用工作台或订阅跟单。 |
| Desired Audience Outcome | 受众清晰理解 Q-Hunter 如何将 17 个实战策略转化为“防收割护盾 + 猎机雷达 + 纪律执行官 + 利润保险箱”，看懂激进/均衡/保守三套策略组的适配场景，认可其相比人工盯盘的广度与纪律优势。 |
| Core Message / Ask / Action | 在量化机器主导边际定价的 A 股市场，Q-Hunter 以“先风控排雷、再共振猎机、严控仓位执行、高水位浮盈落袋”的四步闭环，帮实战股民把交易经验升级为全天候、零情绪的体系化战力。 |
| Delivery Context | 主要为面向资深股民、投资搭档与跟单订阅者的业务能力宣讲（15-20 分钟主讲演示）；次要为发给投资圈或潜在跟单用户的桌面独立阅读材料。 |
| Artifact Afterlife | 作为 Q-Hunter 对外展示业务策略与实战能力的标准宣传材料及跟单订阅者导览手册。 |
| Reading Mode | balanced |
| Content Strategy | 完全聚焦 A 股实战交易场景、策略博弈逻辑、组合风控与账户利润管理能力，剥离所有软件开发、数据库、网络桥接与数据源运维细节。 |
| Design Style | institutional-alpha（机构投研与专业纪实） |
| AI Image Acquisition Path | not applicable |
| Generation Mode | continuous |
| Spec Refinement | disabled |
| Speaker Notes | enabled — final Stage-2 proactive policy |
| Custom Animations | disabled — final Stage-2 proactive policy |
| Narration Audio | disabled — final Stage-2 proactive policy |
| Created Date | 2026-11-17 |

## II. Canvas Specification

| Property | Value |
| --- | --- |
| Format | PPT 16:9 |
| Dimensions | 1280 × 720 |
| viewBox | `0 0 1280 720` |
| Margins | Left/Right 60px, Top 48px, Bottom 44px |
| Content Area | `x=60..1220, y=48..676` (1160 × 628) |

## III. Visual Theme

### Theme Style

- **Mode**: custom
- **Mode References**: pyramid, narrative
- **Mode Behavior**: 开篇（P01-P03）以 narrative 叙事弧线切入 A 股量化主导格局与散户三大痛点，制造认知转折并引出四步破局闭环；主体章节（P04-P12）采用 pyramid 结论先行结构，每页标题均为明确判断句，下设结构化证据矩阵、对比维度或执行机制，并在页底收束为一条可落地的实战操盘结论。
- **Visual style**: custom
- **Visual Style References**: swiss-minimal, editorial, data-journalism
- **Visual Style Behavior**: 以 swiss-minimal 的严谨多列栅格与清晰留白为骨架，融合 editorial 的眉题（Kicker）、细分割线与重点引述框，以及 data-journalism 的高信息密度策略矩阵、对比面板与多空语义着色（猎机进攻用赤红、风控排雷用深绿、浮盈锁利用琥珀金、投研底色用深藏青），不使用杂乱装饰，靠结构对比与数据层级承载专业感。
- **Theme**: 机构投研级反量化实战报告；跨页延续元素为顶栏左侧章节眉题徽标 + 3px 语义色标尺线 + 底栏实战纪律金句条。
- **Tone**: 审慎、犀利、专业、讲求实战纪律与真金白银风控。

### Color Scheme

| Role | HEX | Purpose |
| --- | --- | --- |
| Background | #F8FAFC | 全局幻灯片浅灰白投研底色 |
| Secondary background | #EEF2F6 | 次级面板、表头与分组底色 |
| Surface | #FFFFFF | 高对比核心内容卡片与矩阵容器底色 |
| Primary | #0F2942 | 投研深藏青，用于主标题、核心框架与权威底栏 |
| Accent | #D92D20 | A 股实战猎机赤红，用于 Hunt 进攻策略、核心结论高亮与关键增长指标 |
| Secondary accent | #D97706 | 琥珀金，用于 Profit Sweep 浮盈落袋、高水位棘轮与时间窗口提示 |
| Positive | #15803D | 护盾深绿，用于 Avoid 防守排雷、风控通过与安全边界标识 |
| Warning | #B45309 | 焦糖橙棕，用于阈值提醒、冷却期与拥挤度预警 |
| Negative | #B91C1C | 警报深红，用于监管硬平仓（hard_exit）与散户痛点警示 |
| Body text | #1E293B | 高可读性深岩灰正文 |
| Secondary text | #475569 | 辅助说明、指标解释与页脚注释文字 |
| Divider | #CBD5E1 | 模块边框、结构分割线与流程连接线 |
| Grid | #E2E8F0 | 矩阵内部分隔线与细微网格线 |

## IV. Typography System

### Font Plan

| Role | Character (Reference) | Primary | English if non-English | Fallback tail |
| --- | --- | --- | --- | --- |
| Title | 凝练有力的无衬线黑体标题 | SimHei | Trebuchet MS | sans-serif |
| Body | 清晰易读的现代无衬线正文 | Microsoft YaHei | Arial | sans-serif |
| Display | 醒目等高数字与大号章节编号 | SimHei | Trebuchet MS | sans-serif |

- **Role rationale**: `Display` 角色用于封面主标题与各页核心大号统计数字（如 48.67%、17 大策略、14:50 窗口、1000 元步进），与标题共用黑体及 Trebuchet MS 等高数字，强化投研数据冲击力。
- **Title stack**: SimHei, Trebuchet MS
- **Body stack**: Microsoft YaHei, Arial
- **Display stack**: SimHei, Trebuchet MS
- **Cover_title stack**: SimHei, Trebuchet MS
- **Hero_number stack**: SimHei, Trebuchet MS

### Font Size Hierarchy

| Purpose | Anchor Size (px) |
| --- | ---: |
| Cover title | 52 |
| Hero number | 44 |
| Title | 36 |
| Subtitle | 28 |
| Lead | 24 |
| Body | 22 |
| Annotation | 18 |
| Footnote | 14 |

## V. Layout Principles

### Deck-wide Direction

- **Hierarchy direction**: 自上而下遵循「章节眉题 + 结论型大标题 → 中部结构化策略矩阵/流程漏斗/对比表 → 底部一条核心操盘铁律收束」的阅读动线。
- **Composition tendency**: 结合非对称左右分栏、四步递进漏斗、双层攻防矩阵、三栏等高风格对比表与时间轴阶梯图，打破单调卡片网格。
- **Cross-page continuity**: 每页左上角保留统一的章节编号与业务模块标签，底部保留页码与核心定位标语；在策略页统一使用“绿盾（Avoid）”与“红刃（Hunt）”视觉符号。
- **Spacing posture**: 随 `page_rhythm` 动态呼吸——封面与总结页留白充沛（`anchor`），核心策略矩阵与三组对比页结构紧凑（`dense`），共振漏斗与浮盈落袋页突出核心图解（`breathing`）。
- **Spacing anchors**: `margin=60px, block_gap=20px, column_gutter=24px, corner_radius=8px, body_leading=1.35`

## VI. Icon Usage Specification

- **Primary bundled library**: tabler-outline
- **Stroke Width**: 2

| Icon Path | Suitable Scenarios |
| --- | --- |
| tabler-outline/shield-check | Avoid 防守排雷、风控护盾通过 |
| tabler-outline/shield-lock | 账户安全、硬性风控闸门、本金保护 |
| tabler-outline/alert-triangle | 监管风险、假突破与高位派发预警 |
| tabler-outline/ban | 一票否决、禁止新开仓、剔除垃圾股 |
| tabler-outline/radar | 全市场扫描、盘口量化痕迹侦测 |
| tabler-outline/target-arrow | Hunt 精准猎机、尾盘狙击窗口 |
| tabler-outline/bolt | 事件催化、主力点火、快速响应 |
| tabler-outline/flame | 龙虎榜强势机构席位、板块热度 |
| tabler-outline/trending-up | 趋势跟随、净值增长、动量延续 |
| tabler-outline/chart-bar | 量价结构、换手率与分位数对比 |
| tabler-outline/chart-pie | 仓位控制、单票上限与分批建仓 |
| tabler-outline/activity | 盘中震荡收割识别、日内波动监控 |
| tabler-outline/clock | 14:50-14:55 专属窗口、个性化时间止盈 |
| tabler-outline/coin | Profit Sweep 浮盈落袋、千元步进锁利 |
| tabler-outline/lock | 高水位利润棘轮锁定、不可回吐 |
| tabler-outline/bell-ringing | 手机端实时跟单提醒 |
| tabler-outline/device-mobile | iOS Bark 移动端随时接收可执行委托 |
| tabler-outline/filter | 主板活水股票池层层过滤 |
| tabler-outline/adjustments-horizontal | 策略组权重与参数覆盖调优 |
| tabler-outline/layers-intersect | 多策略加权共振确认 |
| tabler-outline/circle-check | 成交对账核验、上手步骤确认 |
| tabler-outline/award | 核心优势总结、高胜率策略归因 |
| tabler-outline/compass | 交易风格导航、行情冷暖适配 |

## VIII. Image Resource List

| Filename | Dimensions | Ratio | Purpose | Type | Image pattern | Crop Policy | Acquire Via | Status | Reference | text_policy | page_role |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |

## IX. Content Outline

### Part 1: 市场变局与破局之道

#### Slide 01 - 封面：Q-Hunter 智猎工作台

- **Audience move**: 把 Q-Hunter 当作普通看盘工具 → 认识到这是一套专为实战股民打造、识破量化交易痕迹并严守利润的体系化作战系统
- **Relationships**: core system identity (`Q-Hunter 智猎工作台`) linked to four capability pillars (`6重风控排雷`, `11维顺势猎机`, `3档策略组合`, `高水位浮盈落袋`) in `parent` and `order` relationship
- **Cover impact**: Hook — “不写一行代码，用机构级纪律在量化时代反守为攻：17 大实战策略 · 先排雷后猎机 · 高水位利润只进不出”；Composition Reference — 深藏青主视觉大色块与浅色右侧核心指标卡形成非对称分割，四枚核心能力徽章横向贯穿底部
- **Composition**: 左重右轻的非对称封面布局，左侧深色主视觉区承载大标题与核心价值主张，右侧展示“攻防一体 + 棘轮锁利”的战术仪表盘缩略卡
- **Title**: Q-Hunter 智猎工作台：识破量化痕迹，用体系化纪律守住每一分利润
- **Core message**: 面向有实战经验的 A 股交易者，将“防收割排雷、多维共振猎机、严酷仓位纪律与高水位浮盈落袋”封装为零情绪波动的实战工作台。
- **Content**:
  - 副标题定位：基于 A 股微观交易特征的反向博弈与模拟实测跟单系统（无需编程开发，开箱即用）
  - 四大核心战力数字锚点：17 个实战启用策略（6 防守 + 11 进攻） · 3 套预设风格策略组 · ≤10% 单票铁律上限 · 1000 元步进高水位自动锁利
  - 适用人群与场景：厌倦追涨杀跌与情绪化交易的实战股民、寻求多策略共振验证的操盘手、通过手机实时接收可执行信号的跟单订阅者

#### Slide 02 - 市场痛点：量化主导时代的散户困局

- **Audience move**: 觉得炒股亏钱只是自己运气不好或技术不到家 → 认清对手盘已变成全天候量化机器，单靠肉眼盯盘与主观情绪必然陷入三大被动困局
- **Relationships**: market regime contrast (`2025百亿量化私募阵营` vs `2025百亿主观私募阵营` in `contrast`) driving three retail trader pain points (`假突破与震荡收割`, `全市场盯盘盲区`, `浮盈过山车回吐` in `link`)
- **Composition**: 左栏为“量化 vs 主观”权威数据对比面板（突出 48.67% 占比与 37.61% 收益对比），右栏为三张递进式散户痛点剖析卡，底部横幅点明量化机器的致命破绽
- **Title**: 对手盘变了：当量化资金掌握边际定价权，凭感觉炒股为何屡屡被割？
- **Core message**: 量化私募已占百亿私募半壁江山并贡献全市场两三成交易量，散户唯有识破算法机械指纹、用体系对抗算法才能破局。
- **Content**:
  - 行业格局事实（2025 年末数据）：百亿量化私募达 55 家（占比 48.67%，超越主观私募的 39.82%） · 全市场量化规模突破 1.8 万亿元，日均贡献 20%~30% 成交额（超 3000 亿元/日） · 百亿量化平均收益率 37.61% 且正收益比例 100%，远超主观私募（25.80%，首尾落差近 80%）
  - 散户痛点 1（盘口易被诱捕）：量化动量点火制造“假突破”诱多，或用日内 T+0 碎单窄幅高换手反复“织布机式”收割追高散户
  - 散户痛点 2（人工精力盲区）：一人最多盯十几只票，无法同时追踪全市场数千只股票的尾盘抢筹、公告催化、龙虎榜席位与板块扩散
  - 散户痛点 3（利润留不住）：主观交易没有硬性时间止盈与资金抽离机制，牛市或波段赚到的浮盈常因贪婪复利加仓而在震荡期全部回吐
  - 破局洞察：数以亿计的算法拆单与调仓无法完全隐形，必然在尾盘 VWAP、主动买卖比（ABR）与事件窗口留下规律性痕迹

#### Slide 03 - 破局之道：Q-Hunter 四步体系化实战闭环

- **Audience move**: 认同量化时代的痛点但不知如何应对 → 看懂 Q-Hunter 从策略库、组合编排、纪律实测到锁利归因的四步完整作战闭环
- **Relationships**: four sequential pipeline stages (`17大实战策略库` → `3档策略组风格编排` → `盘中/盘后纪律实测与跟单` → `浮盈落袋与多维归因`) in strict `order` relationship, supported by three core trading principles in `membership`
- **Composition**: 中部横向展开四步大型战术流程卡（带清晰箭头与核心产出物），下方配三列底层实战哲学对比条（先防后攻 / 共振确认 / 利润棘轮）
- **Title**: 破局之道：四步实战闭环，把个人炒股经验升级为全天候机构级纪律
- **Core message**: Q-Hunter 不要求股民写代码或盯盘，而是通过“策略标准化 → 组合风格化 → 执行自动化 → 利润棘轮化”替交易者完成全流程攻防。
- **Content**:
  - 第一步：17 大内置实战策略库 —— 凝练 6 大 Avoid 防守排雷策略与 11 大 Hunt 顺势猎机策略，覆盖盘口资金、公告事件、席位动量与超跌修复
  - 第二步：策略组自由编排 —— 按行情温度将策略组装为激进、均衡、保守等组合，灵活调节策略权重、共振门槛、仓位上限与止盈周期
  - 第三步：全天候模拟实测与实时跟单 —— 自动完成主板活水池选股、盘中专属窗口狙击、T+1 与涨跌停合规核验，并通过手机 Bark 秒级推送可执行信号
  - 第四步：高水位浮盈落袋与收益归因 —— 独创 Profit Sweep 利润棘轮自动锁定超额盈利，支持多策略组 PK 与单笔交易策略贡献拆解

### Part 2: 攻防一体的策略矩阵

#### Slide 04 - 防守先行（Avoid）：6 道风控闸门的一票否决制

- **Audience move**: 习惯先看哪只股票能涨、忽略潜在陷阱 → 理解 Q-Hunter“先排雷、后猎机”的第一铁律及两级风控的实战保护作用
- **Relationships**: two-tier risk hierarchy (`一级硬红线：立即清仓 hard_exit` vs `二级软防线：阻断新开仓与加仓 block_only`) in `contrast` and `parent` relationship over six specific Avoid strategies
- **Composition**: 顶部展示“Avoid 优先于 Hunt”拦截漏斗示意，主体分为左侧醒目深红“硬红线强制清仓卡（1 项）”与右侧深绿“软防线拦截新仓矩阵（5 项）”
- **Title**: 防守先行：买股先算怎么不踏雷，6 道 Avoid 风控闸门拥有一票否决权
- **Core message**: 任何股票在评估买入机会前必须先过 6 道 Avoid 风控筛查；一旦命中风险，直接剥夺开仓资格甚至强制清退已有持仓。
- **Content**:
  - 第一档【硬红线 · 立即清仓 `hard_exit`】：① **监管风险压制规避** —— 智能识别立案调查、行政处罚、警示函、司法拍卖/破产重整等重大负面公告，无论组合采用何种策略，已持仓标的立即强制全清（EXIT），未持仓直接封锁
  - 第二档【软防线 · 拦截追高与收割 `block_only`（保守组可升级为清仓）】：
    - ② **假突破陷阱规避** —— 识别盘中冲破 20 日高点后迅速回落、上影线长且 RSI 超买（>80）的诱多骗线，坚决阻止追高打板
    - ③ **高位出货背离规避** —— 识别 20 日涨幅已高（≥30%）但放量滞涨、价格偏离日内均价（VWAP）走弱的主力派发结构
    - ④ **拥挤动量末端规避** —— 监测市场人气热度与 RSI 超买共振（拥挤度 >0.8 且 RSI >75），不在全市场跟风高潮期接最后一棒
    - ⑤ **机器震荡收割规避** —— 识别连续低振幅（<2.5%）、高换手（>5%）且收盘死死贴近均价线的量化 T+0 织布机盘口，拒绝进场被反复摩擦
    - ⑥ **流动性毒性警报** —— 盘中实时监测主动买盘占比极低（ABR <42%）且振幅放大的单边砸盘时段，立即叫停当日开仓

#### Slide 05 - 进攻矩阵（上篇）：紧盯主力真金白银的 5 类盘口与资金痕迹

- **Audience move**: 知道要跟主力但看不懂分时图背后的算法动作 → 掌握系统如何从尾盘、竞价、吸筹波段与盘口主动买单中精准捕捉资金痕迹
- **Relationships**: five capital-footprint Hunt strategies (`尾盘量价延续`, `隐蔽吸筹波段`, `主力资金趋势跟随`, `开盘竞价延续`, `日内执行跟随`) organized by trading horizon (`日内/隔日快攻` vs `短中波段潜伏`) in `membership` and `order`
- **Composition**: 上下或左右双区布局：重点突出“皇冠策略：14:50-14:55 尾盘量价延续”大号拆解卡，右侧并列展示其余 4 项资金流与量价结构猎机策略卡（均标注触发逻辑与建议持仓周期）
- **Title**: 进攻矩阵（上）：紧盯真金白银，从分时与日线结构中揪出 5 类主力资金指纹
- **Core message**: 主力与量化机构建仓无法隐藏成交量与均价偏离，Q-Hunter 在关键时间窗口与量价拐点顺势搭车。
- **Content**:
  - 皇冠策略 ① **尾盘量价延续（14:50~14:55 专属窗口）** —— 捕捉量化算法与机构在尾盘最后半小时集中抢筹（尾盘量比超阈值且股价稳居当日均价 VWAP 之上），仅在 14:50~14:55 黄金 5 分钟触发挂单，规避全天盘中震荡风险（建议持有 2~5 天）
  - 潜伏策略 ② **隐蔽吸筹波段** —— 识别连续窄幅震荡（5 日振幅受控）但换手率温和放大、重心稳步站上 20 日均线的主力悄悄吃货形态，潜伏等待主升浪（建议持有 5~10 天）
  - 趋势策略 ③ **主力资金趋势跟随** —— 筛选主力资金净流入突破噪声地板且位居候选池前 20%（横截面分位 ≥80%）、同时 20 日均线趋势完好的强庄标的（建议持有 2~3 天）
  - 快攻策略 ④ **开盘竞价延续** —— 捕捉早盘温和跳空高开（2%~9% 之间，剔除一字板与过热高开）且均线多头排列的强势承接标的，快进快出（T+1 到期必退）
  - 盘口策略 ⑤ **日内执行跟随** —— 盘中实时追踪主动性买盘持续占优（ABR ≥56%）且价格稳守均价线（VWAP）上方的机构连续拆单买入痕迹（T+1 短线）

#### Slide 06 - 进攻矩阵（下篇）：捕捉事件催化、席位共振与错杀修复的 6 把利剑

- **Audience move**: 觉得公告、龙虎榜和板块轮动消息太多看不过来 → 理解系统如何用量化分位数与智能打分筛选出最具爆发力的催化与修复机会
- **Relationships**: six catalyst and recovery Hunt strategies grouped into three tactical pairs (`重大事件驱动: 公告事件+指数调仓`, `强势资金扩散: 龙虎榜席位+板块龙头扩散`, `盘中急跌修复: 冲击清扫恢复+流动性崩溃恢复`) in `membership`
- **Composition**: 三列战术分组面板，每列两张策略精讲卡，清晰标注“实战场景 + 核心筛选门槛 + 时间止盈周期”
- **Title**: 进攻矩阵（下）：精选前 15% 顶尖龙虎榜与确定性事件，兼顾轮动补涨与错杀反弹
- **Core message**: 将消息面、席位面与盘中极端波动转化为可量化的高胜率信号，不做滞后跟风者。
- **Content**:
  - 【事件催化双剑】① **公告事件驱动**：自动抓取公司公告与业绩预告，剔除风险标的后对重大利好（并购、中标、业绩大增）打分（≥0.6 分触发，持有 3~5 天） · ② **指数调仓流入**：追踪月末主要指数成分股新纳入名单，提前潜伏被动指数基金强制建仓带来的确定性买盘溢价（持有 5~10 天）
  - 【席位与板块双剑】③ **龙虎榜强势跟踪**：告别盲目看榜，采用横截面分位机制**只选当日候选池机构净买入前 15%（分位 ≥85%）**且换手充分的顶级标的（持有 3~5 天） · ④ **板块龙头扩散**：当行业板块超 20% 个股走强、龙头股强势领涨时，挖掘同板块内尚未大涨透支（涨幅 <6%）的优质补涨股（持有 2~3 天）
  - 【盘中微观修复双剑】⑤ **冲击清扫恢复**：盘中大单瞬间扫货或砸盘后，识别主动买盘（ABR ≥58%）迅速回流并收复 VWAP 均价线的回补良机 · ⑥ **流动性崩溃恢复**：捕捉盘中无实质利空的急跌错杀后主动买盘涌入（ABR ≥55%）的快速 V 型修复机会（T+1 超短线）

### Part 3: 组合编排与全天候纪律执行

#### Slide 07 - 共振决策引擎：从主板活水池到多信号共振的“四级漏斗”

- **Audience move**: 担心单一策略信号容易遇到骗线假动作 → 看懂系统如何通过“活水选股 + 风控一票否决 + 多信号共振门槛 + 评分映射动作”杜绝冲动交易
- **Relationships**: four-stage filtering funnel (`沪深主板基础池` → `10日流动性执行候选池` → `Avoid风控排雷门禁` → `Hunt加权共振与动作裁决`) in `order` and `link` relationship
- **Composition**: 左侧为四级递进漏斗图（层层过滤条件清晰可见），右侧为“两种权重算法（核心驱动 vs 全局共振）”与“五档标准交易动作（OPEN / ADD / HOLD / REDUCE / EXIT）”裁决面板
- **Title**: 共振决策引擎：拒绝单点指标骗线，过五关斩六将才扣动买入扳机
- **Core message**: 从全市场数千只股票到最终下单，必须闯过流动性初筛、风控排雷、多策略同时共振与综合评分四道关卡。
- **Content**:
  - 第一关：主板流动性活水池 —— 锁定沪深主板，硬性剔除 ST 股与上市不满 90/180 天的次新股，再结合市值（≥60~120 亿）与近 10 个交易日换手率/成交额预筛，只做“进得去、出得来”的活跃股
  - 第二关：Avoid 风控第一闸 —— 6 大防守策略先行扫描，任何一项触发即刻拦截新开仓（或强制平仓），绝不带病建仓
  - 第三关：Hunt 多信号共振防骗线 —— 独创“最小触发策略数门槛（`min_triggered_hunts`）”：即使单一策略得分再高，若同时触发的进攻策略不足 2 个（保守组要求 ≥3 个），一律强制降级为观望（HOLD），彻底终结“单指标假突破陷阱”
  - 第四关：双模式加权与五档动作映射 —— 支持“已触发相对权重（进攻快）”与“全局绝对贡献权重（求稳健）”两种计分，按综合得分精准输出开仓（OPEN）、加仓（ADD）、持有（HOLD）、减仓（REDUCE）或清仓（EXIT）

#### Slide 08 - 三档风格策略组：激进、均衡、保守的实战参数全景对比

- **Audience move**: 想知道不同行情阶段（牛市主升、震荡轮动、弱市防守）该用什么策略 → 清晰对比激进、均衡、保守三套主策略组的配置差异与选组指南
- **Relationships**: three preset strategy groups (`激进型主策略组`, `均衡型主策略组`, `保守型主策略组`) compared across eight key trading dimensions in `contrast` relationship
- **Composition**: 三栏旗舰对比矩阵，顶部为三套组合的定位徽章与适配行情标签，中部对齐展示权重模式、共振门槛、核心主轴策略、仓位上限、回撤预算与风控策略等 8 项核心指标
- **Title**: 三档风格策略组：激进抓弹性、均衡求共振、保守控回撤，适配不同行情冷暖
- **Core message**: 同一套 17 策略武器库，通过组合权重、共振门槛与风控语义的差异化编排，衍生出适配牛市、震荡市与弱市的三套成熟战队。
- **Content**:
  - 方案 A【激进型主策略组 · 进攻先锋】：权重模式 = 已触发相对权重（`triggered_relative`） · 共振门槛 = 至少 2 个 Hunt 同时触发、开仓线 0.52 · 核心主轴 = 尾盘延续(1.8) + 公告事件(1.6) + 龙虎榜(1.4) + 主力资金(1.3) + 4 大盘中 Tick 策略 · 仓位上限 = 最多 10 只、单票 ≤10% · 风控与止盈 = Avoid 仅拦新仓（监管除外）、4 天时间止盈、日最大回撤预算 4% / 总回撤 15%
  - 方案 B【均衡型主策略组 · 默认主力】：权重模式 = 全局绝对贡献权重（`absolute_contribution`，未触发策略稀释分母，天然严苛） · 核心主轴 = 聚焦“有资金、有事件、有承接”的尾盘延续、公告催化、龙虎榜、指数调仓与主力资金（门槛收紧） · 仓位上限 = 单票 ≤10% · 风控策略 = Avoid 拦新仓不强平，减少弱信号与噪声换手，用频率换胜率
  - 方案 C【保守型主策略组 · 稳健盾牌】：权重模式 = 全局绝对贡献权重 · 共振门槛 = 至少 3 个 Hunt 同时触发、开仓线抬高至 0.64、选股门槛 ≥120 亿市值 · 核心主轴 = 公告高置信催化(1.5) + 主力高分位流入(1.4) + 隐蔽吸筹(1.3) + 指数调仓(1.1) · 仓位上限 = 最多 8 只、单票收缩至 ≤8%、冷却期 3 天 · 风控与止盈 = Avoid 触发直接强制清仓（`force_exit`），日最大回撤严控 2% / 总回撤 8%

#### Slide 09 - 全天候交易纪律：交易日时间轴与 A 股六大执行铁律

- **Audience move**: 了解策略逻辑后，关心盘中怎么买、怎么卖、会不会违背 A 股规则或死扛亏损 → 全面掌握系统从盘前到收盘的自动化时间轴与六大铁腕纪律
- **Relationships**: trading-day chronological sequence (`09:20盘前准备` → `09:30-14:50盘中轮询` → `14:50-14:55尾盘黄金窗口` → `15:05收盘日结` → `15:30利润落袋结算`) in `order`, paired with six execution discipline rules in `membership`
- **Composition**: 上半部分为交易日 5 大关键时点横向时间轴，下半部分为 2×3 网格的“六大铁腕执行纪律卡”（分批入场、个性化时间止盈、T+1 核验、涨跌停保护、冷却期防手痒、单票仓位红线）
- **Title**: 全天候交易纪律：把“分批建仓、到期必退、严控单票上限”焊死在每个交易日
- **Core message**: 散户最大的敌人是盘中手痒与亏损死扛，Q-Hunter 用精确到分钟的窗口调度与六条铁律彻底取代情绪化操作。
- **Content**:
  - 交易日全自动作战时间轴：09:20 盘前活水池与候选快照预热 → 09:30~14:50 盘中实时轮询（竞价承接、盘口主动买、大单冲击修复与实时风控） → **14:50~14:55 尾盘专属黄金窗口（尾盘量价延续策略准时开火）** → 15:05 收盘日级全面评估与持仓对账 → 15:30 触发高水位浮盈落袋结算
  - 铁律 1【分批试探建仓】：支持首次开仓仅下指定比例（如先建 1/3 底仓），后续盘中或次日信号继续强化（跨过加仓线 ADD）才补足至满仓
  - 铁律 2【按策略定制时间止盈（`time_stop_days`）】：拒绝短线做成股东！竞价承接 1 天必退，主力资金/板块扩散 3 天必退，尾盘延续/公告/龙虎榜 5 天必退，隐蔽吸筹/指数调仓 10 天必退
  - 铁律 3【单票 ≤8%~10% 铁律】：无论信号多强，单只股票持仓绝不超过组合可用净值的 8%（保守）或 10%（激进/均衡），杜绝重仓单吊暴雷
  - 铁律 4【A 股真实规则护栏 & 冷却期】：严格遵守 T+1 可卖股数核减、涨停不追买/跌停防废单校验，且同一标的信号触发后进入 1~3 天冷却期，杜绝日内频繁追涨杀跌

### Part 4: 利润落袋与透明跟单体验

#### Slide 10 - 独家亮点：高水位浮盈落袋（Profit Sweep），给账户装上“利润棘轮”

- **Audience move**: 苦恼于“账面曾经赚过不少，但一轮回调又全还给市场” → 彻底被 Q-Hunter 独创的“高水位千元步进锁利 + 自动变现 + 提现核销”机制打动
- **Relationships**: three-phase profit ratchet flow (`1. 账户高水位锁定 Locked` → `2. 浮盈持仓主动变现 Realized` → `3. 提现核销落袋 Withdrawn`) in `order`, contrasted against traditional full-compounding drawdown risk in `contrast`
- **Composition**: 左侧对比“传统满仓复利过山车”与“Q-Hunter 单向棘轮阶梯锁利”净值示意，右侧详解“锁定 → 变现 → 落袋”三步闭环与数字推演实例
- **Title**: 独家亮点：高水位浮盈落袋（Profit Sweep），让赚到的每一千元都不再吐回市场
- **Core message**: 只要账户总权益创出本金以上新高，超额利润即按 1000 元步进全额锁定并移出买股可用资金池，彻底终结“牛市赚指数、震荡全亏回”。
- **Content**:
  - 为什么散户总坐过山车？传统交易把浮盈自动当成本金继续复利满仓滚动，一旦遇到市场回调，按放大后的仓位回撤，前期利润瞬间灰飞烟灭
  - 第一步【单向棘轮锁定】：每日 15:30 收盘结算，当「当前总资产 + 已提现总额」超越历史最高水位且高出本金满 1000 元步进（`sweep_step=1000`）时，自动锁定该笔利润；**下单引擎计算可买股数时立即全额扣除锁定额**，绝不拿锁定利润再去赌博
  - 第二步【缺现金时自动止盈变现】：若利润锁定在持仓浮盈中而账面闲置现金不足，盘中变现执行器会自动挑选**当前浮盈比例最高**的可卖持仓整手卖出变现，在途资金全程冻结防止被盘中策略误买回
  - 第三步【提现核销与本金护航】：锁定现金随时可发起提现申请并核销出金；若后续行情回撤导致权益低于本金，棘轮保持静默不乱卖、不追回已提现利润，待净值重回水位后再锁新利润

#### Slide 11 - 实战工作台与手机秒级跟单：白盒化决策、Bark 推送与收益归因

- **Audience move**: 担心量化系统是个看不懂的“黑箱”，或者自己没空守在电脑前看工作台 → 看到透明的中文决策快照、手机秒级跟单提醒与精细到单笔的收益归因，建立充足信任
- **Relationships**: three user-experience touchpoints (`工作台白盒决策快照`, `iOS Bark手机实时跟单推送`, `多组PK与单笔策略归因`) connected in `membership` around the trader's daily workflow
- **Composition**: 三栏场景化功能展示：左栏还原“个股决策快照详情单”，中栏展示“手机 Bark 实盘跟单提醒卡片样式”，右栏展示“多策略组 7 大 KPI 对比与单笔利润归因面板”
- **Title**: 透明工作台与手机秒级跟单：每笔买卖理由清晰可查，不盯盘也能同步操作
- **Core message**: 拒绝黑箱信号——买与不买都有完整中文成绩单，有效委托秒推手机，每笔盈亏精确归因到具体策略。
- **Content**:
  - 白盒化【决策快照（Decision Snapshot）】：工作台对每只候选股记录完整决策档案——最终动作、综合得分、哪项 Avoid 投了反对票、哪几项 Hunt 策略贡献了分数及底层量价/事件指标值，买得明白、避得清楚
  - 零打扰【iOS Bark 手机实时跟单推送】：专为真金白银跟单者打造，遵循“未生效动作一律静默”原则，仅当产生可跟随的有效委托时秒推手机；消息直给**买卖方向、股票名称代码、委托价×股数、当前现价与当日涨跌幅（防追高参考）**，打开手机立判跟不跟
  - 算清账【多策略组 PK 与单笔收益归因】：内置多组对比面板，对齐共同运行期一键横向对比激进/均衡/保守组的**累计收益、年化收益、最大回撤、夏普比率、日胜率与卡玛比率**；每笔交易盈亏按触发策略得分权重精准分摊，一眼看清谁是真正的“赚钱功臣”

#### Slide 12 - 总结与行动指南：开启你的体系化智猎交易之旅

- **Audience move**: 全面认可 Q-Hunter 的策略与风控能力 → 明确自己下一步如何选择策略组、观察验证并接入实盘跟单信号
- **Relationships**: four core value pillars (`6重排雷护盾`, `11维共振猎机`, `6大铁腕执行纪律`, `千元步进浮盈棘轮`) leading to a three-step onboarding path (`选定风格战队` → `白盒跟踪验证` → `手机跟单与落袋`) in `order`
- **Closing impact**: Takeaway — “告别情绪化追涨杀跌：用 Avoid 守住底线，用 Hunt 顺势猎机，用 Profit Sweep 把浮盈变成真正落袋的财富”；Composition Reference — 上半部四枚核心战力勋章横向并列，下半部深藏青底色三步上手路线图直指行动
- **Composition**: 上方为四大核心价值收束矩阵，下方为三步走实战上手路线图与总结金句横幅
- **Title**: 总结与上手指南：告别凭感觉追涨杀跌，三步开启体系化智猎交易
- **Core message**: 在量化主导的市场里，散户最强的武器不是打听内幕消息，而是拥有一套不知疲倦、先防后攻、到点锁利的交易系统。
- **Content**:
  - 四大核心能力全景复盘：① **防割肉护盾**（6 大 Avoid 策略一票否决，硬避监管雷与假突破） · ② **全市场猎机雷达**（11 大 Hunt 策略覆盖尾盘抢筹、隐蔽吸筹、龙虎榜前 15% 与重大利好） · ③ **零情绪执行官**（2~3 信号共振门槛、单票 ≤10%、1~10 天个性化时间止盈） · ④ **利润保险箱**（Profit Sweep 高水位千元步进锁定与主动止盈变现）
  - 实战股民三步上手路径：
    - 第一步【对号入座选战队】：根据自身风险偏好与当前市场温度，从激进型（抓强催化弹性）、均衡型（求多维共振）、保守型（严控 2% 日回撤）中选定主力策略组
    - 第二步【白盒观察建信任】：在工作台查看每日主板活水候选池、个股决策快照（为什么买/为什么拦）与多策略组净值对比曲线
    - 第三步【手机跟单享落袋】：订阅 iOS Bark 实时委托提醒，结合盘中现价参考从容跟单，并按高水位落袋节奏定期提取超额利润

## X. Speaker Notes Requirements

- **Generation**: enabled
- **Filename**: match each SVG filename under `notes/`
- **Content**: 站在资深实战操盘手与投研顾问的视角，用接地气的炒股实战语言（如打板骗线、主力洗盘、尾盘抢筹、坐过山车、仓位铁律）串联每页核心结论与真实业务数据，绝不提及代码、数据库或接口细节
- **Total duration**: 15–18 minutes
- **Notes style**: 结论先行、通俗犀利、富有实战共鸣的投研路演口吻
- **Presentation purpose**: 先剖析当前 A 股量化资金主导下主观交易者的核心痛点，再系统展示 Q-Hunter 的完整业务策略与风控锁利能力，说服受众使用工作台或订阅跟单。
