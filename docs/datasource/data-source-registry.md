---
title: "data-source-registry.md"
---

<!-- 已于 2026-08-20 退役：StockDB 公共 MCP 全链路已下线，不再接入 q-hunter 主链。保留正文供历史追溯。 -->

# 数据源全景登记表

更新时间：2026-08-13

> 本文记录系统当前实际消费的数据源链路、缓存、入口、字段契约和降级边界；数据源状态只以 qh 环境实测为准。
> 2026-08-13 qh 已读回 policy/source cooldown、分层可观测、Eastmoney 三条 fallback 与生产持久状态。在线 MCP 组件必须原样报告 `unknown/degraded/blocked`，不得据 observe HTTP 200 推断 healthy；全局页面把 `unknown/degraded` 归为上游观察，`blocked` 仅在 `main_chain_fallback.protected=false` 时升级主链风险。
>
> 当前策略相关状态：
>
> - `northbound_flow`：北向双源已退役，策略 `status=DISABLED`；provider/因子仅作为软依赖兼容能力保留。
> - `index_rebalance`：已启用。StockDB MCP 月末成分 diff 写入 `index_constituent_events`，经事件链确定性评分消费。
> - 4 个 tick 策略：已启用并进入模拟盘盘中链；`ITickProvider` 为 StockDB MCP 优先、Eastmoney 当日逐笔 fallback，统一由 `TickDataCoordinator`
>   进行预算、缓存、新鲜度、generation 轮转、failure-domain 隔离与 source cooldown，缺数 fail-closed；能力已接入不代表 MCP 上游当前健康。
>
> 与本文件配套阅读：`data-source-blocklist.md` 记录已下线/不接入/验真失败的数据源；
> `free-stockdb-datasource-api.md` 记录本地 StockDB 与在线 MCP 的实测契约。

> **2026-05-06 起 `AkshareProvider` 已按数据维度拆为 1 base + 4 sub-provider**：
> `akshare_provider_base.py`（共享缓存 / 熔断器 / 重试 / HTTP helper / symbol 转换）
> + `akshare_bars_provider.py`（日线 / 分钟线 / 交易日历 / 指数成分变更）
> + `akshare_market_flow_provider.py`（北向 / 龙虎榜 / 公告 / 行业板块映射 / 板块成分 / 已下线资金流与宽度兼容签名）
> + `akshare_security_master_provider.py`（A 股列表 / 个股股本 / 业务基础信息 / 股东高管变动 / 业绩预测 / daily_basic 估值）
> + `akshare_sector_provider.py`（同花顺概念板块 / 业绩预告 / 财报预约）。
    > 调用方实例化方式不变（仍 `AkshareProvider()`），访问改走子属性 `provider.bars` / `provider.market_flow` /
    `provider.security_master` / `provider.sector`；各方法签名 / 返回结构 / 缓存 key / TTL
    与拆分前完全一致。本登记表中的「代码入口」列已按新文件归属更新。

---

## 一、各维度数据使用链路

### 1. 日线 OHLCV

| 项目       | 说明                                                                                            |
|----------|-----------------------------------------------------------------------------------------------|
| 主数据源     | AkShare`stock_zh_a_daily`（新浪源）                                                                |
| Fallback | GM bridge 的 `adjust=0/1/2` 分别为不复权/前复权/后复权。入口先将既有支持的字符串日期格式（`YYYY-MM-DD` / `YYYYMMDD`，不宣称支持 `date` 实例）统一归一为 `YYYY-MM-DD`，再统一传给日历、缓存、GM（严格 `YYYY-MM-DD 00:00:00`/`23:59:59`）与 StockDB（新浪仍传 `YYYYMMDD`）。冷取与部分缓存缺口采用同一覆盖口径：先取新浪序列；若交易日历确认缺日（或新浪失败），按整段请求 GM，不逐日混拼（未复权窄区间增量 GM 失败不得跳过不同范围的整段 GM 回退，且增量回退透传同区间已验证日历避免已完整覆盖却误报日历不可验证）；备源须保留已有规范日期且能补到缺口，GM 失败或不满足覆盖条件时再整段请求 StockDB 兜底（raw 或 `hfq=raw×cum`，全失败时不拿陈旧部分缓存冒充当日报价）；三源均缺日则保留真实不完整新浪序列并标 `DEGRADED` 与 `missing_trade_dates`（不将完整备源或仅缺非价格字段误标停牌）。确认纯休市区间时单票与批量均零价格上游返回 `MISSING_DATA`（批量先查日历再决定是否拉 StockDB 截面，并将确认休市与未知日历分开）。GM 复权标 `DEGRADED`，缺非价格字段可用 StockDB 补 `turnover_rate` / `amplitude` / `pct_change`；见 `free-stockdb-datasource-api.md`。 |
| 缓存/落库 | 进程内 TTL → Redis → API。复权共享 Redis 只存新浪序列（`daily:{symbol}:{adjust}:sina-v2`），未复权数据单独缓存（`daily:{symbol}:`）；两种共享键写入均采用乐观并发合并（`WATCH`/`MULTI`）并原子递增同 Hash 内的发布版本号 `rev`，且在 `WATCH` 集合中同时绑定产生本次日历决定的共享日历版本键（`static:trade_calendar_{exchange}`/`:rev` 与 `trade_cal:gm_prev:{exchange}`/`:rev`）——若在真实提交前共享日历版本已变更则直接中止本次 `HSET` 并退回外层从原始未裁输入按新日历重算（绝不把旧待写字节按新版本原封重试）；增量拉取**仅把本轮真正从规范上游新抓取的行**写入合并、严禁将读取的旧缓存历史冒充新行再发布；提交合并或锁内规范对账替换交付帧后，须基于**最终实际交付帧与绑定已验证日历**统一重算覆盖标识、`missing_trade_dates`、状态与降级理由（仅清除已不再成立的缺日/日历未验证降级理由，保留真实备源或其他降级，绝不把完整帧与旧缺日元数据自相矛盾地写入缓存）。进程内日线内存缓存同时绑定真实生成该内容时的日历版本与该标的/复权模式发布版本令牌（值与版本标签在同一锁下原子同进同出，绝不用事后另读的新版本为旧数据背书）；任一方版本变化时下次业务请求即刻失效旧内存命中并读回最新共享内容（单票在慢价格 I/O 返回后及向调用方交付或写入 Redis/PG/内存前须复核当前生效日历版本，批量预加载在截面与 worker 价格 I/O 结束后、汇总统计及批量 PG 同步前后同样按批复核最终日历版本，不随标的数线性放大——批内为所有请求标的保留同源未按旧日历裁过的原始帧（含被旧日历裁为空帧但确有源行的标的与“确实无数据”的区分，连同来源、复权、可共享持久化范围及已写日期，材料不足时仅重取真正受影响标的，避免整批重打远端）；若在途期间日历已修订为纯休市则当次直接返回 `verified_holiday`/零行且零写入，若缩减或重开有效日期集则批末按同一份最终生效日历统一重裁整批交付、缺日与降级摘要——规范新浪后复权在批末**仅补写本次新获准且尚未发布的新增有效日行**（并在 Redis `WATCH`/`MULTI` 合并时保留其他发布者已提交的重叠日最新规范价量，绝不用批内旧帧覆盖他进程已更正的同日行情，亦不禁止真正的新同日更正），且整批首回、内存缓存版本标签与批量 PG 同步统一采用该次原子合并后的实际规范帧（绝不将事后另读的新令牌贴到旧帧上）；此前因旧日历被裁为零行的有效源标的（如仅含重开日一行）在重开后首批即恢复交付、入库并准确报告其余缺失交易日，GM/StockDB 整段备源保留原始 `source`/`DEGRADED` 且仍不写 PG/共享日线 Redis，绝不把已按旧日历裁过的备源帧贴新版本标签冒充完整或用改计数代替补行，且返回帧、内存缓存与持久化对账结果保持一致。严格区分【整窗覆盖是否可证】与【窗内交易所级已证实的休市间隔、开市日与相邻关系】：凡当前请求区间存在已证实完整交易日历，或虽外沿日历未知（整窗标 `calendar_unverified`/批量 `unverified`，既不标完整也不将未知外沿当休市）但窗内已有交易所级已证休市间隔/开市日/相邻对时，冷取新浪、既有缓存命中及补写 PG、增量合并/回读（含重开后按窗内已证开市日补缺）与整段 GM/StockDB 备源在单票与批量入口均统一按同一已生效日历事实过滤实际交付帧与本次可写帧，绝不将已证休市日行交给策略或新写入 Redis/PG（不删除早前合法缓存，也不清洗存量历史行或先写再删；盘中真实 tick 策略历史视图将**备池准备**与**逐票消费**严格分离：在**每轮候选池准备入口**通过单次批量管道统一采样当前已发布的交易所日历版本与整池各标的规范后复权行情版本令牌，并在冻结交付本轮前按同一有效日历完成受影响标的准备（除轻量批量查 PG 外，仅对实际缺库、尾日滞后、已证重开日缺行或需走只读备源的受影响标的按既有来源顺序补齐，并优先处理持仓；在实际启动每一笔可跳过的非持仓慢补取前，含准备期间因日历变化触发的二次收敛，均以同一周期起点、真实剩余时间与既有负载守卫 `should_continue_candidate_loop` 逐项核对 10 秒委托收尾预留——持仓照常准备，非持仓预算不足时不再启动新的外源查取并保留既有 `deadline_reserved_for_orders` 部分评估标记，且将“本轮因预算延后未准备”与“上游确无行情”严格区分，既不把延后标的缓存为空数据阻断下一充足轮恢复，也不把慢 I/O 移回逐票消费；只读 GM/StockDB 备源与空结果仅使用有界短内存 TTL，绝不冻结全天，亦绝不写入 PG 或共享日线 Redis；绝不为无行情标的制造记录或整池重打远端；若备池准备期间共享日历变化，则在开始消费前统一选定最终有效版本），再将该时刻生成的只读视图冻结交付本轮全部标的遍历消费（冻结池交付后，逐票构帧仅复制已准备的历史并按当日快照追加，同一轮内所有股票共用同一份日历与价量视图，消费期零 Redis/PG/外部数据源请求；后续新发布的日历或同日价量更正于下一轮备池入口生效；无池独立调用仍走既有单票取价与日历入口）——版本未变且短 TTL 未过期时直接复用缓存（稳定全 PG 热池与稳定只读备源热池下 Redis 往返数均近似恒定、不随池规模线性放大）；仅对行情版本变化的标的增量重读 PG 并逐一对齐策略消费的全部 7 个持久源字段（`open`/`high`/`low`/`close`/`volume`/`amount`/`turnover_rate`，不含 PG 派生三列或辅助列）与规范 `sina-v2` 实际内容一致后才登记新版本令牌，且同步记录该版本下实际已核验的可见日期集合（旧日历下被休市隐藏而未核验的日期绝不得借其他日期的核验盖章；当交易日重开使可见范围扩大且包含此前未核验的原始行时，仅针对受影响标的在首次备池重读 PG 并对齐全部 7 个源字段——若此时 PG 仍未追平同样不认领新版本，待 PG 追平后下一轮自动重载并与冷进程一致，保留 PG 暂写失败时的后续恢复语义，不把未经规范证明的数据当 PG 基准）；日历版本变化时从保留的原始历史帧（仅当本次可见日期均已核验）或受影响重读/补齐结果重新投影有效交易日，仅对同新浪后复权基准且前收证据成立的相邻日重算 `pct_change`/`amplitude`/`change`，绝不把来源不明的存量价盲目当同一基准，亦不把已裁旧帧换标签冒充重开日，同时保持原 PG/Redis 存量行不删、当日快照正常追加；窗内已证相邻的同基准前收正常用于 PG/盘中单日派生，真正重新开市后恢复对应日期并重算派生；无任何事实证明时保留全部可用行情并标 `calendar_unverified`，绝不将未知当休市）。`daily_bars` 无复权维度，仅写新浪基准的后复权价，并以规范 `sina-v2` Redis 的最近一次提交作为同日价量的单一规范发布顺序：分段写入先在事务外更新 `sina-v2` 并解析邻日，再在逐证券 PG 事务级咨询锁（`pg_advisory_xact_lock`，持锁期间零外部行情/日历慢请求）内先核对当前已发布的共享日历版本，并在真实可阻塞 DML（`INSERT`/`UPDATE`）执行完成、事务仍可整体回滚且调用 `commit()` 前再次以产生本次决定的已发布日历版本结算（等锁或 DML 阻塞期间若日历已变则直接 `rollback` 放弃整笔旧写、不记同步成功，退出 PG 锁后再重算实际可写行与最终交付；派生撤销与跨长假邻日延迟补派生事务采用同一提交前结算规则；这是利用仍可回滚的 PG 事务对照已发布日历事实做提交前结算，而非宣称 Redis 与 PG 之间的分布式原子提交，亦不新增全局锁、表锁或迁移），再将待写行与 `sina-v2` 最新规范快照对齐，避免旧快照倒写 PG 造成双存储分歧；请求内显式改价（`close`/`high`/`low` 变动）但缺可信同源前邻时清空受影响旧派生列（未改价时保留既有有效值、零改写）；当已证实的交易日历明确推翻某日既有“前一交易日”且该前交易日在规范来源确已缺失时，无论本次是否改由整段 GM/StockDB 备源返回内存帧，均须将“返回何种整段备源”与“撤销规范库中已证伪的单日派生”解耦：严禁将备源价量写入 PG/Redis，同时在逐证券咨询锁内复核 PG 确无该前交易日（防晚到缺日声明清掉同伴刚补齐的有效派生）后，仅对本次请求内无权威前价支撑的该日针对性撤销失效旧派生列为 `NULL`（后续补回缺失日后自动重算，绝不把两日累计涨跌冒充单日涨跌，亦不触碰基础价量、请求外无关行或有独立来源的有效指标）；派生列（`pct_change`/`amplitude`/`change`）仅依据可证明的相邻前交易日（含宽窗内交易所级已证实的局部相邻对）与可归属同一新浪后复权基准的邻行价格计算（绝不凭 PG 日期相邻、正值或跌幅阈值猜价基，未知时留空不造假涨跌、不触碰请求外未验证旧行）；后继日补派生只用派生列专用 `UPDATE`（附价核对条件），不回写未请求的 OHLC/量额基础列；健康 GM 主日历返回的已证完整窗口同时记录相邻交易日对供锁内无网络复检，跨长假并发发现未缓存邻日时先释放 DB 锁再外部核验并二次加锁仅补派生。内存落库追踪器按“标的 + 日期 + 对应规范发布版本令牌”区分已落库版本、相邻派生完备与缺日撤销状态：当同日规范价量发布新版本（如他进程写 PG 只读失败 SQLSTATE 25006 或仅写缓存后），热进程在可写条件下对新版本做有界单票/批量对账并在确认一致或成功提交后才登记该新版本（失败不记、可重试；未变版本或已一致时零重写、保持 `xmin` 不变；显式 `persist_to_db=False` 仍不写 PG）。交易日历同批/同区间共享单次判定（含未知状态）并以单飞锁 + 有界短 TTL（60s）缓存降级/未验证结果，避免按股票线性倍增请求；Redis 静态日历（`static:trade_calendar_{exchange}`）以 `WATCH`/`MULTI` 乐观并发合并重叠或无缝衔接（间隔 ≤1 自然日）的兼容源更新（重叠区以新纠偏、区外保留既有历史，双进程向两端并发扩展不丢已提交日期；不相连片段绝不强拼），每次变更原子递增共享发布版本号（`static:trade_calendar_{exchange}:rev`）并由本次原子提交直接返回对应提交版本（绝不事后另读新版本贴到旧日历内容上）；主源 GM 已返回的正面交易日证据在本进程内持久约束静态缓存、新刷新的次源（新浪）与已缓存的宽窗/相邻交易日对：按“整份快照能否写入静态缓存”与“当前请求窗口或相邻对是否可信”分层判定——新拉次源只要在全快照范围内遗漏主源已证实交易日就不得覆写 Redis 静态日历；而查询当前区间 `[start, end]` 时仅以落入该请求区间内的主源正面交易日判定当前窗口矛盾（区间外历史缺日不得令已覆盖且无矛盾的近期窗口如 `[06, 09]` 失效，但含该缺日的区间仍不可声明完整）。凡当前窗口或已缓存相邻对遗漏主源已证实交易日，立即拒收/失效该矛盾条目与被证伪相邻对（同一静态版本下绝不同时承认相互矛盾的前邻，如 `05→09` 与 `06→09`；不标为 `OK`/`coverage_complete=True`），回退至主源局部 `DEGRADED` 证据供窄窗邻接证明（不覆写全局静态日历，不猜节假日）。将“整次请求区间是否可证完整”与“本次非空主源 GM 回包实际证实的交易日与相邻区间”明确分离：主源空响应不推翻任何已有事实；单个日期仅证实该日开市（不猜前日/后日，也不得由此造出整段完整日历）；多日片段仅在其实际可证首尾 `[first, last]` 内证实所含交易日与相邻关系（不跨越未证区域，也不以某只股票有无行情当日历证明）。无论单日、宽窗残段还是完整覆盖，所有非空主源 GM 回包均在发慢请求前分配独立递增观察序号（`trade_cal:gm_prev:{exchange}:obs_seq`），并统一进入同一处 `WATCH`/`MULTI` 原子发布与冲突裁决（业务键 `trade_cal:gm_prev:{exchange}` 同存 `prev_by_target` 与 `verified_dates`，业务版本 `:rev` 与确认顺序元数据 `:pair_seq` 内 `pair_seq`/`date_seq`/`removed_seq` 分离存储，最多保留最近 512 个目标交易日及对应有界日期集）：提交时在同一次 `WATCH` 事务内对点事实、新增边与改写边均按观察序号实施统一区间一致性裁决——任意相邻边既确认两端点开市也断言中间休市，较早观察序号的点或边绝不可跨越、推翻或删除较晚确认的开市日或休市空隙（防止拼出分叉、休市误写或旧残段滞留），同时逐项保留同包内无冲突扩展；较晚相容的同内容再确认不改写业务键、不推进业务版本 `:rev`，但仍推进顺序元数据阻断更早冲突回包；较晚相反的同源有效修订可纠正旧断言（真正后发的单日开市可打破并移除旧空隙边同时共享该日开市且不猜邻日，真正后发的局部或完整区间可纠正前日或移除旧开市点）；被驳回的旧单日、旧残段或旧区间严禁登记进本进程正证集合、降级缓存或相邻对（同时清除本进程正证中已被最新共享休市空隙证伪的旧点），而改用同一原子观察的最新已证共享事实或如实降级；参与本进程正证、邻接与区间缓存的数据和业务版本令牌必须来自同一次原子提交或“数据+令牌”同读事务观察，严禁将旧提交内容补贴事后另读的新版本令牌；绝不将主源局部片段写入全量 `static:trade_calendar_{exchange}`，绝不共享不同证券的收盘价，陈旧次源或主源无响应不可覆盖已证共享事实，且业务版本令牌纳入跨进程日历修订感知。在当前请求区间内，先处理真正更新且完整的主源修订，随后只要已共享的相连主源相邻证明可完整覆盖该区间且未被本次新鲜主源证据推翻，即优先选用该完整主源链（不得因实时 GM 只返残缺子段或静态/新取次源只返不完整前缀而退化为“日历未知”），并同时作为漏日与多余日（落入主源已证间隔内）的矛盾约束（单组证明亦约束其有效子区间；不相连或超出证明端点的部分仍按既有路径核验、绝不猜全；对无矛盾次源仍保留区间扩展能力且不覆写全量静态日历），将准确日历交给既有单票/批量缺日识别与失效单日派生撤销流程。相邻交易日对索引采用按日期哈希与有序二分查找，且静态/次源命中仅登记请求窗口及边界相关的相邻对，避免在持锁时对全量历史日历做平方级遍历。覆盖状态明确区分 `verified_complete` / `known_missing_dates` / `calendar_unverified`，日历不可验证不出成 `OK` 且不用 4h 正常 TTL 锁住故障（短 TTL + 日历恢复后重验，降级备源与缺日结果亦用有界短内存 TTL），并把覆盖汇总与受影响标的传至日级运行可见输出（`session.input_manifest["daily_bars_runtime"]` 与 `daily_perf`，不改变 `ok` 可用帧语义、不新增交易门）。GM 复权、StockDB 整段价格兜底和当日等比延伸只供本次区间内存使用。StockDB 换手百分数按 100 换算为小数比例。订单日级取价只用未复权价并严格对齐目标交易日：昨收与卖出最近日线回退共用同一相邻交易日判定——优先消费交易所级跨进程已证完整主源前一交易日映射（先于旧宽窗缓存与按标的查未复权缓存捷径），一旦存在该权威主源证明即直接按当前标的精确拉取那一天未复权收盘，绝不允许本股其他旧报价或旧静态日历以“离今天更近”为由改写（Redis 未命中走既有 `get_daily_bars` 单日路径；无该日收盘时返回 `None`，绝不退回前一天或借用其他证券价格）；仅当无共享主源证明时才沿用既有局部日历证明与更近未复权候选重验路径（绝不以“存在一根报价”代替交易日证明，不被更早期 30/10 天覆盖缺失或区间外历史缺日压掉，跨周末/长假均由日历证实、禁止猜节假日；不依赖当日收盘发布，无法证明时返回 `None` 并保留既有无昨收政策，不新增交易门；内部均价/市值推导卖出报价按分四舍五入且不改原持仓成本与归因）。历史缓存不清库，PG 旧异常未自动回补。 |
| 代码入口     | `akshare_bars_provider.py:BarsProvider.get_daily_bars`（facade `provider.bars.get_daily_bars`） |
| 消费方      | 全部策略因子计算（技术指标、价量、动量等）                                                                         |

复权缓存隔离、GM 参数订正和委托按上一交易日未复权收盘取价已随 R18 于 2026-11-30 发布，并经运行容器和自然委托独立验收。未回补历史行情：已核实的 17 根异常行与发布前内容、行版本一致，不是发布后新增，也不能标为已修复。证据与独立窗口见[下单行为修正方案 §3.9.3](../harness/paper-trading-order-behavior-correction-plan-20260831.md)。

### 2. 盘中实时行情

| 项目       | 说明                                                                                                                                              |
|----------|-------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | gmtrade bridge`/quotes/snapshot` 主路径 + 新浪 HTTP 批量预取 + 腾讯 HTTP 批量补齐                                                                              |
| Fallback | 非持仓候选池盘中预取不再走 PyTDX 批量 quote；单标的读取仍可用 pytdx 兜底补齐 `last_price` / `prev_close`，`turnover_rate` 仅在已命中 PyTDX 流通股本缓存时自算，缺失/超时不阻断盘中执行                 |
| 缓存层级     | 新浪批量预取 → 腾讯批量补齐；bridge 侧带短熔断。2026-05-11 qh 现网起，盘中候选池快照预取已移除 PyTDX 批量 quote / 流通股本预取，避免大候选池下阻塞整轮 tick                                            |
| 代码入口     | `realtime_market.py:get_snapshot`                                                                                                               |
| 消费方      | 盘中策略评估、板块统计涨跌幅计算                                                                                                                                |
| 备注       | 2026-04-29 qh 盘中复测确认东财`ulist.np/get` 仍 `RemoteDisconnected`，已从实时快照 fallback 链路移除（详见 `data-source-blocklist.md`）；`stock_zh_a_spot_em` 仍保留为不可用告警项 |

### 2.1 逐笔 tick（模拟盘受控链路）

| 项目 | 说明 |
|---|---|
| 数据源 | StockDB 在线 MCP `get_ticks` 优先；失败/不可用时 Eastmoney `stock/details/get` 仅当日 fallback；均不经 gmtrade_bridge，不替代实时行情快照主链 |
| 代码入口 | `TickDataCoordinator → ITickProvider.get_tick_data` → tick 专属 `StockDBMcpProvider(failure_domain="tick")` / `EastmoneyQuoteClient.fetch_tick_details` |
| 缓存与预算 | 协调器生产配置：正缓存 90s、负缓存 120s、300 次/周期、72000 次/日、远程窗口预算 25s、预取 4 线程；MCP provider 另有独立 `stockdb_mcp_tick_daily_budget=2880`，该预算不限制 Eastmoney fallback；generation 按已尝试推进并裁剪离开运行池的标的 |
| 新鲜度 | 目标日为今日时，最新 tick 相对 CST now 滞后 >15 分钟即 MISSING_DATA；正缓存命中仍重检 |
| 超时与隔离 | 请求级 timeout=4s、`max_retries=0`；tick 与 metadata/index/billboard/valuation/money_flow 等镜像 domain 的熔断、policy/429 冷却和 pacing 隔离；tick 日预算独立计数，最小间隔共享；source cooldown 内不换 symbol 放大、不增协调器远程计数 |
| 字段契约 | StockDB：`volume` 为日内累计成交量，ABR 按时间排序后固定 `diff().clip(lower=0)`；Eastmoney：`trade_volume` 为单笔量、`volume` 为累计量、`bs=1/2/4` 为主动买/主动卖/中性或集合竞价，ABR 剔除 `bs=4` 后按真实方向计算；禁止形态猜测或按笔数替代 |
| 消费方 | `impact_sweep_recovery`、`liquidity_crash_recovery`、`intraday_execution_follow`、`liquidity_toxicity_alert` |
| 降级 | policy_denied/source cooldown、超时、错误、陈旧、预算耗尽或轮转未覆盖 → 相关策略 MISSING_DATA；load guard 与上游冷却分层报告，不写生产行情表、不抛主链 |

### 3. 5 分钟线

| 项目      | 说明                                                                                                                                                                                                                                   |
|---------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 盘中路径    | `realtime_market.py:get_minute_bars`：GM Provider（经 gmtrade bridge 获取分钟线） → pytdx → BaoStock`query_history_k_data_plus`                                                                                                               |
| 日级模拟盘路径 | `baostock_provider.py:get_minute_bars`：先读 `minute_bars` 缓存表 → GM Provider → BaoStock`query_history_k_data_plus`，不经过 pytdx（2026-05-08：backtest 全链路已下线，此路径仅服务 paper_trading 每日收盘决策与分钟线预下载；详见 `docs/common/architecture.md` 顶部"系统范围说明"） |
| 持久化     | `minute_bars` 表缓存（读取命中后直接返回；GM / BaoStock 命中后写回）                                                                                                                                                                                     |
| StockDB 状态 | 原始 1m **可读**（`MINUTE_FALLBACK` 默认 true）；写库关。shadow **仅** `/free-stockdb-upgrade-observe` 或 `/api/system/stockdb-upgrade-observe` 手动触发（warmup 不自动采样）。覆盖率未达 99% 前 `ready_for_minute_write` 必须 false                                                                 |
| 消费方     | hidden_accumulation、high_distribution_divergence、machine_oscillation_harvest                                                                                                                                                         |

### 4. 北向资金（标的级）

| 项目       | 说明                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
|----------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare`stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")`                                                                                                                                                                                                                                                                                                                                                                                                  |
| Fallback | 无                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| 缓存层级     | 进程内内存缓存 4h，不写磁盘 / 不走 Redis（避免陈旧快照被持久化）；MISSING_DATA 走 15 分钟短缓存                                                                                                                                                                                                                                                                                                                                                                                                    |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_northbound_holdings_today_rank`（facade `provider.market_flow.get_northbound_holdings_today_rank`），熔断器`akshare_provider_base.py:northbound_holdings_today_breaker`                                                                                                                                                                                                                                         |
| 消费方      | northbound_flow 策略；横向分位预聚合 `_build_cross_section_factors` 中 `northbound_flow` base                                                                                                                                                                                                                                                                                                                                                                                |
| 备注       | 字段语义：`今日增持估计-市值`（万元，正=净买入估算 / 负=净卖出）；返回包含 `代码 / 日期 / 今日增持估计-市值`，code 取 6 位 zfill。**事实可用性 ≈ 0**：实测 AkShare 该接口长期返回 2024-08-16 历史快照（lag_days≈600+），provider 内置 7 天 lag 阈值，超过阈值自动降级为 `MISSING_DATA(snapshot_lag_too_large)`，因此 `northbound_flow` 因子在主链上保持 unavailable，相关策略横向分位不可用时 fallback 到 legacy_score。替代源验真失败清单（Eastmoney `RPT_MUTUAL_STOCK_NORTHSTA` / `RPT_MUTUAL_HOLDSTOCKNORTH_STA`、雪球北向、HKEX、中证等）详见 `data-source-blocklist.md`。当前不得去掉 provider 7 天 lag 阈值。 |

### 5. 北向资金（总量级）

| 项目       | 说明                                                                                                                          |
|----------|-----------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare`stock_hsgt_hist_em(symbol="北向资金")`                                                                                  |
| Fallback | 无                                                                                                                           |
| 缓存层级     | 进程内缓存                                                                                                                       |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_northbound_flow`（facade `provider.market_flow.get_northbound_flow`） |
| 消费方      | 当前未接入 `northbound_flow` 因子；仅保留 provider 能力。2026-08-13 qh 复测：接口 status=OK 但当日成交净买额/买入成交额/卖出成交额/历史累计净买额/当日资金流入/当日余额/持股市值字段全 NaN，仅领涨股与沪深300有值，不可作为市场级资金背景数据                                                                     |

### 6. 龙虎榜

| 项目       | 说明                                                                                                                                                                                                 |
|----------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare`stock_lhb_detail_em` → 标准化处理                                                                                                                                                               |
| Fallback | Eastmoney `RPT_DAILYBILLBOARD_DETAILS` 直连同源兜底，统一经 `EastmoneyQuoteClient.fetch_datacenter_report` 完整分页，并保留 `dragon_tiger_eastmoney_breaker` 调用侧熔断；AkShare 异常 / 熔断开 / 返回空时低频触发，盘后预热 Redis 静态缓存、盘中只读 |
| 缓存层级     | 进程内缓存 → Redis 静态缓存（7 天 TTL）/ 盘中按 trade_date 缓存（T-1 静态数据）/ 30 分钟短熔断                                                                                                                                 |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_dragon_tiger_standardized`（facade `provider.market_flow.get_dragon_tiger_standardized`），熔断器`akshare_provider_base.py:dragon_tiger_breaker` |
| 消费方      | dragon_tiger 策略、板块统计龙头评分                                                                                                                                                                           |
| 备注       | AkShare 仍为正式主源。2026-08-13 qh 已由 Eastmoney 三报表镜像写入 57 条 ALL + 285 条 buy + 285 条 sell，共 627 行；修复同名“机构专用”静默折叠后唯一身份为 `(symbol, trade_date, abnormal_code, direction, rank)`。当日与 AkShare 22 个重叠标的金额平均相对差 0，单位验证通过 1/5 日；连续 5 个交易日比对达标前仍禁止切 `stockdb_mcp_billboard_prefer_mirror=true`。 |

### 7. 公告事件

| 项目       | 说明                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
|----------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | 巨潮 CnInfo API（`cninfo_provider.py:query_announcements`）                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| Fallback | 单标的 `fetch_events` 无巨潮事件时回退 AkShare`stock_notice_report`；全市场 `fetch_market_events` 在 CnInfo szse 列失败 / 分页截断（DEGRADED / error_columns / empty_columns / pages_per_column 截断）时由深交所 SZSE `annList` 补充（`szse_announcement_provider.py`）；非新增覆盖维度、与巨潮同源兜底                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| 缓存层级     | 内存 TTL 缓存 / 盘中按 trade_date 缓存                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| 代码入口     | `event_provider.py:fetch_market_events/fetch_events/build_symbol_event_view`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| 消费方      | `announcement_event`、`regulatory_risk_suppression`；同一 EventDataProvider 还合并 `index_constituent_events` 供 `index_rebalance` 消费 |
| 备注       | qh 实测 GET 方式旧参数和新参数均不可靠 / 500，不作为可用结论；代码使用 POST。POST 全市场 `column=szse` / `sse` + `seDate` 可返回公告，示例 2026-04-20~2026-04-26 总量 59847；**巨潮服务端无视客户端传入的 `pageSize`，固定每页 ~30 条**，分页终止以接口返回 `hasMore=False` 为准。2026-05-06 起 `fetch_market_events` 已支持翻页（`settings.event_market_max_pages` 默认 20，单 column 累积至 `hasMore=False` 或达到上限）+ `target_symbols` 过滤（默认 = `execution_candidates ∪ positions`，限制评分范围避免无效 LLM 调用）；2026-05-08 Phase B-18 进一步把 `fetch_market_events` 默认 `page_size` 改为 30（调用方 `paper_trading_daily` / `paper_trading_intraday` 已同步），消除"声称 50 实得 30"的误导性常量。**qh 实测 API 声称页码与实际可取页码不一致**：单 seDate 在 `totalRecordNum=15381` 级别时，szse 约第 24 页、sse 约第 62 页后服务端返回非 JSON / 5xx；实际一天可取公告约 690（szse）+ 1830（sse）≈ 2520 条，远低于 API 声称的 `totalRecordNum` × 2；`_query_column` 遇异常即停止并保留已得结果，不会把半截页面判为失败。POST 单标的仅 `stock=600519` 返回 0，`stock=600519,gssh0600519` 可返回 2 条，说明单标的需要 orgId 组合或先查全市场 / 证券映射；新参数 `column=szse_main;sse` + `securitiesCode/startDate/endDate` POST 返回 HTTP 500，不接入（详见 `data-source-blocklist.md`） |

### 8. 事件 LLM 评分

| 项目       | 说明                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
|----------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | OpenAI 兼容协议 LLM（`llm_scorer.py`，配置项 `LLM_*`）                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| Fallback | 关键词粗分（无 LLM 时降级）                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| 持久化      | `event_score_snapshots` 表冻结（同一事件不重复评分）                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| 代码入口     | `event_provider.py:score_events`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| 消费方      | `announcement_event`、`regulatory_risk_suppression`；指数调仓镜像评分不走 LLM |
| 备注       | 公告评分链路：冻结缓存 → 关键词粗分 → regulatory / announcement_positive / announcement_negative 进入 LLM → 批量分片 → 持久化冻结；超预算优先保留监管和负面事件。`index_rebalance` 镜像事件由 `merge_index_rebalance_events` 注入确定性 add/remove 评分，`score_method=index_constituent_mirror`，不进入 `score_events` / LLM，也不污染公告策略的 score-method 健康统计。 |

### 8.1 标的级 THS 低频事件增强

| 项目       | 说明                                                                                                                                                                                                                                                                        |
|----------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | AkShare THS / Eastmoney 低频接口：`stock_zyjs_ths`、`stock_ggcg_em`、`stock_gdfx_holding_change_em`、`stock_profit_forecast_em`                                                                                                                                                   |
| Fallback | 无；不可用时跳过该低频增强，不影响公告主链                                                                                                                                                                                                                                                     |
| 缓存层级     | 内存 TTL；主营业务按日级缓存，高管/股东/盈利预测按 4 小时缓存                                                                                                                                                                                                                                       |
| 代码入口     | `akshare_security_master_provider.py:SecurityMasterProvider.get_stock_business_info/get_management_change/get_shareholder_change/get_profit_forecast`（facade `provider.security_master.<method>`） → `event_provider.py:fetch_events/build_symbol_event_view/score_events` |
| 消费方      | `announcement_event`、`regulatory_risk_suppression`，以及 paper / intraday 共享的 symbol 事件视图                                                                                                                                                                                    |
| 备注       | 属低频增强源；主营业务在 symbol 增量评分时进入评分文本，股东/高管/盈利预测只在单标的 `fetch_events` / `build_symbol_event_view` 中转成 symbol 级`RawEventItem` 后参与增量评分；全市场 `fetch_market_events` 不加载这些低频增强；**全球资讯未接入本轮主链**                                                                                         |

### 9. 行业板块映射

| 项目       | 说明                                                                                                                                                                                      |
|----------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | **StockDB `板块*` 镜像的申万一级**（bridge `GET /stockdb/boards`，筛 `type=sw_1`）。与 THS 概念共用同一次响应，不额外增加上游请求                                                                                       |
| Fallback | **无（兜底已移除）**。BaoStock`query_stock_industry` 2026-07-30 qh 实测单次失败要耗 131s 才返回 `None`，而本方法也在盘中逐票链路被调用，兜底带来的阻塞风险大于其收益，已从代码删除。不可用时返回 `MISSING_DATA`，行业维度按缺失处理，不伪造归属 |
| qh 验收（2026-07-30） | 28 个申万一级板块（**2014 版口径**，非 2021 版 31 个）／覆盖 5011 只／占生产票池 5546 的 90.3%（剔除 330 只北交所后约 96%）／15 只多归属按板块名排序取首个（`multi_assigned_count` 可观测）／抽样 `600633→传媒`、`000001→银行`、`600519→食品饮料` 正确；首拉约 0.77s，进程内缓存 0.000s，磁盘缓存 0.005s |
| 缓存层级     | 进程内缓存 → Redis 静态缓存（成功 24 小时 TTL，键 `industry_board_map_stockdb_sw_l1_v1`，键名带口径标记）；失败结果进程内短负缓存 30 分钟（`INDUSTRY_BOARD_MAP_EMPTY_TTL_SECONDS`），避免故障期盘中逐票重打 bridge |
| 代码入口     | `akshare_market_flow_provider.py:MarketFlowProvider.get_industry_board_map`（facade `provider.market_flow.get_industry_board_map`） → `_get_industry_board_map_stockdb`（唯一来源）                            |
| 消费方      | sector_leader_diffusion 策略                                                                                                                                                              |
| 备注       | 映射载荷内带 `source=stockdb_sw_l1` 与 `taxonomy=sw_l1`，经 `resolve_symbol_sector_data` 透传为决策快照的 `symbol_sector_source`，"这次用的是哪套分类"可从快照直接回溯；东财`stock_board_industry_name_em` / `stock_board_industry_cons_em` 与 BaoStock 行业兜底均已从代码移除，历史原因见 `data-source-blocklist.md` 第二、三节 |

### 9.1 THS 概念板块映射与语义增强

| 项目       | 说明                                                                                                                                                                             |
|----------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | **StockDB `板块*` 镜像**（bridge `GET /stockdb/boards`，筛 `source=ths` + `type=concept`）。akshare 1.18.53 已移除 `stock_board_concept_cons_ths`，akshare THS 成分股链路在现网恒不可用（2026-07-26 核查） |
| Fallback | akshare `stock_board_concept_name_ths` + `stock_board_concept_cons_ths`（接口恢复时自动优先）；两条链路均不可用时由 `resolve_symbol_sector_data` 回退申万一级行业映射（§9）                                                              |
| 缓存层级     | 进程内缓存 + Redis 静态缓存（12 小时 TTL）；akshare 路径用 `ths_sector_map_v1`，StockDB 兜底用独立键 `ths_sector_map_stockdb_v1`，保证来源可追溯；akshare 构建期带时间预算与连续失败阈值                          |
| 代码入口     | `akshare_sector_provider.py:SectorProvider.get_ths_sector_map/get_ths_sectors_by_symbol`（facade `provider.sector.<method>`） → `strategy_runtime.py:resolve_symbol_sector_data` |
| 消费方      | `paper_trading_daily.py` 主循环、`paper_trading_intraday.py` 的 `sector_data` 构建；`sector_leader_diffusion`、`leader_strength`、`sector_breadth`                                       |
| 备注       | THS 优先用于更细粒度题材语义；若 THS 映射缺失或无统计结果，自动回退申万一级行业分类（§9）。StockDB 兜底返回 `DEGRADED`、`query_info.source=stockdb_boards`；上游同为同花顺，`resolve_symbol_sector_data` 仍标记 `ths_concept`，`ths_sector_purity` 因子据此恢复可用 |

### 10. 板块涨跌幅统计

| 项目      | 说明                                                                                                                                          |
|---------|---------------------------------------------------------------------------------------------------------------------------------------------|
| 盘中路径    | 先由 `prefetch_snapshots` 预取新浪 → 腾讯快照，`_build_realtime_returns_from_gateway` 再以 `include_bridge=False` 读取缓存计算涨跌幅；单标的缺口仍可由 PyTDX 兜底，不调用 bridge |
| 日级模拟盘路径 | 仅当 `pytdx_enabled` 时用 pytdx`batch_get_quote_snapshots` 批量获取 `last_price` / `prev_close` 计算涨跌幅；否则返回空统计                                       |
| 缓存层级    | 盘中 15 分钟 TTL / 日线无持久化                                                                                                                       |
| 代码入口    | `paper_trading_candidates.py:CandidatePoolService.compute_sector_stats_simple`（facade `svc.candidates.compute_sector_stats_simple`）         |
| 消费方     | sector_leader_diffusion 策略                                                                                                                  |

### 11. A 股列表（候选池粗筛）

| 项目       | 说明                                                                                                                                                                                                             |
|----------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | GM Provider `get_instrumentinfos(symbols="SHSE.*, SZSE.*")`（可用时优先，携带 board/listed_date/股本字段）                                                                                                                   |
| Fallback | Redis 静态缓存 → AkShare`stock_info_a_code_name`（非东财 `clist/get`）                                                                                                                                                  |
| 缓存层级     | 进程内缓存 → Redis 静态缓存（24 小时 TTL）；GM 命中、Redis 命中或 AkShare 命中都会回填 `security_instruments`                                                                                                                            |
| 代码入口     | `akshare_security_master_provider.py:SecurityMasterProvider.get_stock_list`（facade `provider.security_master.get_stock_list`）                                                                                  |
| 消费方      | 模拟交易候选池粗筛                                                                                                                                                                                                      |
| 备注       | `stock_zh_a_spot_em` 已不再作为降级路径接入（验真失败记录见 `data-source-blocklist.md`）；股票列表结果会继续回填 `security_instruments`，但主列表源并不稳定携带完整股本字段；`total_shares` / `float_shares` 当前已通过雪球 screener 低频补空显著改善，并在 2026-07-03 起增加 StockDB 本地补空；仍需按覆盖率、新鲜度和异常率判断是否可作为硬过滤输入 |

#### 11.1 `security_instruments` 静态证券元数据现状

- 设计目标：承接 GM 股票列表、AkShare 股票列表增强、StockDB 本地补空、雪球 screener 批量补空，以及 AkShare / 雪球 / BaoStock 单标的补空链路回填的
  `listed_date`、`total_shares`、`float_shares` 等静态字段，供
  `exclude_new_listing_days_lt` 与 `min_market_cap` 等 selection filters 使用。
- 线上现状：截至 2026-04-26 核查，qh 当前 `security_instruments` 中 6 位股票代码 5511 条，`total_shares` 与
  `float_shares` 覆盖各 4920 条。此前"股本字段几乎为空"的状态已通过低频补空显著改善；2026-07-03 起新增 StockDB 本地补空并进入 5 个交易日观察期，但仍不是无需治理的完成态。
- 雪球 screener 实测：在 qh 服务器先访问 `/hq` 预热后，调用
  `v5/stock/screener/quote/list.json?page=<n>&size=90&order=asc&order_by=symbol&market=CN&type=sh_sz`，56 页返回
  5000 行，完整覆盖激进型主策略组 2026-04-24 的 1584 个 execution candidate；`total_shares` / `float_shares`
  校验为 1584/1584 有效。已部署并执行一次低频补空预热：`pages=56`、`fetched_rows=5000`、有效记录 5000、
  `updated_total_shares=4919`、`updated_float_shares=4919`、`errors=0`。
- 数据源角色：GM 股票列表是当前股票列表优先源；StockDB 可作为 Windows 本地 `total_shares` / `float_shares` 补空源；雪球 screener 可作为低频批量补空源；雪球
  company profile 仅用于单标的上市日期兜底；BaoStock 用于单标的上市日期兜底。
  不应把 StockDB 描述为上市日期来源，也不应让它成为盘中实时依赖；不应把雪球描述为静态元数据主源。雪球没有 `free_share` / `free_shares`，不得描述为可提供自由流通股本；
  `float_market_capital` 只适合用于校验，不作为静态元数据落库。
- 影响：`selection_filters.min_market_cap` 当前由 `daily_bars.close × security_instruments.total_shares`
  动态派生总市值，单位按亿元比较；当派生链路整体 ready 时会执行真实硬过滤；单标的缺少 close / 股本时仅该标的跳过市值比较，可能放宽实际筛选口径。
  `daily_basic.total_shares` / `daily_basic.float_shares` 仍只是辅助字段，不直接参与硬过滤。
- 结论：当前应将 `security_instruments` 视为"表结构、回填链路与股本低频补空已可用，支持 `min_market_cap`
  部分硬过滤；但覆盖率、新鲜度、异常率仍需治理，未覆盖标的会跳过市值比较"。

### 12. 交易日历

| 项目       | 说明                                                                                                    |
|----------|-------------------------------------------------------------------------------------------------------|
| 主数据源     | GM Provider（优先）                                                                                       |
| Fallback | Redis 全量日历缓存 → AkShare`tool_trade_date_hist_sina`；仅盘中 T-1 推算在交易日历不可用时降级为跳过周末的工作日估算                    |
| 缓存层级     | 进程内缓存（24 小时）→ Redis 静态缓存（7 天 TTL，全量日历）                                                                |
| 代码入口     | `akshare_bars_provider.py:BarsProvider.get_trade_calendar`（facade `provider.bars.get_trade_calendar`） |
| 消费方      | 调度器交易日判断、回补缺失交易日、盘中 T-1 日期推算                                                                          |

### 13. 指数成分变动

| 项目       | 说明                                                                                                                                                                                                   |
|----------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源     | GM Provider 指数成分股（可用时优先）                                                                                                                                                                             |
| Fallback | AkShare`index_stock_cons_csindex`                                                                                                                                                                    |
| 缓存层级     | 进程内缓存（24 小时）                                                                                                                                                                                         |
| 代码入口     | `akshare_bars_provider.py:BarsProvider.get_index_constituents_change`（facade `provider.bars.get_index_constituents_change`）                                                                          |
| 消费方      | 当前无生产策略 / 候选源消费；模拟盘候选池统一走全 A 股主板筛选路径（`_get_execution_candidates` 已在 2026-05-07 清理掉 hs300 死代码，不再存在指数成分股候选源分支），不再消费指数成分作候选源；`index_rebalance` 策略本身不直接消费该接口（仅消费公告事件链路中 `event_type=index_rebalance` 事件） |
| 备注       | qh 实测仅能得到当前成分快照（如`000300` 返回 2026-04-24 成分 300 行），不提供历史调入/调出事件；接口本身保留作为后续指数级因子的潜在数据来源。**2026-07-30 起指数权重 / 历史成分改由 StockDB 在线 MCP 提供（唯一源=主源，见 §17）**：`get_index_stocks(index, date)` 可取任意历史日成分、`get_index_weights` 月度权重；跨期 diff 落 `index_constituent_events`，作为 `index_rebalance` 解冻评估输入 |

### 14. 掘金账户 / 持仓 / 订单执行

| 项目       | 说明                                                                                      |
|----------|-----------------------------------------------------------------------------------------|
| 主数据源     | gmtrade bridge HTTP API（独立部署的 bridge 服务）                                                |
| Fallback | 本地`PaperPosition` / `PaperTrade` 投影（bridge 不可用时只用于保护性退化）                                |
| 缓存层级     | 无缓存，实时查询                                                                                |
| 代码入口     | `bridge_adapter.py:get_account_snapshot` / `place_order` / `cancel_order` / `get_order` |
| 消费方      | 持仓同步、资金管理、下单执行、真实撤单、订单对账                                                                |

### 15. 业绩预告（财务事件辅助信号，代码已落地，T7 功能点已读回验证：PF 评分冻结落库 + announcement_event 真实消费）

| 项目   | 说明                                                                                                                                                                                      |
|------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源 | Eastmoney `datacenter-web` `RPT_PUBLIC_OP_NEWPREDICT`，静态能力已验真；2026-08-19 qh 新进程已读回验证（批量分页完整、评分冻结落库、`announcement_event` 真实消费） |
| 缓存层级 | 内存 4 小时 TTL                                                                                                                                                                             |
| 代码入口 | `akshare_sector_provider.py:SectorProvider.get_performance_forecast_market`（facade `provider.sector.get_performance_forecast_market`；保留单票 API） |
| 消费方  | `EventDataProvider.merge_eastmoney_financial_events` 日级预加载 → `financial_event_score` → `announcement_event`；失败不阻断公告主链 |
| 备注   | 仅辅助/软信号，不进入硬过滤；日级全市场结果按 `(SECURITY_CODE, REPORT_DATE)` 聚合并使用确定性评分，持久化读回后才注入 `announcement_event`；不走 LLM、不做盘中或逐标的 cold fetch。字段契约保持 `hard_filter_ready=False`；与 THS 低频事件增强不是同一路径。**能力边界**：分页 `pageSize=500`，窗口按 `NOTICE_DATE` 过滤，历史修正不作 point-in-time 回放；动态观测已确认 6 个 `NOTICE_DATE`，first_seen_lag 范围 `-3.5h~57.9h`（57.9h 为跨周末边界）。 |

### 16. 财报预约（财务事件辅助信号，代码已落地，T7 功能点已读回验证：RA 日历/缓存/fail-closed 逻辑真实跑通，东财上游当前返回空导致无评分样例）

| 项目   | 说明                                                                                                                                   |
|------|--------------------------------------------------------------------------------------------------------------------------------------|
| 主数据源 | Eastmoney `datacenter-web` `RPT_PUBLIC_BS_APPOIN`，静态能力已验真；2026-08-19 qh 新进程已读回验证（交易日历 GM 缓冲 + 逐行 fail-closed 真实跑通，东财上游当前报告期返回空导致无评分样例） |
| 缓存层级 | 内存 4 小时 TTL                                                                                                                          |
| 代码入口 | `akshare_sector_provider.py:SectorProvider.get_report_appointment_market`（facade `provider.sector.get_report_appointment_market`；保留单票 API） |
| 消费方  | `EventDataProvider.merge_eastmoney_financial_events` 日级预加载 → `financial_event_score`（仅作 PF 有界修正）→ `announcement_event` |
| 备注   | 仅辅助/软信号，不进入硬过滤；按当前报告期全市场读取，使用 `APPOINT_PUBLISH_DATE` 作为有效预约日，交易日差由统一交易日历重算；`IS_PUBLISH` 与实际披露日矛盾时丢弃评分并计 `contract_error`。**禁止使用 `UPDATE_DATE`**；动态观测累计捕获 528 个 RA 变更事件；RA 单独贡献不超过 0.075，不能独立触发 `announcement_event`。 |

> 已下线 / 已评估不接入的数据源子条目（原 §15 个股资金流向、§15.1 概念资金流向、§15.2 市场宽度、§15.5 新浪 WebSocket
> 实时行情推送）集中迁移到 `data-source-blocklist.md` 第一节，便于与验真失败清单同处一栏阅读。

### 17. StockDB 在线 MCP（镜像主模式 + tick 受控直连例外）

方案与历史实测见 `docs/harness/stockdb-mcp-integration-plan-20260730.md`。MCP provider 独立于本地
`StockDBProvider`，不经 gmtrade_bridge，不修改任何既有 StockDB base_url。

#### 17.1 两种消费模式

1. **镜像消费模式（所有非 tick 维度）**：盘后宽窗任务访问 MCP，写入 PostgreSQL；因子、策略和过滤器只读镜像。
2. **tick 盘中稀疏直连例外**：只允许 `TickDataCoordinator → ITickProvider → StockDB MCP get_ticks / Eastmoney 当日 details`；禁止其它盘中调用方绕过协调器。

| 维度 | MCP 工具 | 角色与消费 | 镜像/缓存 |
|---|---|---|---|
| 个股资金流 | `get_money_flow`；MCP 缺口由 Eastmoney `fflow/daykline` 补齐 | MCP 主源；`StockDBMcpMirrorService.mirror_money_flow` gap-fill 只补未覆盖标的，`source` 区分 `stockdb_mcp/eastmoney_fflow`；共享 12 qps | `money_flow_daily`；有效标的覆盖基线约 100% |
| listed_date / 退市日 | `get_all_securities` + `get_security_info` | GM 主源补空，不覆盖已有值 | `security_instruments.listed_date` |
| 龙虎榜 | `get_billboard_list`；MCP 0 行时 Eastmoney datacenter-web 三报表 | 所有 Eastmoney datacenter 直连统一经 `EastmoneyQuoteClient.fetch_datacenter_report`，按 `result.pages/count` 完整翻页；`mirror_billboard` 同时写 ALL 汇总与 buy/sell 席位，金额元、比率统一百分数、共享 12 qps；MCP 报错时保留 retryable checkpoint | `billboard_daily`；约 57 ALL + 570 席位行/日 |
| PE/PB/ps_ttm/市值 | `get_fundamentals(table=valuation)` | 雪球并列补源，只补空 | `daily_basic_snapshots` |
| 指数权重/历史成分 | `get_index_weights` / `get_index_stocks` | 唯一源；月末 diff 驱动已启用 `index_rebalance` | `index_weight_snapshots` / `index_constituent_events` |
| ST/行业 | `get_extras(is_st)` / `get_industry` | 低频诊断，不替换主链 | 不落表 |
| 盘中 tick | `get_ticks`；MCP 失败时 Eastmoney `stock/details/get`（仅当日） | `ITickProvider.get_tick_data` MCP 优先、东财兜底；12 qps 共享桶，15 分钟滞后门禁；协调器 300 次/周期、72000 次/日、TTL 90s、tick 远程取数累计墙钟预算 25s | `TickDataCoordinator` 进程内正负缓存，不落生产表 |
| 竞价/两融 | `get_call_auction` / `get_mtss` | 当前无生产消费方 | 研究入口；2026-08-13 qh 复测两个工具均 ERROR「测试期超2000次，正式版将移除次数」，MCP 侧已限流，推翻 `stockdb-mcp-integration-plan-20260730.md` 的可用结论，限流解除前不可接入 |

#### 17.2 指数调仓事件契约

- `mirror_index` 读取上月末与当前月末成分；任一端为空时不做 diff。
- `index_constituent_events.action ∈ {add, remove}`，默认读取窗口 `lookback=10d / lookforward=0`。
- `EventDataProvider` 转换为 `event_type=index_rebalance`；add=`+0.7`、remove=`-0.55`，
  `score_method=index_constituent_mirror`；存在当月/上月权重快照时叠加横截面分位 bonus
  （add `+0.10×pct`、remove `-0.10×pct`，`score_method=index_weight_bonus`），不进入 LLM。
- `compute_index_rebalance_score` 无事件时返回 0；`ret_20` 仅可选增强（2026-08-03 方案 B：移除北向加分），不是 required lane。
- `STOCKDB_MCP_INDEX_ENABLED` 未开启、镜像失败或窗口无事件时，策略保持 NOT_TRIGGERED，不阻断主链。

#### 17.3 Tick 护栏契约

- `allow_tick_fetch` 默认 False，仅盘中确认 `tick_data` lane 可用时显式开启。
- 协调器上限 300 次/周期、72000 次/日；正缓存 90s、负缓存 120s，tick 远程取数累计墙钟预算 25s，周期开始按 4 线程预取。StockDB MCP provider 另有 2880 次/日独立预算，Eastmoney fallback 不共用该预算。
- 当前日最新 tick 滞后 >15 分钟时清空数据并返回 MISSING_DATA；缓存命中仍重检。
- 同步请求 timeout=4s、`max_retries=0`；长期复用 tick 专属 client/session。
- 熔断与自适应 pacing 按 `failure_domain` 分离为 `tick` / 镜像各 domain；日预算分域（tick 独立）。
- **source cooldown（2026-08-04 §13.3.3）**：provider 返回 policy_denied/domain_blocked/rate_limited/circuit_open 时同步到协调器；冷却内其它 symbol 返回 `source_cooldown`，不调 ITickProvider、不增 cycle/day remote 计数、不写新的 symbol 负缓存；正缓存仍可读。单票 stale/timeout 仍只做 symbol 负缓存。
- `end_cycle()` 报告 `outcome_counts`（fresh/cache/negative_cache/stale_rejected/timeout/policy_denied/circuit_open/source_cooldown/budget_exhausted）与 source cooldown 插桩。
- `end_cycle()` 同时回显生效护栏（`cache_ttl_seconds` / `negative_cache_ttl_seconds` / `prefetch_workers` / `budget_seconds`）与预取插桩（`prefetch_calls` / `prefetch_symbols` / `prefetch_hits` / `prefetch_elapsed_seconds`）：`prefetch_calls=0` 表示本周期预取未被调用（调用点异常被 `except` 吞掉的典型信号），全命中缓存时 `prefetch_calls>0` 而 `prefetch_hits` 可能为 0，两者不得混为一谈；预取调用点传入的 `trade_date` 为 ISO 字符串（`state.trade_date`）。
- generation 以“本 pass 已尝试”推进；成功、失败和缓存命中都不阻塞 pass，`end_cycle` 裁剪已离开运行池的标的。
- `liquidity_toxicity_alert.missing_data_escalatable=False`，tick 缺失不能在 strict 模式下升级为全组 BLOCK/EXIT。
- load guard 关闭 `tick_data` 与 MCP 上游冷却必须分层，禁止合并成笼统 MISSING_DATA。

#### 17.4 字段契约与降级

| field_key | 新鲜度/口径 | missing_behavior |
|---|---|---|
| `money_flow_daily.net_amount_main` | T-1；交易日 lag≤2；单位万元 | 缺失或陈旧 → MISSING_DATA |
| `index_constituent_events.stockdb_mcp` | 相邻月末成分 diff | 任一侧为空不产事件；无事件 → index_rebalance 0 分 |
| `tick_data.stockdb_mcp` | 当日最新时刻 lag≤15min；`volume`=累计手数，固定差分后用于 ABR | MCP 缺失/陈旧/policy/预算/轮转 miss 且无东财可用 fallback → 4 策略 MISSING_DATA |
| `tick_data.eastmoney_details` | 仅当日；`trade_volume`=单笔手数、`volume`=累计手数、`bs=1/2/4` | 历史日期、两 host 均失败、陈旧、协调器预算/轮转 miss 或 lane 禁用 → 4 策略 MISSING_DATA |
| `daily_basic.ps_ttm` | 写入前交易日 lag≤3 | 只 UPDATE 补空，不 INSERT |
| `security_instruments.listed_date` | 24h | 只补 NULL，不覆盖 GM |

#### 17.5 调度 checkpoint 与候选公平排序（plan 2026-08-03 §4/§5.6；2026-08-04 §13）

- 持久 checkpoint 表 `stockdb_mcp_task_checkpoints`：重试窗口内只重试失败 scope，成功跨夜不重拉。
- 调度顺序固定：**index → listed_date → billboard → valuation → money_flow**。
- 步骤摘要字段：`pending_count` / `actual_attempted`（=`attempted`）/ `stop_reason` / `stop_failure_domain` / `last_error_*`；首个 policy_denied 后当前步骤停止放大。
- policy_denied 写独立 domain 冷却，冷却期内不发 HTTP、不扣预算；domain 间隔离。
- money_flow 候选池按持仓优先 + 策略组轮转 + 稳定哈希公平排序，截断至
  `STOCKDB_MCP_MONEY_FLOW_MAX_SYMBOLS`（默认 1800）；候选超限 fail-closed，不回落全市场。
- 龙虎榜镜像默认 shadow（`STOCKDB_MCP_BILLBOARD_PREFER_MIRROR=false`）：AkShare 为主源、镜像 fallback；MCP 报错时即使东财写入成功也保留 retryable checkpoint，允许后续 MCP 覆盖；BUY/SELL 部分报表缺失时只写 ALL 并保留重试；
  连续 5 日完成覆盖/金额/新鲜度/值级比对（`mean_abs_rel_diff≤10%` 且样本 ≥10）前禁止切 true。
- 观察：`upstream_status` 与 `runtime`（预算/domain 冷却/tick coordinator）；observe 200 ≠ MCP healthy。

代码默认 Eastmoney fallback 与 tick 放宽开关为 true，按用户裁决直接开启并观察；StockDB MCP 仍为主源。无论开关状态，失败路径都不得伪造数据或改变其它数据源的原降级行为。

### 18. 利弗莫尔独立选股模块（`/livermore`，2026-11-18 隔离及低频真实源已验真，业务与缓存独立）

> 与模拟盘主链完全隔离：不读写 `daily_bars`、不复用共享日线 Redis 键、不依赖 `gm_provider._ADJUST_MAP`（独立模块显式传 `adjust=1`；共享映射已随 11-30 R18 发布，见 §1）。全模块上游启动速率由 `UpstreamLimiter` 强制 `≤1 次/秒`，单源连续 5 次网络/服务失败由 `SourceBreaker` 熔断冷却 5 分钟。

| 子维度 | 主数据源与回退边界 | 缓存与持久化 | 代码入口 | 字段契约与降级 |
|---|---|---|---|---|
| 收盘日线（前复权） | `BridgeAdapter.get_market_history(frequency="1d", adjust=1, df=False, timeout=10)`；**仅股票**在 GM 失败或末日 `< D` 时允许整段回退独立子进程 `ak.stock_zh_a_daily(adjust="qfq")`（总预算 30s、单 HTTP 10s，禁止与 GM 逐日混拼）；**ETF/LOF 首版无自动日线兜底**（不使用未验证原始价，不恢复禁用东财 host，不关闭 TLS） | `livermore_market_snapshots`（按 `(exchange, code, provider, adjust, window_start, window_end, r_date, d_date, field_contract_version)` 独立缓存，成功 24h TTL、正文保留 14 天、摘要保留 90 天）；Redis `livermore:fail:*` 失败短缓存 60s（不阻断当日稍后到数） | `livermore_data.py:GmAdapter.history` / `MarketGateway.fetch_daily` / `livermore_child.py` | 统一 `trade_date(Asia/Shanghai), open, high, low, close, volume(股/份), amount(元)`；股票用 `close×volume` 估算成交额（`amount` 可缺），ETF 必须具备目标日真实 `amount`；末日 `< D`、缺字段、历史不足一律 `unavailable`（不冒充未命中或填 0） |
| 交易日历 | Redis `livermore:calendar`（7d TTL）→ `BridgeAdapter.get_trading_dates(exchange="SHSE", timeout=10)` → 子进程 `ak.tool_trade_date_hist_sina` | 进程内 + Redis `livermore:calendar` 7 天 | `livermore_data.py:CalendarService.get` | 决定目标最近已收盘交易日 `D`（盘中 15:00 前取上一交易日，15:00 后取当日）；日历不可用时 fail-closed 返回不可用，禁止按周一至周五猜测 |
| 全量证券目录 | **股票**：复用 `SecurityMasterProvider.get_stock_list()`（有 `security_instruments` 元数据回填副作用，非纯只读），仅保留沪深主板/创业板/科创板（含 ST，排除北交所与 B 股）；**ETF/LOF**：权威深交所 `szse_etf_list` + 上交所 `sse_etf_list` + 新浪 `fund_etf_category_sina`（ETF/LOF）+ 同花顺 `fund_etf_spot_ths`（可选补充，单请求偶发重置时保留既有已确认成员）取并集，经 `BridgeAdapter.get_instrumentinfos` 每批 50 只精确核验 `sec_type/sec_type_ext`（不把通配空结果当全市场 0 条） | `livermore_instruments` + `livermore_catalog_versions` 原子发布；权威源分页失败或 GM 核验失败保留旧版；目录 >7 天未刷新时提示日期并对新增代码调用 `verify_new_codes` 定点核验 | `livermore_catalog.py:CatalogService` / `livermore_child.py` | 搜索与翻页仅读本地 `livermore_instruments`（0 上游行情请求）；每日 19:00 刷新与筛选任务共享单一 PG advisory lock 串行执行（总预算 10 分钟） |

## 二、运行期隐形缺失 / 近零贡献清单

> 本节记录"名义启用但近期实际近乎无贡献"的数据链路。`missing_data` 不进入分母，`not_triggered` 又可能掩盖空源，在
`triggered_relative` 口径下容易高估策略组数据覆盖质量。
>
> 样本口径：qh 环境（`ssh qh`，容器 `q_hunter_app`）本次核查样本，session 1 / 2 共 144 条，重点统计 session 2 最近决策快照，窗口
> 2026-04-10 至 2026-04-24。

| 维度 / 因子                       | 近期表现                                                     | 主要原因                                                                                                 | 影响                                                                                                                                                                                      |
|-------------------------------|----------------------------------------------------------|------------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 公告事件`announcement_event`      | 100/100`missing_data`                                    | 无事件评分数据；事件 provider 返回空或仍是 T3 骨架占位                                                                   | 公告源本身 qh 可用，但事件抽取/评分链路未形成有效策略输入                                                                                                                                                         |
| 北向资金 `northbound_flow` | 历史样本 100/100 MISSING_DATA | 北向双源均已上游退役 | 策略现为 DISABLED；仅保留兼容因子与软依赖，不进入正式运行集合 |
| 指数调仓 `index_rebalance_score` | 历史样本曾 100/100 为 0；当前新链路生产分布待积累 | 旧链路无事件；现由 `index_constituent_events` 月末 diff 提供确定性事件 | 策略已 ENABLED；无镜像事件时 0 分/NOT_TRIGGERED，需持续观察非零分布和镜像新鲜度 |
| 板块扩散`sector_leader_diffusion` | 36 次`missing_data`"无板块归属数据"，64 次 `not_triggered`；非零贡献为 0 | 板块归属/题材语义覆盖不足或未命中                                                                                    | 板块相关策略近零贡献，需要按覆盖率治理                                                                                                                                                                     |
| 龙虎榜`dragon_tiger`             | 100/100`not_triggered`，样本强度 0                            | 空源或未上榜都被 0 分表达                                                                                       | 覆盖不足被`not_triggered` 掩盖                                                                                                                                                                 |
| 分钟线尾盘量比                       | 有贡献，但 5 次`missing_data`"minute_bars 为 None"              | 分钟线局部缺口                                                                                              | 影响尾盘量价类因子的稳定性                                                                                                                                                                           |
| 换手率 / 隐蔽吸筹                    | 局部缺失，隐蔽吸筹 4 次`missing_data`，但也有触发                        | 快照或股本字段局部缺失                                                                                          | 需持续监控缺失比例和异常率                                                                                                                                                                           |
| 市值筛选                          | 候选评估曾出现`derived_count=0`、`missing_count≈3048`；当前股本低频补空改善 | `min_market_cap` 已按 `daily_bars.close × security_instruments.total_shares` 对已覆盖标的执行硬过滤，但未覆盖标的会跳过市值比较 | 需持续治理覆盖率 / 新鲜度 / 异常率，避免未覆盖标的放宽筛选口径                                                                                                                                                      |

---

## 三、qh 验真链路与已下线清单（迁出指引）

> 原 §三"qh 数据源验证清单"与 §四"当前不可用 / 受限的数据路径"已于 2026-05-08 全量迁移到 `data-source-blocklist.md`
> ，集中收敛"下线 / 不接入 / 验真失败"三类决策，避免本登记表被黑名单史淹没。
>
> 你在本登记表查找接口后若未命中，应按以下顺序排查：
>
> 1. 先在 `data-source-blocklist.md` 第二节"qh 数据源验证清单"确认当前主链路收口记录（2026-04-10 ~ 2026-04-29 的 5
     条收口决策）；
> 2. 再查 `data-source-blocklist.md` 第三节"当前不可用 / 受限的数据路径"的表格与告警清单；
> 3. 新闻事件覆盖采集（AkShare `stock_news_em` / 新浪滚动 / 东财快讯）查 `data-source-blocklist.md` 第四节；
> 4. 已下线的子条目（个股资金流向、概念资金流向、市场宽度、新浪 WebSocket 推送）查 `data-source-blocklist.md` 第一节。
>
> 本文件后续**只承载当前可用主链**的登记，历史下线决策不回写，防止两份文档重复维护漂移。

---

## 四、P1-1：daily_basic 估值补源（2026-07-03 更新）

### 4.1 数据来源

| 来源          | 接口                                                           | 字段                                                           | 优先级   | 缓存策略                      |
|-------------|--------------------------------------------------------------|--------------------------------------------------------------|-------|---------------------------|
| StockDB     | bridge `POST /stockdb/share-info/batch`（兼容 GET 单票）      | `pe_ttm` / `pb` / `total_shares` / `float_shares`            | 本地优先补源 | 写 `daily_basic_snapshots` |
| 雪球 Screener | `https://stock.xueqiu.com/v5/stock/screener/quote/list.json` | `pe_ttm` / `pb` / `ps_ttm` / `total_shares` / `float_shares` | 低频补充链路 | 写 `daily_basic_snapshots` |

### 4.2 qh 验真结论（2026-07-03 更新）

| 接口                           | qh 实测状态                                        | 结论                                                                                                                 |
|------------------------------|------------------------------------------------|--------------------------------------------------------------------------------------------------------------------|
| StockDB `/stockdb/share-info` + `/batch` | ✅ bridge 可达；单票兼容 + 批量一次请求（≤200）；health 含 `freshness_status` / `trade_day_lag` | **本地补源可用**；用于 `daily_basic_snapshots` 的 `pe_ttm` / `pb` / 股本字段，不提供 `ps_ttm`，不作为上市日期来源；日线仅原始非价格字段补全 |
| 东财 ulist f9/f23（PE/PB）       | ❌ 2026-04-29 盘中 `RemoteDisconnected`           | **不稳定，已下线**；不得作为 PE/PB 或实时行情来源（详见 `data-source-blocklist.md`）                                                      |
| 雪球 Screener pe_ttm/pb/ps_ttm | ✅ HTTP 200，5000 条（经 `XueqiuProvider` `/hq` 预热） | **可作为补充链路**；`pe_ttm` 3588 条、`ps_ttm` 4996 条、`total_shares`/`float_shares` 全量；已修复 `ps` 字段名 bug（API 返回 `ps` 非 `ps_ttm`） |

### 4.3 字段映射

| field_key                  | source                              | hard_filter_ready | missing_behavior |
|----------------------------|-------------------------------------|-------------------|------------------|
| `daily_basic.pe_ttm`       | `stockdb` / `xueqiu_screener`       | `False`           | skip             |
| `daily_basic.pb`           | `stockdb` / `xueqiu_screener`       | `False`           | skip             |
| `daily_basic.ps_ttm`       | `xueqiu_screener` / `stockdb_mcp`（只补空） | `False`           | skip             |
| `daily_basic.total_shares` | `stockdb` / `xueqiu_screener`       | `False`           | skip             |
| `daily_basic.float_shares` | `stockdb` / `xueqiu_screener`       | `False`           | skip             |

### 4.4 降级行为

- StockDB 不可用或无数据：跳过本地补源，继续走雪球 Screener 补充链路。
- 雪球 Screener WAF 拦截（403/HTML）：标记为「待配置 Token」，跳过补充链路。
- 全失败：返回 `MISSING_DATA`，不伪造零值。
- 历史 `source=eastmoney_ulist` 的缓存行不再作为有效来源读取；若本轮获取到 StockDB 或雪球数据，会按有效返回字段覆盖旧字段并改写为
  `source=stockdb` 或 `source=xueqiu_screener`。

### 4.5 接入模块

- `app/db/models.py`：`DailyBasicSnapshot` 模型
- `app/services/data/akshare_security_master_provider.py`：`SecurityMasterProvider.get_daily_basic_batch` 方法（facade
  `provider.security_master.get_daily_basic_batch`）
- `app/services/data/stockdb_provider.py`：`StockDBProvider.get_share_info` / `batch_get_share_info`（优先 bridge `POST /stockdb/share-info/batch`）；`get_daily_bars` 仅原始口径（`actual_adjust=none`）；`get_minute_bars` 为 experimental/shadow
- `app/services/data/xueqiu_provider.py`：screener 字段扩展（pe_ttm/pb/ps_ttm）

---

## 五、数据源依赖拓扑

```
策略评估
├── 前置候选池筛选（模拟盘 / 盘中共享）
│   ├── A 股基础列表 ← GM Provider instrumentinfos → [fallback] Redis 静态缓存 → AkShare stock_info_a_code_name
│   ├── 候选源说明：模拟盘 `_get_execution_candidates` 统一走全 A 股主板筛选路线（沪深主板 + 非 ST + Phase A 流动性预筛）；2026-05-07 Phase B-5 配套整改已清理 `_load_hs300_candidates` / `_Hs300SelectionResolution` / `_build_hs300_selection_resolution` 等指数成分股候选源死代码，`default_candidate_source` 配置项与 `build_selection_filter_hash.candidate_source` 字段已删除，`_CANDIDATE_FINGERPRINT_VERSION` 同步从 v1 升级到 v2（再由 B-9 升级到 v3）
│   ├── 统一硬过滤 ← 沪深主板 sh_main / sz_main + 非 ST（严格排除创业板 / 科创板 / 北交所）
│   ├── 日线衍生字段 ← daily_bars（OHLCV / close / amount / turnover_rate）
│   │   ├── 持久日线价格：AkShare/Sina 后复权；旧异常另行核验
│   │   ├── GM 与 StockDB 的复权价只供整段内存兜底，不进入此表
│   │   └── 用于近 10 日成交额、近 10 日换手率、价格与市值派生
│   ├── 静态证券元数据 ← security_instruments
│   │   ├── listed_date → exclude_new_listing_days_lt（交易日历可用时执行硬过滤；单标的缺失则剔除）
│   │   └── total_shares / float_shares ← GM 股票列表 / AkShare 股票列表增强 / StockDB 本地补空 / 雪球 Screener 低频补空 / 单标的补空
│   ├── selection_filters / execution_prefilter
│   │   ├── base_coarse_count：主板 / 非 ST / 通用硬过滤后的基础池
│   │   ├── min_market_cap：daily_bars.close × security_instruments.total_shares 派生总市值；已覆盖标的硬过滤，未覆盖标的跳过市值比较
│   │   ├── selection_filters.min_turnover_rate：当前不在粗筛中硬过滤，会被字段契约降级跳过；换手门槛由 execution_prefilter 内置规则生效
│   │   └── execution_candidate_count：策略组近 10 日换手率 / 成交额预筛后的执行候选池；daily_bars 不可用时回退 selection_filters_only
│   ├── 全局基础池摘要 ← `strategy_group_service.py:_build_market_universe_base_snapshot`（API 即时计算，不落日级快照表）
│   └── strategy_group_candidate_snapshot ← `StrategyGroupCandidateSnapshot` / `paper_trading_candidates.py:CandidatePoolService.upsert_group_candidate_snapshot`（facade `svc.candidates.upsert_group_candidate_snapshot`）盘后预热写入 → 盘中模拟交易只读读取，并由 `_prune_runtime_candidates_for_overload` 按 `paper_trading_intraday_runtime_candidate_limit=600` 持仓优先截断运行池
│
├── 全部策略
│   └── 日线 OHLCV ← AkShare stock_zh_a_daily → GM（可用 StockDB 补非价格字段）→ 双失败时整段 StockDB 价格兜底
│
├── 盘中策略 (opening_auction_continuation, false_breakout_trap, ...)
│   └── 实时行情 ← bridge /quotes/snapshot → [补齐/回退] PyTDX → 新浪 HTTP → 腾讯 HTTP
│
├── 分钟策略 (hidden_accumulation, high_distribution_divergence, machine_oscillation_harvest)
│   ├── 盘中分钟线 ← GM Provider → [fallback] pytdx → BaoStock
│   └── 日级模拟分钟线 ← minute_bars 缓存表 → [fallback] GM Provider → BaoStock
│
├── announcement_event / regulatory_risk_suppression
│   ├── 公告 ← CnInfo API → [fallback] AkShare stock_notice_report
│   ├── THS 低频增强 ← stock_zyjs_ths / stock_ggcg_em / stock_gdfx_holding_change_em / stock_profit_forecast_em
│   └── LLM 评分 ← OpenAI 兼容 → [fallback] 关键词粗分
│
├── northbound_flow
│   ├── 北向总量 ← AkShare stock_hsgt_hist_em（provider 保留；2026-08-13 复测资金字段全 NaN，不可用）
│   ├── 标的级今日净买入 ← AkShare stock_hsgt_hold_stock_em(market="北向", indicator="今日排行")（snapshot_date 长期滞后，provider 7 天 lag 阈值降级 MISSING_DATA，因子事实不可用）
│   └── 个股资金流向 Eastmoney fflow 已下线；不再作为辅助确认源（详见 `data-source-blocklist.md` §1.1）
│
├── money_flow_main（2026-07-30 恢复：StockDB 在线 MCP 镜像消费模式，见 §17）
│   ├── 盘后批任务 ← MCP get_money_flow（单代码串行、预算/熔断/宽窗重试）→ money_flow_daily 镜像表
│   └── 因子读取 ← money_flow_daily（只读镜像；data_asof_date lag>2 交易日 → MISSING_DATA）
│
├── dragon_tiger
│   └── 龙虎榜 ← AkShare stock_lhb_detail_em（qh 源可用；T-1 / 低频静态源，短熔断）
│       └── [并行比对] MCP get_billboard_list → billboard_daily 镜像（含营业部明细；达标后可反转主源）
│
├── sector_leader_diffusion
│   ├── 题材语义 ← THS concept map
│   ├── 行业映射 ← StockDB 板块镜像申万一级（type=sw_1） → [fallback] BaoStock query_stock_industry
│   └── 板块涨跌幅 ← 盘中 PyTDX / 新浪 / 腾讯预取缓存（不调用 bridge）；日级模拟盘仅 PyTDX 可用时计算
│
├── index_rebalance
│   ├── 策略输入 ← 公告事件链路中的 event_type=index_rebalance（当前缺少稳定调仓事件输入）
│   └── 指数成分 provider ← GM Provider → [fallback] AkShare index_stock_cons_csindex（仅当前快照；仅供后续指数级因子预留，不直接产生调仓事件，不被候选池消费）
│
└── 执行层
    ├── 账户/持仓/下单/撤单/对账 ← gmtrade bridge HTTP API
    └── 利弗莫尔独立选股（`/livermore`，零交易下单副作用）
        ├── 收盘日线 qfq ← `livermore_market_snapshots` → bridge `/market/history(adjust=1)` → [仅股票整段回退] `stock_zh_a_daily(qfq)`（ETF/LOF 无自动兜底）
        ├── 交易日历 ← `livermore:calendar` → bridge `/instruments/trading-dates` → `tool_trade_date_hist_sina`
        └── 全量证券目录 ← 股票 `SecurityMasterProvider.get_stock_list`（沪深四板块含ST）；ETF/LOF 沪深官方名录 + 新浪 + 同花顺可选补充 + bridge `/instruments/info` 精确批量核验
```
