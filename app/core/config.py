from pathlib import Path
from urllib.parse import quote_plus, urlsplit, urlunsplit

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _build_default_postgres_url(
    host: str,
    port: int,
    name: str,
    user: str,
    password: str,
) -> str:
    quoted_user = quote_plus(user)
    quoted_password = quote_plus(password)
    return f"postgresql+psycopg://{quoted_user}:{quoted_password}@{host}:{port}/{name}"


def _mask_database_url(database_url: str) -> str:
    parts = urlsplit(database_url)
    if not parts.scheme or not parts.netloc:
        return database_url

    masked_auth = ""
    if parts.username:
        masked_auth = parts.username
        if parts.password is not None:
            masked_auth += ":******"
        masked_auth += "@"

    hostname = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    masked_netloc = f"{masked_auth}{hostname}{port}"
    return urlunsplit(
        (parts.scheme, masked_netloc, parts.path, parts.query, parts.fragment)
    )


class Settings(BaseSettings):
    # ---------- 基础 ----------
    app_name: str = "Q Hunter"
    app_version: str = "2.0.0"

    # ---------- 运行环境 ----------
    # 影响启动时的强校验（如 prod 下强制 LLM），不影响默认的数据源/调度器开关。
    # 合法取值：dev | staging | prod。其它值视为 dev。
    env: str = "dev"

    # ---------- 数据库 ----------
    database_url: str | None = None
    database_host: str = "127.0.0.1"
    database_port: int = 5432
    database_name: str = "q_hunter"
    database_user: str = "postgres"
    database_password: str = "postgres"
    database_echo: bool = False
    database_pool_size: int = 10
    database_max_overflow: int = 20
    database_pool_timeout: int = 30
    database_pool_recycle: int = 1800
    database_connect_timeout: int = 30

    # ---------- Redis ----------
    redis_host: str = "127.0.0.1"
    redis_port: int = 6379
    redis_db: int = 0
    redis_password: str | None = None
    redis_ttl_daily_bars: int = 7 * 24 * 60 * 60
    redis_ttl_static: int = 24 * 60 * 60

    # ---------- LLM (OpenAI 兼容协议) ----------
    llm_provider_type: str = "disabled"  # openai | disabled
    llm_api_key: str | None = None
    llm_base_url: str | None = None
    llm_model: str = "gpt-4o-mini"
    llm_temperature: float = 0.1
    llm_max_tokens: int = 2048
    llm_batch_size: int = 20
    llm_timeout: int = 30
    llm_call_budget_per_run: int = 500

    # ---------- 事件 / 公告 ----------
    event_market_max_pages: int = 20

    # ---------- AkShare ----------
    akshare_cache_to_local: bool = True

    # ---------- 北向资金 provider chain（P0 §2.1 a 整改，2026-05-09） ----------
    # 主链失败或 lag 超阈值时，按 chain 顺序回落。支持的源：xueqiu / akshare / eastmoney。
    # 默认 "xueqiu,akshare"：雪球优先（snapshot_date 紧跟交易日），akshare 作为
    # 兜底节点（AkShare 上游 stock_hsgt_hold_stock_em 未来恢复时仍可切回主源）。
    # 实测 `value_unit="10000_cny" / value_semantics="today_net_buy_estimate"` 契约
    # 必须严格一致，否则在 MarketFlowProvider 层会被视为 schema_drift 跳过。
    northbound_provider_chain: str = "xueqiu,akshare"

    # ---------- 巨潮公告 ----------
    cninfo_request_interval: float = 0.5

    # ---------- gmtrade_bridge ----------
    gm_provider_enabled: bool = True
    gmtrade_bridge_base_url: str = "http://127.0.0.1:47001"
    gmtrade_bridge_bearer_token: str = ""
    gmtrade_bridge_account_id: str = ""

    # ---------- StockDB（经 gmtrade_bridge 只读代理；2026-07-13 upgrade 默认启用） ----------
    # 主链路：日线非价格字段补源 + 股本/估值批量补源。
    # 分钟线：默认启用 shadow 读取与盘后观察，默认不写 minute_bars。
    stockdb_enabled: bool = True
    stockdb_bridge_timeout: int = 10
    # daily_bars 落库前按序列前收 close 自算三列（pct_change/amplitude/change）：
    # 新浪/GM 源均不返回三列，历史长期 NULL；已有源（StockDB/GM enrich）赋值优先，
    # 仅填 NULL 位置。2026-09-28 实测东财/腾讯 src 均不可靠后的落地方案。
    daily_bars_derive_derived_fields_enabled: bool = True
    # bridge 明确返回 503 后的进程级冷却时间；结束后仅放行一个半开探针。
    stockdb_circuit_breaker_cooldown_seconds: int = 300
    # 批量接口客户端超时须 > bridge STOCKDB_BATCH_TOTAL_TIMEOUT_SECONDS（默认 20）
    stockdb_batch_timeout: int = 25
    stockdb_daily_fallback_enabled: bool = True
    stockdb_share_info_enabled: bool = True
    # P3-A 全市场截面：实测 7516 行 / 约 14s，仅盘后使用（bridge 侧同时有交易时段护栏）。
    stockdb_cross_section_enabled: bool = True
    # 截面重查询客户端超时，须大于 bridge STOCKDB_HEAVY_TIMEOUT_SECONDS（默认 150）；
    # bridge 进程内实测 31–55s（独立进程直读仅 14.4s，GIL 竞争导致）。
    stockdb_cross_section_timeout: int = 180
    # 低于该阀值的批量请求仍走逐票 batch，避免为少量标的拉全市场。
    stockdb_cross_section_min_symbols: int = 50
    stockdb_cross_section_cache_ttl: int = 1800
    # P3-B 复权因子：hfq=raw*cum；与 Sina hfq 为每标的常数比例（qh 2026-07-26 实测）。
    stockdb_adjust_factor_enabled: bool = True
    # 仅 Sina 与 GM 双失败时整段同源兜底；结果不写磁盘缓存、不写 daily_bars。
    stockdb_daily_price_fallback_enabled: bool = True
    # P3-C 板块镜像（source=ths）；用于 akshare THS 成分股接口被移除后的断链修复。
    stockdb_boards_enabled: bool = True
    stockdb_realtime_turnover_helper_enabled: bool = True
    stockdb_minute_fallback_enabled: bool = True
    # 盘后 warmup 不自动跑 shadow；仅 /free-stockdb-upgrade-observe 或 observe API 手动触发。
    stockdb_cache_warmup_enabled: bool = False
    # 未通过覆盖率 99% + 连续 5 日 shadow 验收前必须 false。
    stockdb_minute_write_enabled: bool = False
    # 缩短验证路径：默认小样本 shadow；观察 skill 可传更大 max_symbols/days。
    stockdb_shadow_max_symbols: int = 20
    stockdb_shadow_max_days: int = 5
    stockdb_shadow_expected_1m_bars: int = 240

    # ---------- StockDB 镜像读取（MCP 已于 2026-08-20 退役）----------
    # 公共服务器（8.138.149.215）实测不可达且风控投喂 mock 数据，在线 MCP
    # 全链路已退役（docs/datasource/stockdb-mcp-retirement-plan-20260820.md）。
    # 镜像表自此无写入方，以下仅剩读取侧的新鲜度阈值（超阈值按 MISSING_DATA
    # 处理，不用陈旧值冒充新值）。
    stockdb_mcp_money_flow_max_lag_days: int = 2

    # ---------- Eastmoney 直连兜底（2026-08-12 qh 复测推翻 2026-04-29 全量禁令）----------
    # 禁令的真实对象是 push2his / push2 两组域名（实测 0/100）；push2test /
    # push2delay 在 qh 出口 IP 上 100% 可用。host 白名单硬编码在
    # app/services/data/eastmoney_quote_client.py，配置项不得放开被 block 的 host。
    eastmoney_fallback_enabled: bool = True
    # 客户端级限速：实测 ≤15 qps 零 RST（p95 0.15s），20~30 qps 起服务端排队；
    # 取 12 qps 留 20% 余量。所有东财直连（资金流/逐笔/龙虎榜）共享同一令牌桶。
    eastmoney_quote_max_qps: float = 12.0
    eastmoney_quote_timeout_seconds: float = 6.0
    # money_flow_daily 兜底：StockDB MCP 失败/无目标日行时补齐（source=eastmoney_fflow）
    eastmoney_money_flow_fallback_enabled: bool = True
    # 单票回补历史深度（上游硬上限 67 个交易日，超出无效）
    eastmoney_money_flow_history_days: int = 10
    # tick 兜底：details/get 仅有**当日**逐笔，历史日期不适用，必须由调用方门控
    eastmoney_tick_enabled: bool = True
    # 龙虎榜席位镜像：RPT_BILLBOARD_DAILYDETAILSBUY/SELL → billboard_daily（T+0）
    eastmoney_billboard_seat_mirror_enabled: bool = True

    # ---------- 盘中 tick 协调器（2026-08-12 能力边界实测后放宽）----------
    # 旧值 12 次/周期 = 0.2 qps，运行池 150~250 需 15 分钟才轮转一圈，4 个 tick
    # 策略近 4 日 96245/96245 全 missing_data。实测单次 pos=-200 仅 5.2KB/0.12s，
    # 故按「运行池全量每周期刷新」重设，并用 qps + 墙钟双闸防止拖垮 60s 周期。
    tick_max_fetches_per_cycle: int = 300
    tick_max_fetches_per_day: int = 72000
    # 正缓存 TTL：90s > 60s 周期，保证同周期内重复评估命中缓存、跨周期必刷新
    tick_cache_ttl_seconds: float = 90.0
    tick_negative_cache_ttl_seconds: float = 120.0
    # 单周期用于 tick 取数的墙钟预算（秒）：超出即让路，保护下单截止时间
    tick_cycle_fetch_budget_seconds: float = 25.0
    # 周期开始时的并发预取线程数（受客户端 12 qps 令牌桶统一约束）
    tick_prefetch_workers: int = 4
    tick_fetch_timeout_seconds: float = 4.0

    # ---------- 模拟交易调度器 ----------
    # 15:35：对齐 StockDB 日 k 盘后约 15:30 更新，便于 daily_bars 走全市场截面主源；
    # 详见 docs/harness/daily-bars-loop-stockdb-batch-plan-20260812.md
    paper_trading_execute_hour: int = 15
    paper_trading_execute_minute: int = 35
    paper_trading_max_backfill_days: int = 5
    # 日级 worker 耗时埋点（观测设施）：分步耗时 + provider 回源计数写入
    # session.input_manifest.daily_perf，用于定位"日级执行拖到 20:00"的真实瓶颈。
    # 纯只读计时，未激活线程全部 no-op；观测期结束后按实测结论决定去留。
    paper_trading_daily_perf_probe_enabled: bool = True
    # 日级 worker stuck 检测阈值（秒）：仅用于运维告警，不中止挂起线程。
    # 真实耗时受 evaluate 逐标冷拉取影响常达数小时（实测 08-11 约 4.8h），固定 600s
    # 会误报 stuck；基线给到 6h，并叠加上次真实耗时 + 安全裕度作为自适应下限。
    paper_trading_daily_worker_timeout_seconds: int = 21600
    # 自适应下限相对上次真实耗时的安全裕度倍数（仅当存在上次 profile 时生效）
    paper_trading_daily_worker_timeout_safety_factor: float = 1.5
    # 自适应下限的绝对上限（秒），避免上次异常超时把阈值撑得过大
    paper_trading_daily_worker_timeout_max_seconds: int = 43200

    # ---------- 账户浮盈落袋（Profit Sweep）默认配置；启用时冻结写入台账行 ----------
    # 2026-10-23：触发线与锁定比例已停用，结算不读这两个配置。保留字段是为了旧环境变量
    # 不使启动失败；值固定为停用哨兵，不再表示 50% / 2% 门槛仍生效。
    paper_trading_sweep_ratio: float = 1.0
    paper_trading_sweep_trigger_pct: float = 0.0
    paper_trading_sweep_step: float = 1000.0
    # 背书缺口判定容差（元）
    paper_trading_sweep_backing_epsilon: float = 1.0
    # Phase 2 主动变现执行器：默认关闭；Phase 1 稳定后方可启用（影子期 1 交易日 + enable 后验收，见 profit-sweep-design §11.1）
    paper_trading_sweep_realization_enabled: bool = False
    # 单日变现上限（元，0 表示不额外截断，仅受 pending_realization 约束）
    paper_trading_sweep_realization_daily_cap: float = 0.0
    # 卖出费用保守估算（无订单级配置时使用；整笔累计口径）
    paper_trading_sweep_sell_commission_rate: float = 0.0003  # 万三偏高
    paper_trading_sweep_sell_stamp_tax_rate: float = 0.001  # 千一
    paper_trading_sweep_sell_transfer_fee_rate: float = 0.00001  # 万分之 0.1
    paper_trading_sweep_sell_min_commission: float = 5.0

    # ---------- 模拟交易盘中执行 ----------
    paper_trading_intraday_interval_seconds: int = 60
    paper_trading_intraday_entry_start: str = "09:40"
    paper_trading_intraday_entry_end: str = "14:50"
    paper_trading_intraday_exit_start: str = "09:30"
    paper_trading_intraday_exit_end: str = "14:55"
    paper_trading_intraday_quote_cache_seconds: int = 15
    paper_trading_intraday_runtime_candidate_limit: int = 600
    paper_trading_intraday_load_target_ratio: float = 0.70
    paper_trading_intraday_load_overrun_ratio: float = 1.20
    paper_trading_intraday_load_ewma_alpha: float = 0.30
    paper_trading_intraday_load_min_candidate_budget: int = 100
    # 恢复先用小批真实候选探测，成功后回到正常预算；持仓不受此上限限制。
    paper_trading_intraday_load_half_open_candidate_budget: int = 12
    paper_trading_intraday_load_reserved_seconds: int = 10
    paper_trading_intraday_load_fail_max: int = 3
    paper_trading_intraday_load_reset_timeout_seconds: int = 120

    # ---------- PyTDX（盘中行情备选） ----------
    pytdx_enabled: bool = False
    pytdx_hosts: str = ""

    # ---------- 缓存增量调度器 ----------
    cache_scheduler_enabled: bool = True
    # 新浪日线在 16:00 时常未产出当日收盘 K 线，过早运行会导致 daily_bars 永远滞后 1 天；
    # 调整至 18:30 并配合覆盖率校验重试，兼顾收盘后补齐与避开 19:00 其他后台任务。
    cache_scheduler_hour: int = 18
    cache_scheduler_minute: int = 30

    # ---------- 订单委托消息推送（Bark；面向跟单订阅者，纯旁路） ----------
    # 委托落库后向 iOS Bark 通道推送通知；发送在守护线程中 fire-and-forget，
    # 任何失败只记 warning，绝不阻塞下单主链路。device key 在 .env 注入。
    order_notify_enabled: bool = False
    order_notify_bark_server_url: str = "https://api.day.app"
    order_notify_bark_device_key: str | None = None
    order_notify_timeout_seconds: float = 3.0
    # Bark App 内的消息分组标签
    order_notify_group: str = "q-hunter"

    # ---------- 决策快照 retention（Phase B-11） ----------
    # 小于等于 0 表示禁用 retention（不删除）。
    # 默认保留 90 天的 DecisionSnapshot，避免长期累积撑爆 timescaledb 单分区。
    decision_snapshot_retention_days: int = 90
    # 单次 retention 任务最多删除多少行；分批以减少长事务持锁。
    decision_snapshot_retention_batch_size: int = 5000
    # 是否保留已 link 到 PaperTrade 的快照（默认保留：归因链路完整性）
    decision_snapshot_retention_keep_linked: bool = True

    # 主站工作台登录，与利弗莫尔账号和会话独立。
    qhunter_password_hash: str | None = None

    # ---------- 利弗莫尔独立选股（固定单账号；未配置只影响新入口） ----------
    livermore_username: str = "livermore"
    livermore_password_hash: str | None = None
    # 利弗莫尔管理员：固定用户名，密码哈希未配置则不创建管理员账号。
    livermore_admin_username: str = "admin-lm"
    livermore_admin_password_hash: str | None = None

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return _build_default_postgres_url(
            host=self.database_host,
            port=self.database_port,
            name=self.database_name,
            user=self.database_user,
            password=self.database_password,
        )

    @property
    def paper_trading_intraday_enabled(self) -> bool:
        """盘中模拟交易固定常开，不再接受 env 开关覆盖。"""
        return True

    @property
    def llm_enabled(self) -> bool:
        return self.llm_provider_type == "openai" and bool(self.llm_api_key)

    @property
    def require_llm_in_prod(self) -> bool:
        """prod 环境要求 LLM 必须配置；dev/staging 允许缺省。

        Phase（差距报告 §2.1 c 止血）：事件评分链路在 ``llm_enabled=False`` 时会
        静默退化为关键词粗分，导致 ``announcement_event`` / ``regulatory_risk_suppression``
        两个策略事实贡献 ≈ 0。生产环境漏配 LLM 是"静默失真"的主要源头，
        因此在 ``env=prod`` 下启动阶段强校验，直接阻断启动避免误上线。
        """
        return str(self.env or "").strip().lower() == "prod"

    @property
    def database_backend(self) -> str:
        return urlsplit(self.resolved_database_url).scheme.split("+", 1)[0]

    @property
    def masked_database_url(self) -> str:
        return _mask_database_url(self.resolved_database_url)

    @property
    def database_host_display(self) -> str | None:
        return urlsplit(self.resolved_database_url).hostname

    @property
    def database_port_display(self) -> int | None:
        return urlsplit(self.resolved_database_url).port

    @property
    def database_name_display(self) -> str | None:
        database_name = urlsplit(self.resolved_database_url).path.lstrip("/")
        return database_name or None

    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env",),
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
