# A股程序化交易足迹识别与策略化研究平台 PRD

执行摘要（≤200字）：本PRD定义一套面向A股（沪深主板、科创板、创业板）的“程序化交易足迹识别+回测评估+实时风控合规”一体化平台：以Level-2逐笔/快照数据为核心，构建特征库与弱标签、训练识别模型，向研究/交易/风控输出“程序化强度、流动性毒性、簿闪烁”等指标与信号，并在下单前后实施申报速率、撤单、异常行为等合规约束与审计。

摘要依据来源：证券市场程序化交易“先报告、后交易”、报告要素与信息系统管理要求来自监管规定；高频交易阈值与异常行为监控方向来自交易所实施细则/解读。citeturn8view1turn5view0turn9search0turn10view0turn9search9

## 目标与范围

### 产品目标

平台聚焦“可识别性→可交易性→可合规落地”的闭环能力，目标分为四类可验收结果：

- **识别能力**：在不依赖账户穿透数据的前提下，基于逐笔委托/逐笔成交/订单簿快照，识别“疑似程序化主导的订单流片段/交易日/股票-时段”，输出可解释的概率分数、事件标签与关键特征贡献。
- **研究能力**：提供事件研究、异常检测、分类模型评估、因子化（高频→日频）与回测框架，并把交易制度（集合竞价、涨跌幅、T+1等）与成本（印花税、佣金、过户费等）纳入统一评估口径。
- **策略化接口**：输出“风险过滤/执行优化/低频择时因子”等信号，不以“操纵性订单行为”为目标，默认以降低交易摩擦、改善回撤为主。
- **合规与审计**：系统内置“先报告后交易”“高频交易差异化要求”“异常交易行为重点监控”映射的风控规则、全链路日志、可追溯审计报表。

监管口径要点（必须固化到产品需求中）：  
- 程序化交易定义与总体要求、报告管理、信息系统管理、监测与风控要求等，由监管规定提供框架。citeturn5view0turn8view1  
- 交易所实施细则对高频交易给出阈值（如单账户每秒申报撤单合计达到一定标准、或单日达到一定标准）并要求差异化管理；同时重点监控异常交易行为类型。citeturn9search0turn10view0turn9search9  

### 范围边界

- 覆盖市场：沪深主板、科创板、创业板（A股竞价交易为主）。  
- 不做事项：  
  - 不尝试识别“具体机构/个人是否量化”，除非你拥有合规授权的席位/交易单元维度数据并通过法务审批。  
  - 不提供任何以“诱导成交、虚假申报（如幌骗/拉抬打压）”为目的的策略模板；平台必须在“策略合规模型”层面禁止输出此类建议（详见“风险与合规控制清单”）。  
- 输入报告融合说明：本PRD综合两份评估材料形成系统化需求，一份为平台化识别/回测/合规框架评估，另一份为用户提供的深度研究稿中对盘口微观特征与博弈思路的归纳（作为需求补充与测试场景来源）。fileciteturn0file0  

### 默认假设（未指定项的产品默认值）

- 数据窗口：默认近5年历史数据 + 实时数据接入（可配置）。  
- 高频粒度：逐笔成交/逐笔委托（Tick），订单簿快照为秒级/数秒级；国内工程实践常见3秒10档快照，若源数据更高频则向下兼容。citeturn7search10turn7search2  
- 回测成本基准（可配置）：  
  - 印花税：卖出端按0.5‰（即0.05%）计（基于“减半征收”与券商费用公示口径）。citeturn0search2turn1search10  
  - 佣金：默认2bps（0.02%）双边（以机构谈判为准，系统可配置）。  
  - 过户费：按成交金额0.01‰双向（系统可配置）。citeturn2search2  
  - 滑点：默认1–3bps（按流动性状态自适应上调）。  
- 交易制度处理：集合竞价/连续竞价时段与撤单限制按交易规则固化；T+1约束作为股票研究与回测的硬约束（见回测规范）。citeturn5view1turn4search0turn3search1  
- SLA建议值：实时信号链路延迟 p95 < 200ms；关键服务可用性≥99.9%（后文定义）。  

## 用户角色与权限

### 角色定义

- **量化研究员（Researcher）**：特征开发、弱标签规则编辑、训练与回测任务发起、结果解释与导出。
- **策略工程师（Strategy Engineer）**：将信号接入执行系统；配置执行参数与交易成本模型；上线前灰度验证。
- **风控/合规官（Risk & Compliance Officer）**：审批策略上线、审核报备字段、配置高频阈值/异常行为规则、拉取审计报表。
- **数据工程师（Data Engineer）**：数据采集、质量控制、存储与计算资源规划、数据血缘与元数据管理。
- **运维（SRE/OPS）**：部署、监控告警、容量与成本、SLA管理、故障演练。
- **审计/内控（Audit）**：按时间/策略/账户维度回放决策链，导出留痕材料。

### 权限模型（RBAC + ABAC）

- RBAC：按角色授予模块权限（读/写/审批/发布/回滚）。  
- ABAC：按“数据级别（逐笔/快照/席位维度）”“账户范围”“标的范围”“环境（dev/stage/prod）”附加限制。  
- 强制约束：合规官对“上线发布/修改合规规则/变更成本模型参数”的审批为必需步骤，并保留审批链路与原因。  
- 数据脱敏：若接入带席位/交易单元/账户标签的数据（可选项），需对研究环境做强脱敏与最小化访问，避免反推具体市场参与者身份。

## 关键功能模块与详细需求

本节以“模块→输入/输出→接口→性能→错误处理”结构给出可直接交付工程实现的需求。监管同构要求（报告管理、监测风控、高频差异化）被固化为强制功能。citeturn5view0turn8view1turn10view0turn9search9  

### 模块功能矩阵（总览）

| 模块 | 核心能力 | 关键产物 | 依赖数据 | 负责人建议 |
|---|---|---|---|---|
| 数据采集 | 历史批量+实时流接入、断点续传、校验 | 原始数据湖、接入监控 | L2逐笔/快照、日线/公司行动 | 数据工程 |
| 清洗与存储 | 时间对齐、字段映射、去重、复权、分区存储 | 标准化数据层（ODS/DWD） | 同上 | 数据工程 |
| 特征工程/特征库 | 窗口聚合、微观结构特征、版本化 | Feature Store、血缘 | 逐笔/快照 | 研究+数据 |
| 弱标签/标注工具 | 规则弱标签、事件定义、人工校对 | Label Store、事件库 | 特征+原始片段 | 研究+合规 |
| 训练与评估 | 分类/异常检测/序列模型训练，解释与报告 | 模型仓库、评估报告 | 特征+标签 | 研究 |
| 回测引擎 | 制度与成本约束、分层/压力测试、复现 | 回测报告、曲线、归因 | 日线+高频+成本 | 研究+策略 |
| 信号接口 | 研究信号/风险评分输出至执行 | Signal API、订阅流 | 实时特征+模型 | 策略工程 |
| 实时风控合规 | 申报速率/撤单/异常行为/报备一致性校验 | 拦截/降频/告警 | 下单流+规则库 | 风控合规 |
| 监控告警审计 | 指标、日志、追踪、回放、证据包 | 审计报表、SLA面板 | 全链路 | SRE+审计 |
| 运维与SLA | 灰度发布、容量、故障演练、成本 | Runbook、SLO/SLA | 全链路 | SRE |

### 数据采集模块

#### 输入

- 行情与交易数据：逐笔成交、逐笔委托、订单簿快照（10档或更高），以及低频补充数据（行情日线、复权因子、停牌/涨跌幅状态）。
- 元数据：交易日历、交易规则（集合竞价时间、撤单限制等）、板块规则（科创板涨跌幅与前5日规则等）。citeturn5view1turn4search0turn6view2  

#### 输出

- ODS层（Raw Zone）：按“日期/交易所/证券代码/数据类型”分区的原始文件（建议Parquet + 压缩），并记录源文件校验哈希与到达时间。

#### 数据源接入方式（产品要求）

- 历史批量：日终落地（T+0夜间批处理）+ 缺失回补。  
- 实时流：以topic/stream方式接入，支持replay（回放）与对齐。

#### 性能与容量（默认指标，可配置）

- 实时接入吞吐：峰值≥200k msg/s（逐笔委托+成交+快照合计），端到端写入p95 < 2s（进入数据湖）。  
- 数据完整性：日内缺失率<0.1%，缺失可回补并出具“缺失清单”。

#### 错误处理

- 断点续传：按“源文件offset/序列号/时间戳”实现幂等落地。  
- 异常格式：进入隔离区（Quarantine），触发告警并阻断下游关键任务。

### 数据清洗与存储模块

#### 清洗规则（必须实现）

- 时间对齐：按交易规则切分开盘集合竞价、连续竞价、收盘集合竞价；深市竞价交易时间明确为9:15–9:25、9:30–11:30、13:00–14:57、14:57–15:00。citeturn5view1  
- 撤单限制建模：如上交所规则明确在开盘集合竞价后段与收盘集合竞价阶段不接受撤单申报（需用于回测与风控模拟）。citeturn4search0  
- 数据一致性：逐笔成交与快照在同一时间轴上的可追溯链接（至少做到“时间窗一致”与“最新价一致性检查”）。

#### 存储分层（建议落地）

- ODS（原始层）：不改字段，只做封装与校验。  
- DWD（明细层）：统一字段名/类型；补齐衍生字段（如mid、spread、盘口不平衡）。  
- DWS（汇总层）：秒级/5秒/1分钟聚合栏；日频聚合因子。  

#### 存储需求（默认）

- 保存周期：研究数据≥5年；审计与策略上线留痕≥5年（可按内控制度上调）。  
- 分区键：trade_date、exchange、symbol；二级索引：ts（时间戳）。

### 特征工程与特征库模块

#### 特征范围（与两份评估报告对齐）

特征库必须覆盖下列“监管同构+微观结构”候选，作为识别模型与风险过滤的统一输入来源：  
- **速率与撤单类**：申报速率、撤单率、瞬时撤单簇、订单寿命分布。交易所对高频/异常行为的监控方向明确包含“瞬时申报速率异常、频繁瞬时撤单”。citeturn9search9turn10view0turn9search0  
- **冲击与簿形态**：spread、depth、簿不平衡、簿闪烁（深度跳变率）。  
- **毒性与不平衡**：VPIN或其简化版（成交量桶不平衡），用于流动性供给风险评估。citeturn7search3  
- **周期性执行**：TWAP/VWAP节奏检测（谱峰、自相关）。  
- **跨标的共振**：同一时间窗内“多股同向脉冲”指标（用于识别拥挤交易/踩踏风险，作为压力测试触发器）。该类现象在用户提供研究稿中被用于描述“多标的协同”测试场景。fileciteturn0file0  

#### 特征库（Feature Store）需求

- 版本化：feature_set_id + git commit + 数据快照hash。  
- 计算模式：批处理（历史全量+增量）+ 流式（实时窗口）。  
- 血缘：记录每个特征的上游数据版本、窗口参数、缺失处理策略。  
- 输出接口：可按symbol、时间窗、特征集合拉取，并支持“point-in-time correctness”（避免未来函数）。

#### 特征候选清单（表）

| 特征簇 | 特征名 | 默认窗口 | 计算定义（简） | 数据依赖 |
|---|---|---:|---|---|
| 消息强度 | msg_per_sec | 1s/5s | (委托+撤单)数量 / 秒 | 逐笔委托 |
| 撤单行为 | cancel_rate | 1m | 撤单笔数/申报笔数 | 逐笔委托 |
| 撤单簇 | cancel_burst_score | 10s | “申报后快速撤单”密度与集中度 | 逐笔委托 |
| 订单寿命 | order_lifetime_median | 5m | 订单从申报到撤/成的中位数 | 逐笔委托 |
| 簿形态 | spread, depth_l1 | snapshot频率 | ask1-bid1、买卖一量 | 快照 |
| 簿不平衡 | lob_imbalance | snapshot频率 | (bidvol-askvol)/(bidvol+askvol) | 快照 |
| 簿闪烁 | lob_flicker | 10s | 深度变化绝对值的均值/方差 | 快照/委托 |
| 成交冲击 | mid_drift | 30s/5m | 事件前后mid变化 | 快照+成交 |
| 毒性 | vpin | volume-time | 成交量桶内买卖量不平衡 | 逐笔成交 |

### 弱标签与标注工具模块

#### 为什么必须做弱标签

在A股公开行情数据中通常缺少账户级“真标签”，但监管已明确异常行为类型与高频阈值，可作为**可落地弱标签**来源，训练识别模型并提供可解释事件定义。citeturn9search9turn10view0turn9search0  

#### 功能需求

- **弱标签规则编辑器**：可视化配置阈值/窗口/过滤条件（如分板、剔除涨跌停、剔除集合竞价）。  
- **事件生成器**：把规则触发转为事件（start_ts、end_ts、severity、type）。  
- **人工标注台**：支持逐笔回放、盘口快照回放、事件前后对比，并可给出“确认/否决/不确定”标签。  
- **一致性检查**：对同一事件的多标注者一致性（Cohen’s kappa）与分歧仲裁流程。  
- **合规关联**：对“疑似异常交易行为”类标签加上合规提示，不允许直接转化为“操纵型策略动作”，只能用于监测、风控、研究复盘。交易所强调对异常行为重点监控。citeturn9search9  

#### 弱标签（默认内置四类）

与交易所公开监控方向对齐的四类标签（平台内置、可扩展）：瞬时申报速率异常、频繁瞬时撤单、频繁拉抬打压、短时间大额成交。citeturn9search9turn9search0turn10view0  

### 识别模型训练与评估模块

#### 模型清单（候选与默认超参）

| 任务 | 模型候选 | 默认超参建议 | 特征输入 | 备注 |
|---|---|---|---|---|
| 片段分类 | Logistic Regression | L2正则，C=1，class_weight=balanced | 聚合特征 | 可解释基线 |
| 片段分类 | Random Forest | n_estimators=300，max_depth=8 | 聚合特征 | 抗噪声 |
| 片段分类 | GBDT（XGBoost/LightGBM） | depth=6，lr=0.05，subsample=0.8 | 聚合特征 | 主力模型 |
| 异常检测 | Isolation Forest | n_estimators=200，contamination=1% | 聚合特征 | 无标签极端片段 |
| 序列表征 | LOB表示学习（基于LOBench基准） | lookback=100–300 ticks | LOB张量 | 用于快照序列建模；LOBench为A股订单簿公开基准之一citeturn7search0turn7search4 |
| 风险因子 | VPIN | volume bucket=日均成交量×1% | 逐笔成交 | 毒性指标定义见经典文献citeturn7search3 |

#### 训练/验证流程（必须满足）

- **时间序列分割**：TimeSeriesSplit，禁止随机打散；训练、验证、测试按时间滚动。  
- **分层评估**：按板块（主板/科创板/创业板）、流动性分位、市值分位、涨跌停状态分层报告。科创板涨跌幅比例20%且新股前5日不设涨跌幅限制，识别阈值需分板校准。citeturn6view2turn0search7  
- **数据泄露防护**：特征必须point-in-time；任一特征若用到未来成交/快照，自动判定为非法并阻断训练。  
- **可解释性**：对GBDT输出SHAP Top-N特征贡献，便于合规复核与策略解释。

#### 评估指标与报告格式（模板表）

| 报告字段 | 含义 | 示例 |
|---|---|---|
| dataset_span | 训练数据跨度 | 2021-01-01~2025-12-31 |
| universe | 标的范围 | 全市场 / 过滤ST |
| label_def | 弱标签定义版本 | wl_v3.2 |
| model_version | 模型版本 | gbdt_v12 |
| precision / recall / f1 | 分类指标 | 0.83 / 0.62 / 0.71 |
| AUC-ROC / PR-AUC | 曲线指标 | 0.89 / 0.41 |
| calibration | 校准度 | Brier=0.12 |
| latency_p95 | 单次推断延迟 | 35ms |
| drift_monitor | 漂移指标 | PSI=0.18 |

（注：AUC/PR-AUC等为模型评估必需字段；实际达标阈值在“验收标准”中定义。）

### 回测引擎模块

#### 回测设计规范（必须固化）

- **交易时段与机制**：需支持开盘集合竞价、连续竞价、收盘集合竞价与对应撤单规则；深市竞价交易时间与上交所撤单限制为必须内置的制度参数。citeturn5view1turn4search0  
- **T+1约束**：股票资产“T日买入无法当日卖出”的制度约束必须作为回测引擎硬规则，否则会系统性高估日内策略可实现收益；深交所研究文献明确讨论了T+1约束对交易行为与供需的影响。citeturn3search1  
- **涨跌幅与无涨跌幅期**：至少区分（主板±10%、科创/创业常态±20%、新股前若干日不设涨跌幅等）并在撮合与可成交性上体现。科创板规则示例：涨跌幅20%，新股前5个交易日不设涨跌幅。citeturn6view2turn0search7  
- **成本模型（默认值）**：  
  - 印花税：卖出端0.5‰（0.05%），来自“减半征收”与券商公示口径；citeturn0search2turn1search10  
  - 过户费：0.01‰双向；citeturn2search2  
  - 佣金：默认2bps双向（可配置）；  
  - 滑点：1–3bps（可按流动性状态动态上调）。  
- **成交仿真**：支持三档模式  
  - mid/收盘价近似（研究阶段）  
  - 买卖一吃单（基础可交易性）  
  - 盘口深度撮合（高精度，需快照/逐笔）  

#### 压力测试与分层（必做清单）

- 市场状态：高波动日、指数急跌日、连续涨跌停情形。  
- 标的分层：按流动性分位、市值分位、板块分位。  
- 信号分层：按“程序化强度分位/毒性分位/簿闪烁分位”分层收益与回撤。  

#### 回测结果表模板

| 策略名 | 信号 | 持有期 | 年化收益 | 夏普 | 最大回撤 | 胜率 | 换手 | 成本占比 | 备注 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| risk_filter_v1 | P(algo)>0.8回避 | 1日 |  |  |  |  | 低 |  | 风险过滤 |
| factor_timing_v2 | algo_intensity日频 | 5日 |  |  |  |  | 中 |  | 因子择时 |
| exec_opt_v1 | 毒性/闪烁调参 | — |  |  |  | — | — |  | 执行优化 |

#### 曲线图输出规范（示意）

```mermaid
xychart-beta
  title "回测输出示意：累计收益与回撤（模板）"
  x-axis ["t1","t2","t3","t4","t5","t6"]
  y-axis "累计收益" 0.9 --> 1.3
  line "累计收益" [1.00,1.01,1.00,1.05,1.08,1.10]
```

### 策略化信号接口模块

#### 信号类型（平台允许输出的“合规优先”信号）

- 风险过滤：程序化强度高/毒性高/簿闪烁高 → 降低被动挂单、降低参与率、延后执行（研究已指出毒性指标用于流动性供给风险评估）。citeturn7search3  
- 执行优化参数：参与率（POV）、限价层级、撤单节奏上限（受合规限额约束）。  
- 低频因子：把日内识别结果聚合为日频“风险因子/波动因子/拥挤度因子”，用于中低频组合风险管理。

#### Signal API（示例规范）

- 协议：REST（研究环境）+ gRPC（生产低延迟）；消息体JSON/Protobuf。
- 幂等键：request_id + model_version + ts_bucket。
- 签名：HMAC + mTLS（生产）。

**REST示例：**

- `POST /v1/signal/predict`
  - Input（JSON）：
    - `symbol`（string）
    - `ts`（RFC3339）
    - `features`（map<string,float>，可省略由服务端从特征库拉取）
    - `context`（board、session、limit_state等）
  - Output：
    - `risk_score`（0–1）
    - `algo_intensity_score`（0–1）
    - `toxicity_score`（0–1）
    - `explain_topk`（[{feature, contribution}]）
    - `policy_hint`（enum：ALLOW / THROTTLE / DEFER / BLOCK）

### 实时风控与合规模块

该模块是平台“必须可上线”的核心差异点：把监管要求翻译为机器可执行规则，并与交易系统联动拦截。

#### 合规规则输入来源

- 监管规定强调程序化交易报告、系统管理、监测与风险防控，并落实“先报告、后交易”。citeturn8view1turn5view0  
- 交易所实施细则对高频交易设定阈值，并对高频交易提出额外报告要求（如服务器所在地、测试报告、应急方案等）及差异化收费/监管安排。citeturn10view0turn9search1turn9search9  

#### 风控规则（必须实现的三层）

- **报备一致性层**：策略上线必须绑定“策略类型、执行方式、最高申报速率、单日最高申报笔数、软件名称/版本/开发主体”等字段；这些字段与监管报告口径一致。citeturn5view0  
- **交易行为阈值层**：  
  - 当账户维度触及高频判定阈值（如每秒/单日申报撤单笔数）时：  
    - 进入“高频模式”并强制“额外信息已归档”校验；否则阻断下单（生产默认）。citeturn10view0turn9search1  
  - 预警阈值：默认在法规定义的80%触发THROTTLE并告警（可配）。  
- **异常行为监控层**：对“瞬时申报速率异常、频繁瞬时撤单、频繁拉抬打压、短时间大额成交”进行实时检测；一旦触发严重等级，采取降频、暂停策略或切换安全模式。交易所明确对这些异常交易行为重点监控。citeturn9search9turn10view0turn9search0  

#### 风控输出

- pre-trade：允许/限流/延迟/阻断 + 原因码 + 证据片段指针  
- post-trade：事件归因、违规风险评分、需人工复核列表

### 监控告警与审计模块

#### 监控面板（必须）

- 数据面板：延迟、缺失率、乱序率、重复率、分区积压。  
- 模型面板：线上AUC proxy（以弱标签或漂移指标替代）、校准漂移、PSI/KS。  
- 交易面板：被拦截比例、降频次数、异常事件频次分布。  
- 合规面板：报备字段完整率、“高频模式”触发与处置记录。

#### 审计链（必须）

- 全链路追踪：signal_id → decision → order_request → broker_ack → trade/cancel → post-trade analysis。  
- 可回放：任一时间点可重放特征、模型版本、规则版本与最终动作。  
- 留痕材料自动打包：按合规官需求生成“策略变更单、风控参数、测试报告摘要、异常处置记录”。

## 非功能需求

### 性能与可用性

- 实时信号：p95 < 200ms（特征拉取+推断+风控决策），p99 < 500ms。  
- 可用性：核心在线链路（信号服务+风控网关）≥99.9%；数据与训练链路≥99.0%。  
- 弹性：支持按交易日开盘前自动扩容，收盘后缩容。

### 安全与权限

- 认证：OIDC/LDAP统一身份；生产环境强制mTLS。  
- 授权：RBAC+ABAC（见前文）。  
- 数据安全：逐笔数据与策略参数属敏感资产，需静态加密（KMS）与传输加密；落地审计访问日志。

### 合规与审计（强制）

- 报告字段与策略元数据必须可导出、可追溯、可校验；“先报告、后交易”要求需通过“上线门禁+风控拦截”在系统层强化。citeturn8view1turn5view0  
- 高频交易差异化要求（额外报告信息）需在系统中形成“资料归档清单+有效期+缺失阻断”。citeturn10view0turn9search1  

## 数据源清单与获取途径

（按“必须/可选”“付费/公开”标注；仅列出与本平台直接相关者）

| 数据源 | 类型 | 覆盖 | 获取方式 | 费用属性 | 备注 |
|---|---|---|---|---|---|
| entity["organization","中国证券监督管理委员会","china securities regulator"] | 规则/公告 | 程序化交易监管框架 | 官网公告/规则PDF | 公开 | 含管理规定与实施时间等citeturn8view1turn5view0 |
| entity["organization","上海证券交易所","stock exchange shanghai cn"] | 规则/交易制度 | 上市规则/交易规则/实施细则 | 官网规则库 | 公开 | 撤单限制、程序化实施细则等citeturn4search0turn9search0turn9search1 |
| entity["organization","深圳证券交易所","stock exchange shenzhen cn"] | 规则/交易制度 | 深市交易时间/程序化实施细则 | 官网规则PDF | 公开 | 交易时间、回转交易、HFT差异化收费等citeturn5view1turn10view0turn11view0 |
| entity["company","中国证券登记结算有限责任公司","securities depository china"] | 费用规则 | 过户费等 | 官网/权威媒体转引 | 公开 | 过户费下调至0.01‰双向的权威报道citeturn2search2 |
| entity["organization","财政部","china ministry of finance"] + entity["organization","国家税务总局","china tax authority"] | 税费规则 | 印花税政策 | 联合公告 | 公开 | 证券交易印花税“减半征收”citeturn0search2 |
| entity["company","Wind资讯","financial terminal china"] | 行情/基本面/事件 | 日线/因子/公司行动 | 商业订阅API | 付费 | 用于低频补充与复权因子 |
| entity["company","同花顺","financial data app china"] | 行情/资讯 | 低频/部分高频 | 商业订阅/终端导出 | 付费为主 | 视授权而定 |
| entity["company","DolphinDB","time-series database china"] | 工程参考/处理框架 | Level-2处理示例 | 官方文档 | 公开 | 文档示例提到沪深Level-2快照常见3秒10档citeturn7search10turn7search2 |
| LOBench（公开基准） | 订单簿公开数据集 | SZSE 2019部分股票 | GitHub/HF | 公开 | A股订单簿表示学习基准citeturn7search0turn7search4 |

## 部署架构、实施计划、成本与验收

### 部署架构与数据流

```mermaid
flowchart LR
  subgraph Ingest[数据接入层]
    A1[历史批量导入] --> B1[ODS数据湖]
    A2[实时流接入] --> B2[流式缓冲/队列]
  end

  subgraph Compute[计算与存储层]
    B1 --> C1[清洗对齐DWD]
    B2 --> C1
    C1 --> D1[特征计算Batch/Stream]
    D1 --> E1[Feature Store]
    C1 --> F1[Label & Event Store]
  end

  subgraph Model[模型层]
    E1 --> G1[训练编排]
    F1 --> G1
    G1 --> H1[Model Registry]
    H1 --> I1[在线推断服务]
  end

  subgraph Trade[交易与合规层]
    I1 --> J1[Signal API]
    J1 --> K1[风控合规网关]
    K1 --> L1[执行/下单系统]
    L1 --> M1[成交/撤单回流]
    M1 --> C1
    M1 --> N1[审计与监控]
    K1 --> N1
    I1 --> N1
  end
```

### 工程实施计划与里程碑（建议）

| 里程碑 | 周期（建议） | 人力（建议） | 关键交付物 | 验收点 |
|---|---:|---:|---|---|
| 需求冻结与合规评审 | 2–3周 | PM×1，合规×1，架构×1 | PRD v1.0、合规矩阵 | 合规模块清单通过 |
| 数据接入MVP | 4–6周 | 数据×2 | ODS/DWD、质量报表 | 缺失率<0.1%，可回补 |
| 特征库与弱标签MVP | 4–6周 | 研究×2，数据×1 | Feature Store、弱标签规则v1 | 可生成事件库并回放 |
| 训练评估流水线 | 4–8周 | 研究×2，MLOps×1 | 模型注册表、评估报表模板 | 评估报告自动生成 |
| 回测引擎与成本模型 | 4–8周 | 策略×1，研究×1 | 回测框架、制度/成本参数化 | T+1/集合竞价规则生效citeturn5view1turn4search0turn3search1 |
| 在线推断+风控网关 | 6–10周 | 后端×2，SRE×1，合规×1 | Signal API、风控规则引擎、审计链 | p95<200ms；拦截原因可追溯 |
| 生产灰度与上线 | 2–4周 | 全员 | Runbook、SLA、演练报告 | 99.9%可用性达标 |

### 成本估算表（区间，需按数据采购与规模校准）

| 成本项 | 规模假设 | 一次性成本 | 年度成本 | 备注 |
|---|---|---:|---:|---|
| Level-2历史数据 | 全市场/近5年/逐笔+快照 | 高（取决于授权） | 中-高 | 与券商/数据商/交易所体系采购有关 |
| 实时行情与交易回流 | 逐笔实时 | 中 | 中 | 通道费+行情费 |
| 存储 | 50–200TB | 中 | 中 | 含冗余与备份 |
| 计算 | 批+流+训练 | 中 | 中 | 训练可按需扩容 |
| 网络与安全 | 专线/加密/证书 | 中 | 低-中 | mTLS、KMS等 |
| 人员 | 8–12人团队 | — | 高 | PM/数据/后端/MLOps/SRE/合规 |
| 合规与审计 | 制度与第三方审计（可选） | 低-中 | 低-中 | 视内控要求 |

（注：交易所对“高频交易差异化收费/流量费/撤单费”等可能单独制定，可作为“成本模型更新”风险项，平台需支持费率热更新。citeturn10view0turn9search9）

### 风险与合规控制清单

- 报告管理风险：未履行“先报告后交易”、报告信息不完整或未及时变更。citeturn8view1turn5view0  
- 高频交易风险：触发高频认定阈值后未满足额外报告资料归档要求（服务器所在地、测试报告、应急方案等）。citeturn10view0turn9search1  
- 异常交易行为风险：策略输出导致或加剧“瞬时申报速率异常、频繁撤单、拉抬打压、短时间大额成交”等被重点监控的行为。citeturn9search9turn10view0  
- 数据与模型风险：弱标签偏差导致模型误判；概念漂移使线上风险评分失效。  
- 道德风险：将识别能力用于“反向诱导/操纵”设计（必须在产品层面禁止并审计）。  
- 合规对策：风控网关强制阈值、异常行为实时监控、审批门禁、全链路审计回放、紧急熔断。

### 验收标准与交付物清单

- 交付物：PRD、系统架构文档、数据字典、特征字典、弱标签规则库、模型训练与评估报告模板、回测规范与报告模板、风控规则库、审计报表模板、运维Runbook、灰度与演练报告。
- 验收标准（关键条目）：  
  - 数据：近1个月样本期内完整率≥99.9%，缺失可回补并自动出具缺失报告。  
  - 模型：在线推断p95<200ms；离线评估报告自动生成且包含Precision/Recall/AUC/PR-AUC/校准/分层结果。  
  - 回测：支持T+1/集合竞价/撤单限制/涨跌幅规则；成本模型可配置且默认包含0.5‰印花税与0.01‰过户费。citeturn5view1turn4search0turn0search2turn2search2  
  - 合规：所有下单必须经过风控网关并可追溯到策略元数据与报备字段；高频触发时额外资料缺失必须阻断。citeturn10view0turn8view1  

## 附录：关键参考文献与数据源链接清单

### 关键参考文献节选（用于设计依据）

- 程序化交易监管框架与“先报告、后交易”、报告信息要素。citeturn8view1turn5view0  
- 交易所实施细则/权威解读：异常交易行为重点监控、高频交易阈值与差异化监管安排。citeturn9search0turn9search9turn10view0turn11view0  
- 深市交易时间与回转交易规则（含收盘集合竞价时间段）。citeturn5view1  
- 上交所撤单限制（集合竞价阶段不接受撤单）。citeturn4search0  
- 科创板涨跌幅与前5日规则（用于分板回测与阈值校准）。citeturn6view2turn0search7  
- 成本：印花税减半征收公告、过户费下调至0.01‰双向的权威报道。citeturn0search2turn2search2  
- Level-2数据工程参考：沪深Level-2快照常见“3秒10档”工程语境与处理示例。citeturn7search10turn7search2  
- 流动性毒性VPIN（用于风险过滤与毒性评分）。citeturn7search3  
- 公开订单簿基准LOBench（用于序列表征与基线训练）。citeturn7search0turn7search4  

### 数据源链接清单（用户要求“链接”，故以代码块形式给出）

```text
监管规定与规则
- 证监会：证券市场程序化交易管理规定（试行）发布页（含PDF入口）
  https://www.csrc.gov.cn/csrc/c100028/c7480577/content.shtml
- 证监会：证券市场程序化交易管理规定（试行）PDF（示例镜像）
  https://www.csrc.gov.cn/ningxia/c104435/c7556824/7556824/files/%E9%99%84%E4%BB%B61%EF%BC%9A%E8%AF%81%E5%88%B8%E5%B8%82%E5%9C%BA%E7%A8%8B%E5%BA%8F%E5%8C%96%E4%BA%A4%E6%98%93%E7%AE%A1%E7%90%86%E8%A7%84%E5%AE%9A%EF%BC%88%E8%AF%95%E8%A1%8C%EF%BC%89.pdf
- 上交所：程序化交易管理实施细则（发布页/下载入口）
  https://www.sse.com.cn/lawandrules/sselawsrules2025/trade/universal/c/c_20250612_10781696.shtml
- 上交所：实施细则答记者问（解读与要点）
  https://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20250403_10776805.shtml
- 深交所：交易规则（交易时间、回转交易等）
  https://docs.static.szse.cn/www/disclosure/notice/W020180328432928783546.pdf
- 深交所：程序化交易管理实施细则（PDF）
  https://docs.static.szse.cn/www/lawrules/rule/trade/W020250403603802169453.pdf

税费与成本
- 财政部/税务总局：关于减半征收证券交易印花税的公告（站点镜像示例）
  https://guangdong.chinatax.gov.cn/gdsw/zjfg/2023-08/28/content_e433352eec0d4215ad7a8d8370d501b6.shtml
- 中国结算过户费下调（新华社报道）
  https://www.news.cn/2022-04/28/c_1128605983.htm

公开数据与工程参考
- LOBench（A股订单簿基准）GitHub
  https://github.com/Financial-Simulation-Lab/LOBench
- LOBench论文（arXiv）
  https://arxiv.org/abs/2505.02139
- DolphinDB：处理Level-2行情数据实例
  https://docs.dolphindb.cn/zh/tutorials/l2_stk_data_proc_2.html
- DolphinDB：基于逐笔合成高频Orderbook（含“3秒10档快照”语境）
  https://docs.dolphindb.com/zh/tutorials/orderBookSnapshotEngine_2.html
```

## 附录：示例API与代码片段

### 示例API（OpenAPI片段，示意）

```yaml
openapi: 3.0.3
info:
  title: AlgoFootprint Signal & Risk API
  version: 1.0.0
paths:
  /v1/signal/predict:
    post:
      summary: Predict risk / algo intensity and produce policy hint
      requestBody:
        required: true
        content:
          application/json:
            schema:
              type: object
              required: [symbol, ts]
              properties:
                symbol: {type: string, example: "600000.SH"}
                ts: {type: string, format: date-time}
                context:
                  type: object
                  properties:
                    board: {type: string, example: "main/star/chi_next"}
                    session: {type: string, example: "open_call/continuous/close_call"}
                    limit_state: {type: string, example: "normal/limit_up/limit_down"}
                features:
                  type: object
                  additionalProperties: {type: number}
      responses:
        "200":
          description: Prediction result
          content:
            application/json:
              schema:
                type: object
                properties:
                  request_id: {type: string}
                  model_version: {type: string}
                  risk_score: {type: number}
                  algo_intensity_score: {type: number}
                  toxicity_score: {type: number}
                  policy_hint: {type: string, enum: [ALLOW, THROTTLE, DEFER, BLOCK]}
                  explain_topk:
                    type: array
                    items:
                      type: object
                      properties:
                        feature: {type: string}
                        contribution: {type: number}
  /v1/risk/pretrade_check:
    post:
      summary: Pre-trade compliance and throttling check
      requestBody:
        required: true
        content:
          application/json:
            schema:
              type: object
              required: [account_id, order]
              properties:
                account_id: {type: string}
                strategy_id: {type: string}
                order:
                  type: object
                  required: [symbol, side, qty, price_type]
                  properties:
                    symbol: {type: string}
                    side: {type: string, enum: [BUY, SELL]}
                    qty: {type: integer}
                    price_type: {type: string, enum: [LIMIT, MARKET]}
      responses:
        "200":
          description: Decision
```

### 示例代码片段（pandas特征聚合 + 训练骨架）

```python
import pandas as pd
import numpy as np
from sklearn.model_selection import TimeSeriesSplit
from sklearn.metrics import roc_auc_score
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

def make_bar_features(df_orders: pd.DataFrame, df_trades: pd.DataFrame, bar_sec: int = 5) -> pd.DataFrame:
    """
    df_orders字段示例:
      ts(datetime64), is_cancel(bool), qty(float), side(+1/-1)
    df_trades字段示例:
      ts(datetime64), qty(float), aggressor_side(+1/-1)
    """
    df_orders = df_orders.copy()
    df_trades = df_trades.copy()
    df_orders["bar_ts"] = df_orders["ts"].dt.floor(f"{bar_sec}S")
    df_trades["bar_ts"] = df_trades["ts"].dt.floor(f"{bar_sec}S")

    g = df_orders.groupby("bar_ts")
    feat = g.agg(
        n_orders=("ts", "count"),
        n_cancel=("is_cancel", "sum"),
        avg_qty=("qty", "mean"),
    ).fillna(0)
    feat["msg_per_sec"] = feat["n_orders"] / bar_sec
    feat["cancel_rate"] = feat["n_cancel"] / feat["n_orders"].replace(0, np.nan)
    feat["cancel_rate"] = feat["cancel_rate"].fillna(0)

    tg = df_trades.groupby("bar_ts")
    vol = tg["qty"].sum().rename("vol")
    signed_vol = tg.apply(lambda x: (x["qty"] * x["aggressor_side"]).sum()).rename("signed_vol")
    feat = feat.join(vol, how="outer").join(signed_vol, how="outer").fillna(0)
    feat["trade_imbalance"] = feat["signed_vol"] / feat["vol"].replace(0, np.nan)
    feat["trade_imbalance"] = feat["trade_imbalance"].fillna(0)
    return feat.sort_index()

def train_baseline_detector(feat: pd.DataFrame, y_weak: pd.Series):
    X = feat[["msg_per_sec", "cancel_rate", "trade_imbalance"]].values
    y = y_weak.astype(int).values

    model = Pipeline([
        ("scaler", StandardScaler()),
        ("clf", LogisticRegression(max_iter=1000, class_weight="balanced"))
    ])

    tscv = TimeSeriesSplit(n_splits=5)
    aucs = []
    for tr, te in tscv.split(X):
        model.fit(X[tr], y[tr])
        p = model.predict_proba(X[te])[:, 1]
        aucs.append(roc_auc_score(y[te], p))

    return model, float(np.mean(aucs)), float(np.std(aucs))
```

### backtrader骨架（T+1约束与成本占位）

```python
import backtrader as bt

class AlgoFootprintStrategy(bt.Strategy):
    params = dict(
        risk_score_threshold=0.8,
        commission_bps=2.0,          # 默认2bps，可改
        stamp_duty_bps=5.0,          # 默认0.5‰=5bps，仅卖出收
        slippage_bps=2.0,            # 默认2bps
    )

    def __init__(self):
        # 外部信号接入占位：可从文件/数据库/HTTP拉取
        self.risk_score = dict()  # key: datetime -> score

    def next(self):
        dt = self.data.datetime.datetime(0)
        score = self.risk_score.get(dt, 0.0)

        # 示例：风险过滤，不在高风险窗口开仓
        if not self.position and score < self.p.risk_score_threshold:
            self.buy(size=100)

        # 注意：A股股票T+1约束需在执行层/回测引擎层实现；
        # backtrader默认不限制当日回转，需自定义Broker/Order机制或在信号生成层规避。

cerebro = bt.Cerebro()
# 佣金/滑点/印花税建议在Broker扩展中精确实现，此处仅骨架占位
```