# 利弗莫尔独立选股页面任务清单

日期：2026-11-17（2026-11-18 R1 独立评审更新；同日提交 R2 候选修复与隔离复验）
唯一设计口径：[实施方案](livermore-screener-plan.md)  
验收定义：[验收规则](livermore-screener-acceptance.md)

> **当前发布范围：R3 只评阻断性 P0。** 以方案首页的盘后授权为准。R2-01 复验失败则退回，候选无阻断性 P0 则直接部署 qh 并回读现场；R2-02..07 作为后续迭代，不计作通过。T9.1/T9.2 的历史示例不可直接照抄。

## 1. 执行前必须继承的上下文

1. 用户已确认：两版脚本各自复刻；股票/ETF各一个工作池，定时任务复制快照；只使用收盘日线。不要重新设计成统一策略、多命名工作池或实时价策略。
2. 原始文件在 `docs/livermore/`，版本摘要在 plan 附录。不能修改用户脚本让对照测试变绿，也不能 import CLI 引发生成文件、联网或等待输入。
3. 主站仍承担实时交易。新模块不下单、不改变交易组、全局开关、共享源映射或现有预热流程；只新增独立业务模块。
4. 新模块明确调用 GM `adjust=1`。当前 `gm_provider._ADJUST_MAP` 相反，`daily_bars` 为hfq且观察到疑似断层；**本次不顺带修复这些历史问题**。
5. 日线发布时间已足够确定方案：官方约19:00，当日实测17:17–17:28出现；无需继续等行情更新来阻塞开发。缺的是ETF目录全量对账、负载及端到端功能证据。
6. 目录数量、接口单次成功、代码函数存在都不是验收通过证明；未计算与未命中分开，报告必须读回持久状态。
7. 仓库当时已有未跟踪的 `docs/livermore/` 与 `projects/`。先检查工作区，保留用户文件，不清理、不整目录重写、不自动提交。
8. 当前 Dockerfile 只复制 `app/`；模板、静态页、纯计算实现必须进入实际镜像，不能引用文档目录作为运行时依赖。
9. 不自动新增持久测试文件；使用现有测试或最小临时验收程序。需要长期测试目录时先处理项目授权，不借此跳过验证。

## 2. 状态总表

状态：`TODO / DOING / DONE / BLOCKED(具体原因)`。每次修改带证据位置，只有满足该任务全部退出条件才能标 DONE。

| ID | 任务 | 状态 | 依赖 | 主要验收 |
|---|---|---|---|---|
| T0 | 固化基线、范围与隔离验证入口 | DONE | 无 | A01（PASS） |
| T1 | 数据与全量目录契约 | DOING | T0 | R2-03/04/05 |
| T2 | 股票/ETF纯计算引擎与解释结构 | DONE（保留原对照） | T0 | A04、R1-02 |
| T3 | 认证、路由、隔离与生命周期 | DOING | T0 | R2-05；认证与模板分项保留 |
| T4 | 证券目录、池与导入 | DOING | T1、T3 | R2-03；不能把历史保留当作可新入池 |
| T5 | 数据、持久运行与结果 | DOING | T1、T2、T3 | R2-01/04/06 |
| T6 | 任务快照、周期调度与恢复 | DOING | T4、T5 | R2-01/02/04 |
| T7 | 页面与完整操作链 | DOING | T3–T6 | 保留双窗口等已验分项；重验目录/日期/请求重放 |
| T8 | 集成验收、负载与主站回归 | DOING | T1–T7 | 7 项交错及正对照；保留单进程冷/热负载证据 |
| T9 | 交付与上线前核对 | 已按P0范围部署；当日日线发布后补验有效报告 | T8 | `q-hunter:20261118-162152-b8ab81b`；首轮股票 #1、基金 #2 的逐只状态已从生产库读回，并非未命中 |

可并行：T1/T2/T3；T4/T5；T7可先用约定契约搭页面，但未与真实接口联调不得标完成。T1某一外部来源暂不可达只阻塞相应数据验收，不阻塞纯计算、表模型或页面骨架开发。

## 3. 分任务实施与退出条件

### T0 — 固化基线、范围与隔离验证入口

- [x] 记录 Git提交、未提交改动、六份参考文件摘要、依赖锁版本及实际环境。
- [x] 阅读 plan 全文及 acceptance，确认D1/D2/D3未被推翻；将不得修改的主链文件/行为写入本次变更说明。
- [x] 运行现有相关测试的干净基线，记录失败原文和环境问题；不能把旧红项当新代码的免责条款。
- [x] 明确隔离 PostgreSQL/Redis/HTTP进程入口，禁止本机完整 lifespan 连接生产；需要外部环境授权时标明具体动作。
- [x] 核对后续检查命令是否建表、启动交易调度、刷新生产证券元数据；可读请求也要说明实际副作用。

退出：A01通过，有可复用基线和隔离验证方法；不存在“先实现完再想怎么安全验收”的空白。

### T1 — 数据与全量目录契约核验

依据：plan §2、§5。

- [x] 复用已确认的GM参数/日期证据，不重做无边界的源调研；真实读取股票、ETF、LOF样本确认字段、单位、日期、交易所代码。
- [x] 核对同花顺目录方法的真实分页及返回字段，补入新浪ETF目录与GM核验结果；不能遗漏同花顺缺失的511880/511990。取得同日沪深交易所ETF名录，与拟发布目录做成员身份差集核对，解释暂停上市、退市、新上市、份额代码等差异。
- [x] 验证GM精确批量信息（不能用通配空列表），未知sec_type_ext不自动归为LOF；补齐52/53/55等已知新段。
- [x] 核对股票全市场目录中主板/创业板/科创板/BJ的过滤边界，保留ST的可搜索性。
- [x] 给出行情bar契约：元、股/份、元；确认Sina股票qfq回退必须整段；ETF首版无未核实的兜底。
- [x] 核对请求超时/限速确实传到网络层及内部分页；bridge单请求10秒，Sina完整获取30秒且单HTTP10秒，目录刷新总预算10分钟。AkShare没有可用注入点时必须实现有界适配/隔离，不接受只取消Future或修改主进程网络默认值。
- [x] 整理覆盖样本/原始响应摘要和剩余缺口，回填acceptance证据表；不将“能够获取目录”写成“全量验收通过”。

退出：A02目录覆盖和A05取数契约有明确证据；不可达源的排除已写回plan。若全量目录仍有未解释漏项，T1保持BLOCKED，但T2/T3继续。

### T2 — 纯计算与解释

建议改动：`app/domain/livermore/`；依据plan §4。

- [x] 提取无I/O的两套引擎，保留股票/ETF的索引、pivot、分母、止损调整、评分和舍入次序。
- [x] 复刻股票300/500自然日、ETF700自然日窗口；股票完整周、ETF本周部分周；R与D冻结。
- [x] 同一指标对象生成判定、原因、阈值、单位；保留原脚本首个失败顺序，并补充所有可计算规则详情。
- [x] matched/unmatched/unavailable与condition状态分开；未计算为null，不用0占位。
- [x] 对原有“均量为0跳过”“结构止损保底”等分支保留纯函数兼容，并写清平台数据有效性边界。
- [x] 在临时对照程序中加载原脚本纯函数，不执行模块主流程；以相同冻结输入对照三份参考源码，覆盖A04全部差异和阈值边界。

退出：A04通过；不能以“最终恰好也没命中”代替中间指标与分支的逐项对照。

### T3 — 新表、认证、路由、生命周期

建议改动：`app/db/models.py`、`app/db/engine.py`、`app/core/config.py`、`app/main.py`、新auth/API/worker模块；依据plan §6。

- [x] 注册全部新表、唯一键和索引；全新隔离库初始化两次、已有qh结构的隔离副本升级两次，验证幂等。
- [x] 固定用户名/密码哈希、Redis会话、Cookie/CSRF/退出/超时；未配置账号只影响新入口。
- [x] 新接口认证集中接线，包含列表、历史、导入确认、导出；不只保护HTML。
- [x] 持久队列、request_key、slot唯一键、专用PG advisory lock及owner_token基本接线。
- [x] 新模块初始化/关闭失败不阻断原主站和原调度生命周期；不在启动时同步拉全市场。
- [x] 新模板和静态资源位于app内，可随当前Dockerfile进入镜像。

退出：A06认证和对应A07/A11结构项通过；必须从独立HTTP进程验证，不止单元调用。

### T4 — 目录、工作池与导入确认

依据plan §3.2–3.3、§5.1。

- [x] 两个初始空工作池；有序成员、版本控制、上限、去重统一由后端维护。空池不可运行/建任务；并发上限检查须原子化。
- [x] 全量目录服务端搜索分页、市场/板块/LOF筛选；分页和搜索不触发全市场行情扫描。
- [x] TXT统一解析器、编码/注释/分隔符、交易所与类型验证、行号及错误分组。
- [x] 预览15分钟、绑定会话和目录版本；取消无写入；确认时重验当前池版本与总量，一次事务添加。
- [x] 两份生产模板可下载；原模板179/96唯一成员核对；161226显示LOF，重复代码不占容量。
- [x] 目录刷新失败保留旧版本、不清空既有池；旧成员退市在结果中说明，不偷偷删掉。

退出：A02/A03通过，导入成功后换新HTTP客户端和新服务进程读回成员身份及顺序，不以toast成功代替。

### T5 — 有界取数、持久运行与结果

依据plan §5.2–5.3、§6.2/6.4、§7.1–7.3。

- [x] 独立GM qfq适配器，股票整段Sina回退；绝不使用共享hfq表或错误映射。
- [x] 完整区间输入缓存、内容摘要、同源/同复权日周线、24小时成功缓存和60秒失败缓存；新D整体重取qfq。
- [x] 冻结提交快照，202入队；成员身份/顺序来自池，名称/上市状态取最新有效目录并冻结版本，避免旧池漏掉ST变更。请求幂等、相同版本重复点击复用、刷新继续；HTTP不执行长计算。
- [x] 每证券结果及进度事务提交；完成/部分/失败/取消/中断均覆盖完整成员集合。
- [x] 执行限速、超时、预算、熔断与取消；execution_manifest持久记录生效值及进入取数/网络请求/缓存命中/未更新等独立计数，不能仅有常量；前端只显示业务限制。
- [x] 按同一持久报告查询详情及导出全部结果；排名保留原评分与稳定顺序。
- [x] 清理策略保留报告90天/输入14天；清理不破坏活跃运行或现有数据。

退出：A05/A07通过；完整操作与新进程读回后，结果总数、证券身份、R/D和池版本均一致。

### T6 — 任务快照、调度和恢复

依据plan §3.5、§7。

- [x] 工作池复制为命名任务；编辑成员不影响工作池，反向修改也不影响任务。
- [x] 每交易日/周末交易日/月末交易日，19:30/20:00/20:30；显示真实next_due_at。
- [x] 创建/编辑/暂停/恢复/归档/立即运行；旧run不可变，任务立即运行不推进定时时刻；恢复从下一有效时刻开始，不追补暂停期间。
- [x] 周期唯一、首次冻结版本、最多2次补跑、21:30截止；区分可恢复失败与历史不足等不可恢复原因。
- [x] 同时到期任务串行公平排队，队列满不丢定时周期；停机跨日不风暴式补跑。
- [x] 两真实隔离进程竞争锁/同slot；终止执行者后独立进程恢复，遗留run正确标中断；过期owner不能覆盖新状态。

退出：A08通过，有进程ID、slot/run_id及数据库读回证据。fake时钟可加速等待，但不是用mock函数调用次数代替执行结果。

### T7 — 独立金融页面

建议改动：`app/static/livermore/`；依据plan §3。

- [x] 独立登录/导航/资源，不加载原主站的大型业务脚本，不暴露原模拟盘操作。
- [x] 搜索勾选、跨页选择、添加/移除/清空、导入预览确认、保存反馈、冲突恢复。
- [x] 立即运行、进度、离开后返回、取消、三类结果/完整指标详情/所有页导出。
- [x] 定时任务命名、周期选择、复制成员、编辑/暂停/恢复/删除、历次结果跳转。
- [x] 截至日、股票完整周/ETF部分周、脚本估算成交额/特殊止损比率等金融含义准确。
- [x] 处理登录失效、取数未更新、全无命中、部分不可判断、队列满、文件全错等空/错状态。
- [x] 桌面与窄屏完成真实浏览器操作，保持克制视觉、清晰列对齐和键盘基本可用性；无开发运维面板。

退出：A10完整业务链通过；截图只是辅证，浏览器→HTTP→持久状态必须一致。

### T8 — 集成、负载与回归

- [x] 按A01–A11逐项回填，不只跑happy path；修完再复测，所有未通过项保持明确状态。
- [x] 300成员、5启用任务、缓存冷热、慢源/故障、取消、重启、多浏览器并改；记录有效并发、请求速率、墙钟、队列和结果数。
- [x] 主站健康/关键只读接口和交易调度状态与改前对照；验证新模块不写交易表、不触发order/close/cancel链路。
- [x] 对现有测试与干净基线差异逐项归类并清零新增失败；既有红项有证据说明。
- [x] 覆盖共享Redis清空后的池/报告读回、会话失效，及数据库连接丢失时不绕过执行者所有权。
- [x] 建立A11的上线前快照与回滚验证材料，但不自行部署生产。

退出：全部适用验收PASS，或留下精确的外部阻塞和已完成部分；有阻塞时不得写“已全部闭环”。

### T9 — 交付与上线前核对

- [x] 代码变更范围、部署影响、新表/配置/资源清单和已知缺口回填本清单。
- [x] 数据源登记更新到实际实现，不把未验证兜底登记为稳定能力。
- [ ] 实际用户账号凭证一次性交付方式、HTTPS入口、非盘中部署窗口得到确认（待用户上线授权时提供）。
- [x] 根据实际实现提供完整可执行的部署/回滚步骤，包含前检查、逐步失败停止、后读回；不能让用户拼接前几轮片段。
- [x] 向用户说明“代码与验证就绪”和“已部署验收”是不同状态，生产部署等待明确授权。

退出：形成可部署交付。用户未授权上线不是编码失败，也不允许把生产上线验收标PASS。授权后按A11的生产检查执行；本次文档任务不包含该操作。

#### T9.1 首次交付的部署与回滚操作单（R1-09 已否决，不可执行；保留供修订）

1. **前置门禁（任一不满足立即中止）**
   - 时间窗口：非沪深交易及模拟盘收盘结算预热敏感窗口（建议交易日 `17:30–18:50` 或 `20:30` 后，或周末）。
   - 用户已确定固定登录密码明文交付渠道，并本地生成哈希写入待部署 `.env`（不入 Git、不打印终端日志）：
     ```bash
     .venv/bin/python -c 'import getpass; from app.services.livermore_auth import hash_password; print("LIVERMORE_USERNAME=livermore"); print("LIVERMORE_PASSWORD_HASH=\x27" + hash_password(getpass.getpass("Livermore Password: ")) + "\x27")'
     ```
   - 确认外部反向代理 `/livermore` 是否启用 HTTPS（若 HTTPS，反向代理须透传 `X-Forwarded-Proto: https` 以启用 `Secure` Cookie）。
2. **上线前生产快照读回（保存改前基线）**
   ```bash
   ssh qh 'cat /root/services/q-hunter/current-image; curl -fsS http://127.0.0.1:44000/health; curl -fsS http://127.0.0.1:44000/api/system/config'
   ```
3. **执行标准部署（单步失败由 `set -euo pipefail` 自动停止并回滚上一镜像）**
   ```bash
   ./deploy_remote.sh
   ```
   - 镜像只复制 `app/`（含 `app/api/livermore.py`、`app/domain/livermore/`、`app/services/livermore_*.py`、`app/static/livermore/` 及两份池模板）；启动时 `init_db()` 幂等创建 6 张普通 PostgreSQL 表（`livermore_instruments`、`livermore_catalog_versions`、`livermore_pools`、`livermore_runs`、`livermore_results`、`livermore_market_snapshots`），不改既有表、不建 hypertable；后台 worker 自动执行首次证券目录刷新（10 分钟预算、1 次/秒限速，不阻塞应用启动）。
4. **上线后强制读回核对（任一项失败即转步骤 5 回滚）**
   - 核对新容器与原模拟盘健康：`ssh qh 'cat /root/services/q-hunter/current-image && curl -fsS http://127.0.0.1:44000/health && curl -fsS http://127.0.0.1:44000/api/system/config'`（确认 `paper_trading_scheduler_running=true`、`15:35 GMT+8` 未变）。
   - 核对未登录拦截：`curl -i -s http://127.0.0.1:44000/livermore/api/pools/stock` 必须返回 `401`。
   - 登录 `/livermore` 页面验证目录已发布、模板下载正常，并用 3 只股票 + 3 只 ETF（含 `161226`）执行一次小池筛选，从 PostgreSQL 读回 `livermore_runs` / `livermore_results` 确认持久化一致，且 `paper_trades` / `paper_positions` / `daily_bars` 无新增副作用写入。
5. **一键回滚步骤（保留用户池与历史报告，不 DROP `livermore_*` 新表）**
   ```bash
   ssh qh 'set -euo pipefail
   PREV="$(cat /root/services/q-hunter/previous-image)"
   test -n "$PREV"
   docker rm -f q_hunter_app >/dev/null 2>&1 || true
   docker run -d --name q_hunter_app --restart unless-stopped --network q_hunter_net --add-host "host.docker.internal:host-gateway" --env-file /root/services/q-hunter/.env -p 44000:44000 "$PREV"
   for i in $(seq 1 30); do curl -fsS http://127.0.0.1:44000/health >/dev/null && break; sleep 2; done
   printf "%s\n" "$PREV" > /root/services/q-hunter/current-image
   curl -fsS http://127.0.0.1:44000/api/system/config'
   ```
   - 旧版镜像未注册 `livermore_*` ORM 模型与路由，会自动忽略数据库中保留的 6 张 `livermore_*` 表，用户已保存的工作池、定时任务与历史报告完整留存。

#### T9.2 R2 提交的部署与回滚操作单（历史版本，独立复评未通过，不得执行；R2-07）

1. **前置门禁（任一不满足立即中止）**
   - 时间窗口：非沪深交易及模拟盘收盘结算预热敏感窗口（建议交易日 `17:30–18:50` 或 `20:30` 后，或周末）。
   - 先备份本地与远端 `.env`（注意 `deploy_remote.sh:276` 会在部署健康检查通过后删除临时 `$REMOTE_ENV_BACKUP`，因此必须单独保留持久 `.env.pre-livermore.bak` 供事后手工回滚恢复）：
     ```bash
     cp -p .env .env.pre-livermore.bak
     ssh qh 'cp -p /root/services/q-hunter/.env /root/services/q-hunter/.env.pre-livermore.bak'
     ```
   - 生成无引号、无 `$` 的冒号分隔 `scrypt:16384:8:1:<salt>:<dk>` 哈希追加到本地 `.env`（`docker run --env-file` 原样读取，不写引号，不入 Git、不回显密码）：
     ```bash
     .venv/bin/python -c 'import getpass; from app.services.livermore_auth import hash_password; pw = getpass.getpass("Livermore Password: "); print("LIVERMORE_USERNAME=livermore"); print("LIVERMORE_PASSWORD_HASH=" + hash_password(pw))'
     ```
   - 确认反向代理若启用 HTTPS，仅受信任本机反代透传 `X-Forwarded-Proto: https`。
2. **上线前生产快照读回（保存改前基线）**
   ```bash
   ssh qh 'cat /root/services/q-hunter/current-image; curl -fsS http://127.0.0.1:44000/health; curl -fsS http://127.0.0.1:44000/api/system/config'
   ```
3. **执行标准部署（失败由 `deploy_remote.sh` 自动回滚）**
   ```bash
   ./deploy_remote.sh
   ```
   - `COPY app ./app` 打包 `app/api/livermore.py`、`app/domain/livermore/`、`app/services/livermore_*.py`、`app/static/livermore/` 及非公开资源目录 `app/resources/livermore/templates/{stock_pool,etf_pool}.txt`；启动时 `init_db()` 幂等创建 6 张普通 PostgreSQL 表（0 张 hypertable），后台 worker 按 1 次/秒限速刷新目录，不阻塞主站启动。
4. **上线后强制读回核对（任一项失败立即执行步骤 5 回滚）**
   - 主站与调度核对：`ssh qh 'cat /root/services/q-hunter/current-image && curl -fsS http://127.0.0.1:44000/health && curl -fsS http://127.0.0.1:44000/api/system/config'`。
   - 静态隔离与认证门禁核对：`curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:44000/livermore/static/templates/stock_pool.txt` 必须为 `404`；`curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:44000/livermore/api/templates/stock` 未登录必须为 `401`。
   - 登录 `/livermore` 验证模板下载 `200`、目录已发布，执行 3 股 + 3 ETF（含 `161226`）小池筛选并从 PG 读回核对 `livermore_runs`/`livermore_results`，确认 `paper_trades_v2`/`paper_positions`/`daily_bars` 零新增副作用。
5. **一键回滚步骤（恢复旧 `.env`、保留 `livermore_*` 表数据、健康检查耗尽即非零退出且绝不覆盖 `current-image`）**
   ```bash
   ssh qh 'set -euo pipefail
   SVC_DIR="/root/services/q-hunter"
   PREV="$(cat "$SVC_DIR/previous-image")"
   test -n "$PREV"
   if [ -f "$SVC_DIR/.env.pre-livermore.bak" ]; then
     cp -p "$SVC_DIR/.env.pre-livermore.bak" "$SVC_DIR/.env"
   fi
   docker rm -f q_hunter_app >/dev/null 2>&1 || true
   docker run -d --name q_hunter_app --restart unless-stopped \
     --network q_hunter_net --add-host "host.docker.internal:host-gateway" \
     --env-file "$SVC_DIR/.env" -p 44000:44000 "$PREV"
   ok=0
   for i in $(seq 1 30); do
     if curl -fsS http://127.0.0.1:44000/health >/dev/null 2>&1; then
       ok=1
       break
     fi
     sleep 2
   done
   if [ "$ok" -ne 1 ]; then
     echo "ERROR: 回滚容器 30 次健康检查全部失败，已停止且未覆盖 current-image" >&2
     exit 1
   fi
   printf "%s\n" "$PREV" > "$SVC_DIR/current-image"
   curl -fsS http://127.0.0.1:44000/api/system/config'
   ```
   - 如同步修改过本机 `.env`，本机执行 `cp -p .env.pre-livermore.bak .env`。

#### T9.3 R3 修订版可执行部署与回滚操作单（幂等落盘、回滚前置校验与调度读回确认；R2-07）

1. **前置门禁与凭证幂等安装（任一不满足立即中止）**
   - 时间窗口：非沪深交易及模拟盘收盘结算预热敏感窗口（建议交易日 `17:30–18:50` 或 `20:30` 后，或周末）。
   - 先备份远端 `.env`（`deploy_remote.sh:276` 会在部署健康检查通过后删除临时 `$REMOTE_ENV_BACKUP`，因此必须保留独立 `.env.pre-livermore.bak` 供事后手工回滚恢复）：
     ```bash
     ssh "${REMOTE_HOST:-qh}" 'cp -np /root/services/q-hunter/.env /root/services/q-hunter/.env.pre-livermore.bak && chmod 600 /root/services/q-hunter/.env.pre-livermore.bak'
     ```
   - 在本机工作树根目录执行幂等落盘命令（首次自动建立本机 `.env.pre-livermore.bak` `0600` 备份且重跑不覆盖基线备份，原子写入无引号无 `$` 的 `scrypt:16384:8:1:<salt>:<dk>`，写后自动重读校验单键唯一与 `verify_password`，仅输出脱敏状态 JSON，绝不回显明文密码或哈希）：
     ```bash
     .venv/bin/python -c 'import getpass, json, os, sys; from app.services.livermore_auth import install_env_credentials; pw = getpass.getpass("Livermore Password: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\r\n"); print(json.dumps(install_env_credentials(os.environ.get("LOCAL_ENV_FILE", ".env"), "livermore", pw), ensure_ascii=False))'
     ```
   - 确认反向代理若启用 HTTPS，仅受信任本机反代透传 `X-Forwarded-Proto: https`。
2. **上线前生产快照读回（保存改前基线）**
   ```bash
   ssh "${REMOTE_HOST:-qh}" 'cat /root/services/q-hunter/current-image; curl -fsS http://127.0.0.1:44000/health; curl -fsS http://127.0.0.1:44000/api/system/config'
   ```
3. **执行标准部署（失败由 `deploy_remote.sh` 自动回滚）**
   ```bash
   ./deploy_remote.sh
   ```
4. **上线后强制读回核对（任一项失败立即执行步骤 5 回滚）**
   - 主站与调度核对：`ssh "${REMOTE_HOST:-qh}" 'cat /root/services/q-hunter/current-image && curl -fsS http://127.0.0.1:44000/health && curl -fsS http://127.0.0.1:44000/api/system/config'`。
   - 静态隔离与认证门禁核对：`curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:44000/livermore/static/templates/stock_pool.txt` 必须为 `404`；`curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:44000/livermore/api/templates/stock` 未登录必须为 `401`。
   - 登录 `/livermore` 验证模板下载 `200`、目录已发布，执行 3 股 + 3 ETF（含 `161226`）小池筛选并从 PG 读回核对 `livermore_runs`/`livermore_results`，确认 `paper_trades_v2`/`paper_positions`/`daily_bars` 零新增副作用。
5. **一键回滚步骤（先校验备份与旧镜像存在才动现网容器；先通过健康与调度配置读回再更新 `current-image`）**
   ```bash
   ssh "${REMOTE_HOST:-qh}" 'set -euo pipefail
   SVC_DIR="${SVC_DIR:-/root/services/q-hunter}"
   CONTAINER_NAME="${CONTAINER_NAME:-q_hunter_app}"
   NETWORK_NAME="${NETWORK_NAME:-q_hunter_net}"
   APP_PORT="${APP_PORT:-44000}"
   MAX_ATTEMPTS="${MAX_ATTEMPTS:-30}"
   test -s "$SVC_DIR/previous-image"
   test -f "$SVC_DIR/.env.pre-livermore.bak"
   PREV="$(tr -d "\r\n" < "$SVC_DIR/previous-image")"
   test -n "$PREV"
   docker image inspect "$PREV" >/dev/null 2>&1
   cp -p "$SVC_DIR/.env.pre-livermore.bak" "$SVC_DIR/.env"
   chmod 600 "$SVC_DIR/.env"
   docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
   docker run -d --name "$CONTAINER_NAME" --restart unless-stopped \
     --network "$NETWORK_NAME" --add-host "host.docker.internal:host-gateway" \
     --env-file "$SVC_DIR/.env" -p "${APP_PORT}:44000" "$PREV"
   ok=0
   for i in $(seq 1 "$MAX_ATTEMPTS"); do
     if curl -fsS "http://127.0.0.1:${APP_PORT}/health" >/dev/null 2>&1; then
       ok=1
       break
     fi
     sleep 2
   done
   if [ "$ok" -ne 1 ]; then
     echo "ERROR: 回滚容器健康检查未通过，已停止且未覆盖 current-image" >&2
     exit 1
   fi
   SYS_CFG="$(curl -fsS "http://127.0.0.1:${APP_PORT}/api/system/config")"
   printf "%s" "$SYS_CFG" | grep -q "\"paper_trading_scheduler_running\""
   printf "%s\n" "$PREV" > "$SVC_DIR/current-image"'
   ```
   - 如同步修改过本机 `.env`，本机执行 `cp -p .env.pre-livermore.bak .env`。

## 4. 编码agent遇到阻塞时怎么做

| 阻塞 | 自主完成部分 | 需要用户/外部的具体动作 |
|---|---|---|
| 某行情/目录源不可用 | 保留证据、继续规则/数据模型/UI/隔离测试，按plan可用路径推进 | 仅在没有合法可用源且影响核心覆盖时，请用户裁决接入替代源；不要求用户手工粘贴常规日志 |
| 无安全隔离库/Redis | 可继续纯计算和静态工作，禁止连接生产验证写路径 | 请求提供/授权建立隔离实例，不申请生产写权限替代 |
| 策略代码与plan发现新差异 | 记录具体输入和两边结果，其他无依赖项继续 | 涉及D1–D3变化时集中请求裁决；不得替用户“修正算法” |
| 账号/HTTPS尚未确定 | 用隔离环境测试凭证完成编码验证 | 上线前提供固定密码或授权生成，并确认访问入口 |
| 部署未授权 | 完成全部可本地验证工作，提交精确交付说明 | 用户明确授权并选择非盘中窗口后才执行 |

## 5. 变更与证据回填

每项完成即回填，证据应定位到实际文件/命令/运行编号/数据库快照，而不是“已实现”自述。

| 日期 | 任务ID | 实际改动文件 | 验收ID及证据位置 | 结果/剩余问题 |
|---|---|---|---|---|
| 2026-11-17 | 文档准备 | plan/tasklist/acceptance 三份文档 | plan §2已有调研证据 | 未编码、未部署 |
| 2026-11-17 | 文档自查 | 三份文档 | 关键股票/ETF公式回查源码；6个本地链接、T0–T9/A01–A11引用、代码围栏及6份参考文件SHA-256校验通过 | 仅文档自查完成；功能验收仍为NOT_RUN。AFT诊断类别关闭，未据此宣称诊断通过 |
| 2026-11-18 | T0 | `app/core/config.py`、`app/db/models.py`、`app/main.py`、`app/services/bridge_adapter.py`、`/tmp/livermore_acceptance/env.sh` | A01：6份参考原件与2份生产模板SHA-256字节一致；受跟踪改动仅4文件(+225/-4)；全量 `pytest` `782 passed, 0 failed`（`/tmp/livermore_acceptance/pytest_baseline.txt`） | DONE；无生产库连接或交易配置改动 |
| 2026-11-18 | T1、T4 | `app/services/livermore_catalog.py`、`app/services/livermore_child.py`、`app/services/livermore_import.py`、`app/services/livermore_service.py`、`app/static/livermore/templates/*` | A02、A03：午休隔离库真实GM目录刷新（stock `v6`=5223只沪深四板块含ST、0只BJ/B股；ETF `v5`=1810 ETF+405 LOF，上交所官方`stat_date=2026-11-17` 925只+深交所官方772只，GM精确批量2215请求/2143返回，`missing=[]`、`unexplained=[]`）；`a02_a05_contracts.py` 31/31 PASS、`a03_import.py` 44/44 PASS | DONE；修复同花顺单请求偶发重置保留既有已确认成员及 `verify_new_codes` 过滤B股/北交所 |
| 2026-11-18 | T2 | `app/domain/livermore/{__init__,contracts,stock_engine,etf_engine,windows}.py` | A04：`a04_compare.py` 5699/5699 PASS（两份股票脚本+ETF脚本逐指标/逐条件/评分/参考价对照，含EMA相等、P×V与amount反向、舍入跨边界、-5%保底纯函数）、`a04_windows.py` 4980/4980 PASS | DONE |
| 2026-11-18 | T3、T5 | `app/db/models.py`、`app/api/livermore.py`、`app/services/livermore_{auth,redis,data,limits,runtime,service,worker}.py` | A05、A06、A07、A11.1：`http_smoke.py` 31/31 PASS、`a07_runs.py` 42/42 PASS + 重启独立进程 `a07_readback.py` 4/4 PASS + `cleanup_exec.py` 5/5 PASS；午休低频真实源 `a05_real.py` 33/33 PASS（run #122/#123，`SHSE.561970` 5根不足历史、`SZSE.000010 *ST美丽`）；`a11_isolation.py` 23/23 PASS | DONE；修复 `_save_snapshot` 既有哈希未更新 `bars_body/fetched_at`、登录限流误计成功登录、`Origin: null` 拦截、并发上限事务锁 |
| 2026-11-18 | T6 | `app/services/livermore_schedule.py`、`app/services/livermore_worker.py` | A08：`a08_schedule.py` 50/50 PASS（真实双进程锁竞争、同slot唯一、强杀进程A后进程B恢复接管、旧 `owner_token` 写回拒绝、+30/+60补跑与21:30截止、短周/月末/跨年） | DONE；修复 `_schedule_retries` 跨钟源比较与 API 时间戳输出统一转 `Asia/Shanghai` |
| 2026-11-18 | T7 | `app/static/livermore/{index.html,app.js,style.css}` | A06、A10：单一 session `livermore-acc-d564f8f3e6a8` 运行 `a10_browser_e2e.py` 72/72 PASS（桌面1280×800与窄屏390×844全链路+PG读回，结束已 `close`） | DONE；修复登录错误401被前端误拦截为“登录已失效”、409冲突保留勾选、刷新恢复最近运行、ETF脚本止损与回撤区分 |
| 2026-11-18 | T8、T9 | `docs/datasource/data-source-registry.md`、`docs/livermore/livermore-screener-{plan,tasklist,acceptance}.md` | A09：`a09_load.py` 29/29 PASS、`a09_phase2.py http` 9/9 PASS（300冷缓存run #67 `300.7s`、`limiter_min_launch_gap_s≥1.002s`、热缓存run #68 `6.07s` 0请求）、`a09_phase2.py offline` 9/9 PASS（90d/14d容量估算 `591.28 MB`）；A11.1 PASS | DONE；A11.2 生产部署未授权，保持 `BLOCKED（待用户授权上线）` |
| 2026-11-18 | R2：T1–T9 全项退回修复与补核 | `app/api/livermore.py`、`app/domain/livermore/windows.py`、`app/services/livermore_{auth,catalog,child,data,schedule,service,worker}.py`、`app/static/livermore/app.js`、`app/resources/livermore/templates/{stock_pool,etf_pool}.txt`（移除 `app/static/livermore/templates/`）、`docs/livermore/livermore-screener-{plan,tasklist,acceptance}.md` | 全部 R2 证据独立落盘于 `/tmp/livermore_acceptance_r2/`（原 `livermore_acceptance` 库、Redis DB `0` 及 `/tmp/qh-lv-review-r1-*` 原样未动）：① `r2_build_catalog.py`（R1-06 清洁重建 stock `v1`=5223、ETF `v1/v2`=2143，`existing_catalog=0`、72条仅三方无官方/GM代码全入 `pending_type`）；② `r2_verify_r1_counterexamples.py` `41/41 PASS`（R1-01..05、07 + 补核 1/2/3/4A）；③ `a09_r2_load_bounds.py` `14/14 PASS`（冷300 run `#56` `302.82s` 客户端启动间隔 `1.000055s`、热300 run `#57` `8.96s` 行情与总上游均为 `0` 请求、5任务并发 `#58–#62`+手动穿插、10s超时、5错熔断、预算截止）；④ `a10_r2_browser.py` `20/20 PASS`（单 session `livermore-r2-d564f8f3e6a8`，含双窗口 `409` 三路合并 `v3→v4→v5`、任务导入、原因筛选、390px窄屏，结束已 `close`）；⑤ `a11_r2_deploy_and_isolation.py` `10/10 PASS`（T9.2 容器 `--env-file` 登录 `200`、回滚健康失败 `rc=1` 不改 `current-image`、`b8ab81b` 历史建库升级 x2 与 3 组独立单故障进程）；⑥ `a04` `5699+4980 PASS`、`pytest` `782 passed` | R2 独立复评退回（见 `acceptance.md#pi-r2`） |
| 2026-11-18 | R3：P0（`R2-01`）优先闭环与在途 `R2-02`–`R2-07` 一致性收拢冻结 | `app/services/livermore_{auth,catalog,child,data,schedule,service,worker}.py`、`docs/livermore/livermore-screener-{tasklist,acceptance}.md` | 候选指纹 `4f2c6b857e0de55db4dac4daf6fef87d7bfecc7ff04a13036bb77ef3685dc9be`（`/tmp/livermore_acceptance_r3/r3_app_manifest.txt`）；新建 `livermore_acceptance_r3` / Redis DB `2` 独立验证：`r3_verify_suite.py` `9/9 PASS`（含 `R2-01` 真实双进程断锁目录发布与运行快照门禁 + 第三进程读回、双 Uvicorn 正常启动与 `R2-02`–`R2-07` 快验）、`r3_p0_boot_publish_positive.py` 冷启动全量发布 `stock v1=5223` + `etf v1=2143` + 第三进程读回 `PASS`、`pytest` `782 passed`、`a04` `5699+4980 PASS` | 候选已冻结，待 Pi 独立复评与部署 |
