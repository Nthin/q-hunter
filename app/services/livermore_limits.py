"""首版固定工程预算（plan §7.1）：集中定义、服务端强制。

这些是基于当前样本吞吐与共享环境的初始预算，不是压测证明的服务器极限。
真实生效值与执行计数写入 run.execution_manifest 供验收读回。
"""

MAX_POOL_MEMBERS = 6000  # D4：全市场（A 股目录约 5200、ETF/LOF 约 2100）
MAX_TASKS_TOTAL = 20  # 未归档任务（股票+ETF 合计）
MAX_TASKS_ENABLED = 5  # 启用任务（股票+ETF 合计）
ANALYSIS_CONCURRENCY = 1  # 全局分析并发；目录刷新共用同一 worker

MANUAL_QUEUE_MAX = 5
SCHEDULED_QUEUE_MAX = 5

UPSTREAM_MIN_INTERVAL = 1.0  # 上游实际 HTTP 启动间隔（含目录/主源/回退/重试/分页）
BRIDGE_TIMEOUT = 10  # bridge 单请求（仅新模块传入）
SINA_TOTAL_BUDGET = 30  # 股票新浪整段获取总预算
SINA_HTTP_TIMEOUT = 10  # 子进程内单 HTTP
RUN_BUDGET_SECONDS = 40 * 60  # D4：全市场规模，qh 实测后回填
SOURCE_FAIL_THRESHOLD = 5  # 同源连续网络/服务失败
SOURCE_COOLDOWN_SECONDS = 5 * 60
MANUAL_DEDUP_SECONDS = 60
CATALOG_REFRESH_BUDGET_SECONDS = 10 * 60
CATALOG_REFRESH_HOUR = 19  # 每日 19:00 发起目录刷新
CATALOG_STALE_DAYS = 7

SUCCESS_CACHE_TTL = 24 * 3600
FAIL_CACHE_TTL = 60
PREVIEW_TTL = 15 * 60
SESSION_TTL = 24 * 3600
LOGIN_RATE_LIMIT = 10
LOGIN_RATE_WINDOW = 5 * 60

REPORT_RETENTION_DAYS = 90
SNAPSHOT_RETENTION_DAYS = 14

RETRY_MAX_ATTEMPTS = 3  # 首轮 + 最多 2 次补跑
RETRY_OFFSET_MINUTES = (30, 60)
RETRY_CUTOFF = "21:30"  # 补跑新开始时刻不得晚于
# 定时任务固定在目标交易日 18:05 执行；18:00 起数据日切换为当日（plan §2.3、§3.5、§5.3）
FIXED_RUN_TIME = "18:05"
DATA_DAY_CUTOFF = "18:00"
CYCLES = ("daily", "weekly", "monthly")

GM_BATCH_SIZE = 50  # 批量预取：单次 /market/history 最多证券数
GM_BATCH_TIMEOUT = 30  # 批量单请求超时（qh 实测 50 只 2.2–3.0 秒）；超时整批改走逐只路径

MAX_FILE_BYTES = 1 * 1024 * 1024
MAX_IMPORT_ITEMS = 20000
TASK_NAME_MAX = 40

POLL_INTERVAL_SECONDS = 3
DIAG_POLL_SECONDS = 15  # 运行中诊断汇总轮询间隔（全市场规模下降频）

POOL_PAGE_SIZE = 100
PREVIEW_DISPLAY_CAP = 200  # 导入预览每组最多回传行数
PREVIEW_ROW_SELECT_MAX = 500  # 可添加项超过该数改为“确认添加全部”
CHART_BARS = 120
CHART_MAX_FAIL = 2  # 仅保存命中与“仅差 1–2 项”证券的走势
INDEX_CACHE_TTL = 12 * 3600

BUSINESS_LIMITS = {
    "max_pool_members": MAX_POOL_MEMBERS,
    "max_tasks_total": MAX_TASKS_TOTAL,
    "max_tasks_enabled": MAX_TASKS_ENABLED,
    "manual_queue_max": MANUAL_QUEUE_MAX,
    "fixed_run_time": FIXED_RUN_TIME,
    "data_day_cutoff": DATA_DAY_CUTOFF,
    "cycles": list(CYCLES),
    "max_file_bytes": MAX_FILE_BYTES,
    "max_import_items": MAX_IMPORT_ITEMS,
    "task_name_max": TASK_NAME_MAX,
    "pool_page_size": POOL_PAGE_SIZE,
    "diag_poll_seconds": DIAG_POLL_SECONDS,
    "preview_row_select_max": PREVIEW_ROW_SELECT_MAX,
    "chart_bars": CHART_BARS,
}
