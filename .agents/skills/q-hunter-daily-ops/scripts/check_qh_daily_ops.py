#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="检查 q-hunter qh 日常运维状态")
    parser.add_argument("--timeout", type=int, default=12, help="远端 HTTP 超时秒数")
    parser.add_argument(
        "--session-id", type=int, default=None, help="指定检查的模拟盘会话 ID"
    )
    return parser.parse_args()


def build_remote_script(timeout: int, session_id: int | None) -> str:
    session_expr = "None" if session_id is None else str(session_id)
    template = r"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import time
import urllib.parse
import urllib.request
from decimal import ROUND_DOWN, Decimal, InvalidOperation

TIMEOUT = __TIMEOUT__
SESSION_ID = __SESSION_ID__
BASE = "http://127.0.0.1:44000/api"
STOCKDB_PROBE_SYMBOL = "600633"
STOCKDB_PROBE_START_DATE = "20260701"
STOCKDB_PROBE_END_DATE = "20260710"
STOCKDB_PROBE_TRADE_DATE = "20260710"
STOCKDB_BATCH_PROBE_SYMBOLS = ["600633", "600000", "000001", "601318"]
TICK_HUNT_STRATEGY_CODES = (
    "impact_sweep_recovery",
    "liquidity_crash_recovery",
    "intraday_execution_follow",
)
TICK_STRATEGY_CODES = TICK_HUNT_STRATEGY_CODES + ("liquidity_toxicity_alert",)
INDEX_REBALANCE_STRATEGY_CODE = "index_rebalance"
MAIN_MONEY_FLOW_CODE = "main_money_flow"


def run(cmd):
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True)
        return {"ok": True, "output": out.strip()}
    except subprocess.CalledProcessError as exc:
        return {"ok": False, "code": exc.returncode, "output": (exc.output or "").strip()}


def fetch(url, timeout=TIMEOUT, headers=None):
    started = time.time()
    try:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            elapsed = round(time.time() - started, 3)
            try:
                data = json.loads(body)
            except Exception:
                data = body
            return {"ok": True, "status": getattr(resp, "status", 200), "seconds": elapsed, "data": data}
    except Exception as exc:
        elapsed = round(time.time() - started, 3)
        return {"ok": False, "seconds": elapsed, "error": f"{type(exc).__name__}: {exc}"}


def read_env_value(name):
    try:
        with open("/root/services/q-hunter/.env", "r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if key == name:
                    return value.strip().strip('"').strip("'")
    except Exception:
        return ""
    return ""


def bridge_fetch(base_url, path, token, params=None, timeout=TIMEOUT, method="GET", body=None):
    if not base_url:
        return {"ok": False, "error": "bridge base url missing"}
    if not token:
        return {"ok": False, "error": "bridge bearer token missing"}
    url = base_url.rstrip("/") + path
    if params and method.upper() == "GET":
        url += "?" + urllib.parse.urlencode(params)
    if method.upper() == "POST":
        started = time.time()
        try:
            data = json.dumps(body or {}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=data,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                elapsed = round(time.time() - started, 3)
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = raw
                return {"ok": True, "status": getattr(resp, "status", 200), "seconds": elapsed, "data": payload}
        except Exception as exc:
            elapsed = round(time.time() - started, 3)
            return {"ok": False, "seconds": elapsed, "error": f"{type(exc).__name__}: {exc}"}
    return fetch(url, timeout=timeout, headers={"Authorization": f"Bearer {token}"})


def parse_iso(value):
    if not value:
        return None
    if isinstance(value, str) and value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        return dt.datetime.fromisoformat(value)
    except Exception:
        return None


def to_cst_now(system_config):
    runtime_now = ((system_config or {}).get("data") or {}).get("paper_trading_runtime_now")
    parsed = parse_iso(runtime_now)
    if parsed is not None:
        return parsed.astimezone(dt.timezone(dt.timedelta(hours=8)))
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def in_trading_window(now_cst):
    hhmm = now_cst.hour * 100 + now_cst.minute
    in_morning = 930 <= hhmm <= 1130
    in_afternoon = 1300 <= hhmm <= 1500
    return in_morning or in_afternoon


def pick_session(sessions_payload):
    items = []
    if isinstance((sessions_payload or {}).get("data"), dict):
        items = sessions_payload["data"].get("items") or []
    if SESSION_ID is not None:
        for item in items:
            if item.get("id") == SESSION_ID:
                return item
    active = [item for item in items if item.get("status") == "active"]
    if active:
        return active[0]
    return items[0] if items else None


def summarize_trades(trades_data):
    items = []
    if isinstance((trades_data or {}).get("data"), dict):
        items = trades_data["data"].get("items") or []
    latest = items[:10]
    anomalies = []
    rejected_count = 0
    submission_unknown_count = 0
    for item in latest:
        status = item.get("order_status")
        submission_status = item.get("submission_status")
        reason = item.get("rejection_reason") or item.get("ord_rej_reason_detail") or ""
        if status == "rejected":
            rejected_count += 1
        if status == "submission_unknown" or submission_status == "unknown":
            submission_unknown_count += 1
        if status in {"pending_cancel", "rejected", "partially_cancelled", "unknown_12", "submission_unknown"}:
            anomalies.append({
                "id": item.get("id"),
                "symbol": item.get("symbol"),
                "direction": item.get("direction"),
                "order_status": status,
                "submission_status": submission_status,
                "reason": reason,
            })
    filled_recent = [
        {
            "id": item.get("id"),
            "symbol": item.get("symbol"),
            "direction": item.get("direction"),
            "filled_quantity": item.get("filled_quantity"),
            "filled_price": item.get("filled_price"),
            "submitted_at": item.get("submitted_at"),
            "filled_at": item.get("filled_at"),
            "trigger_strategy_name": item.get("trigger_strategy_name"),
        }
        for item in latest
        if item.get("order_status") == "filled"
    ]
    return {
        "latest_count": len(latest),
        "filled_recent": filled_recent,
        "anomalies": anomalies,
        "rejected_count_recent": rejected_count,
        "submission_unknown_count_recent": submission_unknown_count,
        "submission_unknown_ratio_recent": round(submission_unknown_count / max(len(latest), 1), 4),
    }


def summarize_positions(positions_data):
    items = []
    if isinstance((positions_data or {}).get("data"), dict):
        items = positions_data["data"].get("items") or []
    return [
        {
            "symbol": item.get("symbol"),
            "quantity": item.get("quantity"),
            "sellable_quantity": item.get("sellable_quantity"),
            "latest_price": item.get("latest_price"),
            "market_value": item.get("market_value"),
            "unrealized_pnl": item.get("unrealized_pnl"),
            "pnl_ratio": item.get("pnl_ratio"),
        }
        for item in items
    ]


def parse_root_usage(df_output):
    lines = (df_output or "").splitlines()
    for line in lines[1:]:
        if line.split() and line.split()[-1] == "/":
            parts = line.split()
            try:
                return {
                    "filesystem": parts[0],
                    "size": parts[1],
                    "used": parts[2],
                    "avail": parts[3],
                    "use_percent": int(parts[4].rstrip("%")),
                }
            except Exception:
                return None
    return None


def parse_build_cache_gb(docker_df_output):
    for line in (docker_df_output or "").splitlines():
        if line.startswith("Build Cache"):
            match = re.search(r"Build Cache\s+\d+\s+\d+\s+([0-9.]+)(GB|MB|kB)", line)
            if not match:
                return None
            value = float(match.group(1))
            unit = match.group(2)
            if unit == "GB":
                return value
            if unit == "MB":
                return round(value / 1024, 3)
            return 0.0
    return None


def parse_last_json_line(command_result):
    if not command_result.get("ok"):
        return {"ok": False, "error": command_result.get("output") or "command failed"}
    for line in reversed((command_result.get("output") or "").splitlines()):
        try:
            payload = json.loads(line)
            if isinstance(payload, dict):
                payload.setdefault("ok", True)
                return payload
        except Exception:
            continue
    return {"ok": False, "error": "command returned no JSON", "output": command_result.get("output")}


def query_new_data_quality(session_id):
    probe_code = r'''
import json
import sys
from sqlalchemy import text
from app.db.engine import SessionLocal

session_id = int(sys.argv[1])
result = {"strategy_status": [], "index_events": {}}
db = SessionLocal()
try:
    if session_id > 0:
        strategy_sql = (
            "WITH expanded AS ("
            " SELECT d.symbol, d.decision_time, signal.value AS signal"
            " FROM decision_snapshots d"
            " CROSS JOIN LATERAL json_array_elements(d.hunt_signals) AS signal(value)"
            " WHERE d.context_type='paper_trading' AND d.context_id=:session_id"
            " AND (d.decision_time AT TIME ZONE 'Asia/Shanghai')::date ="
            " (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date"
            " AND signal.value->>'strategy_code' IN ("
            " 'impact_sweep_recovery','liquidity_crash_recovery',"
            " 'intraday_execution_follow','index_rebalance','main_money_flow')"
            "), latest AS ("
            " SELECT DISTINCT ON (symbol, signal->>'strategy_code')"
            " symbol, decision_time, signal"
            " FROM expanded"
            " ORDER BY symbol, signal->>'strategy_code', decision_time DESC"
            ")"
            " SELECT signal->>'strategy_code' AS strategy_code,"
            " signal->>'status' AS status, COUNT(*)::int AS symbol_count"
            " FROM latest GROUP BY 1,2 ORDER BY 1,2"
        )
        rows = db.execute(text(strategy_sql), {"session_id": session_id}).mappings().all()
        result["strategy_status"] = [dict(row) for row in rows]

    index_sql = (
        "WITH latest AS (SELECT MAX(effective_date) AS latest_date FROM index_constituent_events)"
        " SELECT latest.latest_date::text AS latest_date,"
        " COUNT(e.id)::int AS rows,"
        " COUNT(DISTINCT e.index_code)::int AS index_count,"
        " COUNT(DISTINCT e.symbol)::int AS symbol_count,"
        " COUNT(*) FILTER (WHERE e.action='add')::int AS add_count,"
        " COUNT(*) FILTER (WHERE e.action='remove')::int AS remove_count,"
        " COUNT(*) FILTER (WHERE e.action NOT IN ('add','remove'))::int AS invalid_action_count"
        " FROM latest LEFT JOIN index_constituent_events e"
        " ON e.effective_date=latest.latest_date GROUP BY latest.latest_date"
    )
    row = db.execute(text(index_sql)).mappings().first()
    result["index_events"] = dict(row) if row else {}
    result["ok"] = True
except Exception as exc:
    result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
finally:
    db.close()
print(json.dumps(result, ensure_ascii=False))
'''
    command = run([
        "docker", "exec", "q_hunter_app", "python", "-c", probe_code,
        str(int(session_id or 0)),
    ])
    return parse_last_json_line(command)


docker_ps = run(["docker", "ps", "--format", "{{.Names}}\t{{.Status}}\t{{.Ports}}"])
df_h = run(["df", "-h", "/"])
docker_system_df = run(["docker", "system", "df"])
docker_ps_size = run(["docker", "ps", "-s", "--format", "{{.Names}}\t{{.Status}}\t{{.Size}}"])
docker_images = run(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}\t{{.Size}}\t{{.CreatedSince}}"])

# §2.1 运行期治理指标：启动配置与 runtime-health。
# 启动配置通过 API 获取启动时的关键配置快照（替代 docker logs 方式）。
startup_config = fetch(f"{BASE}/system/startup-config")
runtime_health = fetch(f"{BASE}/system/runtime-health?days=7", timeout=max(20, TIMEOUT))
# 只读本地镜像与历史判定；不触发在线 MCP 探测，也不额外调用 AkShare 龙虎榜。
stockdb_mcp_observe = fetch(
    f"{BASE}/system/stockdb-mcp-observe?include_billboard_diff=false&include_valuation_diff=true",
    timeout=max(35, TIMEOUT),
)

app_health = fetch("http://127.0.0.1:44000/health")
system_config = fetch(f"{BASE}/system/config")
bridge_health = fetch(f"{BASE}/bridge/health")
bridge_base_url = read_env_value("GMTRADE_BRIDGE_BASE_URL")
bridge_account_id = read_env_value("GMTRADE_BRIDGE_ACCOUNT_ID")
bridge_token = read_env_value("GMTRADE_BRIDGE_BEARER_TOKEN")
bridge_terminal_health = bridge_fetch(bridge_base_url, "/terminal/health", bridge_token, timeout=max(15, TIMEOUT))
bridge_session_status = bridge_fetch(bridge_base_url, "/session", bridge_token, {"account_id": bridge_account_id}, timeout=max(15, TIMEOUT))
bridge_agent_health = bridge_fetch(bridge_base_url, "/agent/health", bridge_token, timeout=max(15, TIMEOUT))
bridge_account_snapshot = bridge_fetch(bridge_base_url, "/account", bridge_token, {"account_id": bridge_account_id}, timeout=max(20, TIMEOUT))
bridge_agent_commands = {
    "pending": bridge_fetch(bridge_base_url, "/agent/commands", bridge_token, {"status": "pending", "limit": 20}, timeout=TIMEOUT),
    "running": bridge_fetch(bridge_base_url, "/agent/commands", bridge_token, {"status": "running", "limit": 20}, timeout=TIMEOUT),
    "failed": bridge_fetch(bridge_base_url, "/agent/commands", bridge_token, {"status": "failed", "limit": 20}, timeout=TIMEOUT),
}
stockdb_direct_health = bridge_fetch(bridge_base_url, "/stockdb/health", bridge_token, timeout=TIMEOUT)
stockdb_daily_bars = bridge_fetch(
    bridge_base_url,
    "/stockdb/daily-bars",
    bridge_token,
    {"symbol": STOCKDB_PROBE_SYMBOL, "start_date": STOCKDB_PROBE_START_DATE, "end_date": STOCKDB_PROBE_END_DATE},
    timeout=max(20, TIMEOUT),
)
stockdb_share_info = bridge_fetch(
    bridge_base_url,
    "/stockdb/share-info",
    bridge_token,
    {"symbol": STOCKDB_PROBE_SYMBOL, "trade_date": STOCKDB_PROBE_TRADE_DATE},
    timeout=max(20, TIMEOUT),
)
stockdb_share_batch = bridge_fetch(
    bridge_base_url,
    "/stockdb/share-info/batch",
    bridge_token,
    timeout=max(30, TIMEOUT),
    method="POST",
    body={"symbols": STOCKDB_BATCH_PROBE_SYMBOLS, "trade_date": STOCKDB_PROBE_TRADE_DATE},
)
intraday_runtime = fetch(f"{BASE}/paper-trading/intraday/runtime")
sessions = fetch(f"{BASE}/paper-trading/sessions")

selected_session = pick_session(sessions)
# pick_session 无 active 会话时会回落到最近一个 closed 会话；该会话的权益/持仓
# 属历史数据（换账户后更是与当前 bridge 账户无关），必须标记后区别对待。
selected_session_is_active = bool(
    selected_session and selected_session.get("status") == "active"
)
session_detail = None
session_trades = None
session_positions = None
group_summary = None
group_preview = None
provider_manifest = None

if selected_session:
    sid = selected_session.get("id")
    group_id = selected_session.get("group_id")
    session_detail = fetch(f"{BASE}/paper-trading/sessions/{sid}")
    session_trades = fetch(f"{BASE}/paper-trading/sessions/{sid}/trades")
    session_positions = fetch(f"{BASE}/paper-trading/sessions/{sid}/positions")
    group_summary = fetch(f"{BASE}/strategy-groups/candidate-summary?group_ids={group_id}")
    group_preview = fetch(f"{BASE}/strategy-groups/{group_id}/execution-candidates/preview?limit=10")
    if session_detail.get("ok") and isinstance(session_detail.get("data"), dict):
        provider_manifest = session_detail["data"].get("provider_manifest")

candidate_summary_all = fetch(f"{BASE}/strategy-groups/candidate-summary", timeout=max(35, TIMEOUT))
base_snapshot = fetch(f"{BASE}/market-universe/base-snapshot")

now_cst = to_cst_now(system_config)
runtime_data = (intraday_runtime.get("data") or {}) if intraday_runtime.get("ok") else {}
config_data = (system_config.get("data") or {}) if system_config.get("ok") else {}
session_data = (session_detail.get("data") or {}) if session_detail and session_detail.get("ok") else {}
session_input_manifest = session_data.get("input_manifest") or {}
group_snapshot = session_data.get("group_snapshot") or {}
group_members = group_snapshot.get("members") or []
enabled_member_codes = {
    str(member.get("strategy_code"))
    for member in group_members
    if isinstance(member, dict)
    and member.get("strategy_code")
    and member.get("enabled", True) is not False
}
tick_enabled_members = sorted(set(TICK_STRATEGY_CODES) & enabled_member_codes)
missing_tick_session_members = sorted(set(TICK_STRATEGY_CODES) - enabled_member_codes)
index_rebalance_enabled_member = INDEX_REBALANCE_STRATEGY_CODE in enabled_member_codes
tick_coordinator_stats = session_input_manifest.get("tick_data_coordinator") or {}
disabled_data_lanes = list(session_input_manifest.get("disabled_data_lanes") or [])
# 东财直连客户端只读快照（paper_trading_intraday 写入 intraday manifest）；
# 仅在 active session 完成一个盘中周期后存在，非盘中为空。
eastmoney_client_snapshot = session_input_manifest.get("eastmoney_quote_client") or {}

# 日级 worker 耗时观测（daily_perf_probe）：分步耗时 + provider 回源来源分布
daily_perf = session_input_manifest.get("daily_perf") or {}
daily_perf_predownload = session_input_manifest.get("daily_perf_predownload") or {}


def _perf_digest(payload):
    if not isinstance(payload, dict) or not payload:
        return None
    steps = [s for s in (payload.get("steps") or []) if isinstance(s, dict)]
    steps_sorted = sorted(steps, key=lambda s: s.get("seconds") or 0, reverse=True)
    return {
        "trade_date": payload.get("trade_date"),
        "session_id": payload.get("session_id"),
        "started_at": payload.get("started_at"),
        "finished_at": payload.get("finished_at"),
        "total_seconds": payload.get("total_seconds"),
        "steps_desc": steps_sorted,
        "calls": payload.get("calls") or {},
        "counters": payload.get("counters") or {},
    }


daily_worker_perf = {
    "probe_note": "耗时来自 session.input_manifest.daily_perf（daily_perf_probe 观测设施）",
    "worker_running": config_data.get("paper_trading_daily_worker_running"),
    "worker_stuck": config_data.get("paper_trading_daily_worker_stuck"),
    "last_started_at": config_data.get("paper_trading_last_daily_worker_started_at"),
    "last_completed_at": config_data.get("paper_trading_last_daily_worker_completed_at"),
    "last_error": config_data.get("paper_trading_last_daily_worker_error"),
    "scheduler_profile": config_data.get("paper_trading_last_daily_worker_profile"),
    "predownload_thread": config_data.get("paper_trading_predownload"),
    "order_gate": config_data.get("paper_trading_order_gate"),
    "sweep_settle_blocked_seconds": config_data.get("paper_trading_sweep_settle_blocked_seconds"),
    "execute_daily": _perf_digest(daily_perf),
    "predownload": _perf_digest(daily_perf_predownload),
}
new_data_db_probe = query_new_data_quality((selected_session or {}).get("id"))
strategy_status_rows = (
    new_data_db_probe.get("strategy_status")
    if new_data_db_probe.get("ok") and isinstance(new_data_db_probe.get("strategy_status"), list)
    else []
)
strategy_status_summary = {}
for code in TICK_HUNT_STRATEGY_CODES + (INDEX_REBALANCE_STRATEGY_CODE, MAIN_MONEY_FLOW_CODE):
    counts = {
        str(row.get("status")): int(row.get("symbol_count") or 0)
        for row in strategy_status_rows
        if isinstance(row, dict) and row.get("strategy_code") == code
    }
    total = sum(counts.values())
    missing_count = int(counts.get("missing_data") or 0)
    strategy_status_summary[code] = {
        "latest_symbol_count": total,
        "status_counts": counts,
        "missing_ratio": round(missing_count / total, 4) if total else None,
    }
group_summary_item = None
if group_summary and group_summary.get("ok") and isinstance(group_summary.get("data"), dict):
    items = group_summary["data"].get("items") or []
    if items:
        group_summary_item = items[0]

trade_summary = summarize_trades(session_trades)
position_summary = summarize_positions(session_positions)
root_usage = parse_root_usage((df_h.get("output") if df_h.get("ok") else ""))
build_cache_gb = parse_build_cache_gb((docker_system_df.get("output") if docker_system_df.get("ok") else ""))

risks = []
suggestions = []
bridge_health_data = (bridge_health.get("data") or {}) if bridge_health.get("ok") else {}

if not app_health.get("ok") or app_health.get("status") != 200:
    risks.append("应用 /health 检查失败")
if not bridge_health.get("ok") or bridge_health.get("status") != 200 or bridge_health_data.get("status") != "ok":
    risks.append("bridge 代理健康检查失败")
else:
    latency_ms = (bridge_health_data.get("latency_ms") or 0)
    try:
        if float(latency_ms) > 2000:
            risks.append(f"bridge 健康检查延迟 {latency_ms}ms，超过 2000ms")
    except Exception:
        pass

agent_health_data = (bridge_agent_health.get("data") or {}) if bridge_agent_health.get("ok") else {}
if not bridge_agent_health.get("ok"):
    risks.append("gm-api agent 健康检查不可用：" + (bridge_agent_health.get("error") or ""))
elif agent_health_data.get("healthy") is not True:
    risks.append("gm-api agent heartbeat 不健康或已过期")

session_status_data = (bridge_session_status.get("data") or {}) if bridge_session_status.get("ok") else {}
if bridge_session_status.get("ok"):
    if session_status_data.get("backend") != "gm_api_agent":
        risks.append(f"bridge session backend={session_status_data.get('backend')}，未切到 gm_api_agent")
    if session_status_data.get("state") not in {"healthy", "ok"}:
        risks.append(f"bridge session 状态异常：{session_status_data.get('state')}")
else:
    risks.append("bridge /session 检查失败：" + (bridge_session_status.get("error") or ""))

terminal_data = (bridge_terminal_health.get("data") or {}) if bridge_terminal_health.get("ok") else {}
if not bridge_terminal_health.get("ok") or terminal_data.get("status") != "ok":
    risks.append("bridge /terminal/health 异常，quote 路径或 gm_quote_token 可能不可用")

account_snapshot_data = (bridge_account_snapshot.get("data") or {}) if bridge_account_snapshot.get("ok") else {}
if not bridge_account_snapshot.get("ok"):
    risks.append("bridge /account 账户快照不可用：" + (bridge_account_snapshot.get("error") or ""))
else:
    try:
        if float(account_snapshot_data.get("total_equity") or 0) <= 0:
            risks.append("bridge /account total_equity 非正，账户快照异常")
    except Exception:
        risks.append("bridge /account total_equity 无法解析")

command_queue_summary = {}
for command_status, payload in bridge_agent_commands.items():
    items = []
    if payload.get("ok") and isinstance(payload.get("data"), dict):
        items = payload["data"].get("items") or []
    elif not payload.get("ok"):
        risks.append(f"gm-api agent 命令队列 {command_status} 查询失败：{payload.get('error') or 'unknown'}")
    command_queue_summary[command_status] = {"ok": payload.get("ok"), "count": len(items), "items": items[:5]}
if command_queue_summary.get("pending", {}).get("count", 0) > 0:
    risks.append(f"gm-api agent pending 命令积压 {command_queue_summary['pending']['count']} 条")
if command_queue_summary.get("running", {}).get("count", 0) > 5:
    risks.append(f"gm-api agent running 命令超过 5 条：{command_queue_summary['running']['count']}")
if command_queue_summary.get("failed", {}).get("count", 0) > 0:
    suggestions.append(f"gm-api agent failed 命令 {command_queue_summary['failed']['count']} 条，需查看 /agent/commands?status=failed")

stockdb_daily_data = stockdb_daily_bars.get("data") if stockdb_daily_bars.get("ok") else None
stockdb_daily_rows = []
stockdb_daily_meta = {}
if isinstance(stockdb_daily_data, list):
    stockdb_daily_rows = stockdb_daily_data
elif isinstance(stockdb_daily_data, dict):
    stockdb_daily_meta = {
        "source": stockdb_daily_data.get("source"),
        "actual_adjust": stockdb_daily_data.get("actual_adjust"),
        "start_date": stockdb_daily_data.get("start_date"),
        "end_date": stockdb_daily_data.get("end_date"),
        "rows_meta": stockdb_daily_data.get("rows"),
    }
    items = stockdb_daily_data.get("items") or stockdb_daily_data.get("rows") or stockdb_daily_data.get("data")
    if isinstance(items, list):
        stockdb_daily_rows = items
stockdb_daily_sample = stockdb_daily_rows[0] if stockdb_daily_rows and isinstance(stockdb_daily_rows[0], dict) else {}
stockdb_share_data = stockdb_share_info.get("data") if stockdb_share_info.get("ok") and isinstance(stockdb_share_info.get("data"), dict) else {}
stockdb_health_data = stockdb_direct_health.get("data") if stockdb_direct_health.get("ok") and isinstance(stockdb_direct_health.get("data"), dict) else {}
stockdb_batch_data = stockdb_share_batch.get("data") if stockdb_share_batch.get("ok") and isinstance(stockdb_share_batch.get("data"), dict) else {}
stockdb_probe_summary = {
    "direct_health": stockdb_direct_health,
    "freshness": {
        "available": stockdb_health_data.get("available"),
        "data_asof_date": stockdb_health_data.get("data_asof_date"),
        "trade_day_lag": stockdb_health_data.get("trade_day_lag"),
        "freshness_status": stockdb_health_data.get("freshness_status"),
        "probe_symbols": stockdb_health_data.get("probe_symbols"),
        "checked_at": stockdb_health_data.get("checked_at"),
        "freshness_cache_hit": stockdb_health_data.get("freshness_cache_hit"),
    },
    "daily_bars": {
        "ok": stockdb_daily_bars.get("ok"),
        "seconds": stockdb_daily_bars.get("seconds"),
        "symbol": STOCKDB_PROBE_SYMBOL,
        "start_date": STOCKDB_PROBE_START_DATE,
        "end_date": STOCKDB_PROBE_END_DATE,
        "rows": len(stockdb_daily_rows),
        "actual_adjust": stockdb_daily_meta.get("actual_adjust"),
        "source": stockdb_daily_meta.get("source"),
        "sample_has_turnover": "turnover" in stockdb_daily_sample or "turnover_rate" in stockdb_daily_sample,
        "sample_has_amount": "amount" in stockdb_daily_sample,
        "sample_has_pct_chg": "pct_chg" in stockdb_daily_sample or "pct_change" in stockdb_daily_sample,
        "error": stockdb_daily_bars.get("error"),
    },
    "share_info": {
        "ok": stockdb_share_info.get("ok"),
        "seconds": stockdb_share_info.get("seconds"),
        "symbol": STOCKDB_PROBE_SYMBOL,
        "trade_date": STOCKDB_PROBE_TRADE_DATE,
        "has_total_share": stockdb_share_data.get("total_share") is not None,
        "has_float_share": stockdb_share_data.get("float_share") is not None,
        "has_total_mv": stockdb_share_data.get("total_mv") is not None,
        "has_float_mv": stockdb_share_data.get("float_mv") is not None,
        "source": stockdb_share_data.get("source"),
        "error": stockdb_share_info.get("error"),
    },
    "share_info_batch": {
        "ok": stockdb_share_batch.get("ok"),
        "seconds": stockdb_share_batch.get("seconds") if stockdb_share_batch.get("seconds") is not None else stockdb_batch_data.get("seconds"),
        "requested": stockdb_batch_data.get("requested"),
        "hit": stockdb_batch_data.get("hit"),
        "missing": stockdb_batch_data.get("missing"),
        "error_count": stockdb_batch_data.get("error"),
        "error": stockdb_share_batch.get("error"),
    },
}
if not stockdb_direct_health.get("ok") or ((stockdb_direct_health.get("data") or {}).get("available") is not True):
    risks.append("Windows bridge /stockdb/health 不可用")
else:
    freshness_status = stockdb_health_data.get("freshness_status")
    trade_day_lag = stockdb_health_data.get("trade_day_lag")
    try:
        lag_value = int(trade_day_lag) if trade_day_lag is not None else None
    except Exception:
        lag_value = None
    if freshness_status == "stale" or (lag_value is not None and lag_value > 2):
        risks.append(
            f"StockDB 数据陈旧：freshness_status={freshness_status}, trade_day_lag={trade_day_lag}, data_asof_date={stockdb_health_data.get('data_asof_date')}"
        )
    elif freshness_status == "unknown":
        suggestions.append("StockDB freshness_status=unknown，探针未能判定数据截至日")
if not stockdb_daily_bars.get("ok") or len(stockdb_daily_rows) == 0:
    risks.append("StockDB daily-bars 探针无可用数据")
if stockdb_daily_bars.get("ok") and stockdb_daily_meta.get("actual_adjust") not in (None, "none", "raw"):
    risks.append(f"StockDB daily-bars actual_adjust={stockdb_daily_meta.get('actual_adjust')}，期望 none/raw")
if stockdb_daily_bars.get("ok") and stockdb_daily_bars.get("seconds", 0) > 5:
    suggestions.append(f"StockDB daily-bars 探针耗时 {stockdb_daily_bars['seconds']} 秒，需观察是否拖慢盘中接口")
if stockdb_share_info.get("ok") and stockdb_share_info.get("seconds", 0) > 5:
    suggestions.append(f"StockDB share-info 探针耗时 {stockdb_share_info['seconds']} 秒，需观察是否拖慢估值/股本补源")
if not stockdb_share_info.get("ok") or not stockdb_probe_summary["share_info"]["has_total_share"] or not stockdb_probe_summary["share_info"]["has_float_share"]:
    risks.append("StockDB share-info 探针缺失 total_share/float_share")
if stockdb_daily_rows and not stockdb_probe_summary["daily_bars"]["sample_has_turnover"]:
    suggestions.append("StockDB daily-bars 样本缺少 turnover/turnover_rate，需确认换手率补源质量")
if not stockdb_share_batch.get("ok"):
    suggestions.append("StockDB share-info/batch 探针失败，股本补源可能仍走逐票并发回退：" + str(stockdb_share_batch.get("error") or ""))
elif stockdb_share_batch.get("ok") and stockdb_probe_summary["share_info_batch"].get("seconds", 0) and float(stockdb_probe_summary["share_info_batch"].get("seconds") or 0) > 8:
    suggestions.append(f"StockDB share-info/batch 探针耗时 {stockdb_probe_summary['share_info_batch'].get('seconds')} 秒，需观察批量补源性能")

# StockDB 在线 MCP：直接启用后按镜像消费、新鲜度和熔断结果做日常观察。
stockdb_mcp_data = (
    stockdb_mcp_observe.get("data")
    if stockdb_mcp_observe.get("ok") and isinstance(stockdb_mcp_observe.get("data"), dict)
    else {}
)
stockdb_mcp_config = stockdb_mcp_data.get("config") or {}
stockdb_mcp_switches = stockdb_mcp_config.get("dimension_switches") or {}
stockdb_mcp_coverage = stockdb_mcp_data.get("mirror_coverage") or {}
stockdb_mcp_scheduler = stockdb_mcp_data.get("mirror_scheduler") or {}
stockdb_mcp_state = stockdb_mcp_scheduler.get("state") or {}
stockdb_mcp_last_summary = stockdb_mcp_state.get("last_summary") or {}
stockdb_mcp_runtime = stockdb_mcp_data.get("runtime") or {}
stockdb_mcp_upstream = stockdb_mcp_data.get("upstream_status")
# 东财资金流 gap-fill 指标来自 money_flow 镜像步骤摘要（plan §4.2/§6）
_mf_step = (stockdb_mcp_last_summary.get("steps") or {}).get("money_flow") or {}
mf_gap_fill = {
    "eastmoney_filled": _mf_step.get("eastmoney_filled"),
    "eastmoney_failed": _mf_step.get("eastmoney_failed"),
    "eastmoney_missing": _mf_step.get("eastmoney_missing"),
    "eastmoney_elapsed_seconds": _mf_step.get("eastmoney_elapsed_seconds"),
    "empty_anomaly": _mf_step.get("empty_anomaly"),
    "retryable": _mf_step.get("retryable"),
    "status": _mf_step.get("status"),
}
stockdb_mcp_summary = {
    "endpoint": {
        "ok": stockdb_mcp_observe.get("ok"),
        "status": stockdb_mcp_observe.get("status"),
        "seconds": stockdb_mcp_observe.get("seconds"),
        "error": stockdb_mcp_observe.get("error"),
    },
    "config": stockdb_mcp_config,
    "upstream_status": stockdb_mcp_upstream,
    "runtime": stockdb_mcp_runtime,
    "mirror_coverage": stockdb_mcp_coverage,
    "mirror_scheduler": stockdb_mcp_scheduler,
    "probe_history": stockdb_mcp_data.get("probe_history") or [],
    "valuation_diff": stockdb_mcp_data.get("valuation_diff"),
    "verdict": stockdb_mcp_data.get("verdict"),
}
if not stockdb_mcp_observe.get("ok"):
    risks.append("StockDB MCP 观察端点不可用：" + str(stockdb_mcp_observe.get("error") or "unknown"))
else:
    if stockdb_mcp_config.get("stockdb_mcp_enabled") is not True:
        risks.append("StockDB MCP 总开关未启用")
    disabled_dimensions = [
        name for name in ("money_flow", "listed_date", "billboard", "valuation", "index", "st_check", "industry_diag")
        if stockdb_mcp_switches.get(name) is not True
    ]
    if disabled_dimensions:
        risks.append("StockDB MCP 维度开关未全部启用：" + ",".join(disabled_dimensions))
    # observe 200 ≠ MCP healthy；降级裁决只消费服务端单一证据矩阵，禁止脚本重算。
    money_flow_mirror = stockdb_mcp_coverage.get("money_flow") or {}
    money_flow_pool = stockdb_mcp_coverage.get("money_flow_candidate_coverage") or {}
    fallback_evidence = stockdb_mcp_data.get("main_chain_fallback") or {}
    fallback_protected = (
        stockdb_mcp_upstream == "blocked"
        and fallback_evidence.get("protected") is True
    )
    if stockdb_mcp_upstream == "blocked":
        target = suggestions if fallback_protected else risks
        target.append(
            "StockDB 在线 MCP upstream_status=blocked（policy_denied/domain 冷却）；"
            + (
                "当前镜像/Eastmoney/tick 正向证据完整，按上游降级观察，不升级为主链风险"
                if fallback_protected
                else "observe HTTP 200 不代表 MCP healthy，且兜底消费证据不完整"
            )
        )
    elif stockdb_mcp_upstream == "degraded":
        suggestions.append(
            "StockDB 在线 MCP upstream_status=degraded（预算/近期错误/部分 domain）"
        )
    elif stockdb_mcp_upstream == "unknown":
        suggestions.append(
            "StockDB 在线 MCP upstream_status=unknown：无时效内正向证据"
            "（新进程冷启动或历史成功已过期）；不得推断为 healthy"
        )
    elif stockdb_mcp_upstream is None and stockdb_mcp_config.get("stockdb_mcp_enabled") is True:
        suggestions.append(
            "StockDB MCP observe 缺少 upstream_status 字段，版本可能过旧，需确认已部署 §13 观察面"
        )
    domains_rt = stockdb_mcp_runtime.get("domains") or {}
    for dname, dst in domains_rt.items():
        if not isinstance(dst, dict):
            continue
        creason = dst.get("cooldown_reason")
        crem = float(dst.get("cooldown_remaining_seconds") or 0)
        if creason == "policy_denied" and crem > 0:
            target = suggestions if fallback_protected else risks
            target.append(
                f"StockDB MCP domain={dname} policy_denied 冷却 remaining={crem:.0f}s"
            )
        elif creason in ("circuit_open", "rate_limited") and crem > 0:
            suggestions.append(
                f"StockDB MCP domain={dname} {creason} 冷却 remaining={crem:.0f}s"
            )
    tick_rt = stockdb_mcp_runtime.get("tick_coordinator") or {}
    lg_rt = stockdb_mcp_runtime.get("load_guard") or {}
    tick_cd = tick_rt.get("source_cooldown_reason")
    tick_rem = float(tick_rt.get("source_cooldown_remaining_seconds") or 0)
    tick_disabled = bool(lg_rt.get("tick_data_disabled"))
    if tick_cd and tick_rem > 0 and tick_disabled:
        risks.append(
            f"tick 上游冷却({tick_cd}) 与 load guard 同时关闭 tick_data；"
            "须分层报告，禁止合并为笼统 MISSING_DATA"
        )
    elif tick_cd and tick_rem > 0:
        suggestions.append(
            f"tick source_cooldown={tick_cd} remaining={tick_rem:.0f}s "
            f"（outcome={tick_rt.get('outcome_counts')}）"
        )
    elif tick_disabled:
        suggestions.append(
            f"load guard 禁用 tick_data（state={lg_rt.get('state')}），与 MCP 上游无关"
        )
    budgets_rt = stockdb_mcp_runtime.get("budgets") or {}
    for bname in ("non_tick", "tick", "session"):
        b = budgets_rt.get(bname) or {}
        total = b.get("total")
        rem = b.get("remaining")
        if total is not None and rem is not None and int(total) > 0 and int(rem) <= 0:
            risks.append(
                f"StockDB MCP {bname} 预算耗尽 used={b.get('used')}/{total}"
            )
    verdict = stockdb_mcp_data.get("verdict") or {}
    verdict_blockers = verdict.get("blockers") or []
    verdict_passes = verdict.get("passes") or []
    verdict_risks = verdict.get("risks") or []
    # Phase 0 连续 5 日探测证据不作为现网前置门槛，仅趋势观察
    phase0_blockers = [
        str(b)
        for b in verdict_blockers
        if isinstance(b, str) and b.startswith("Phase 0")
    ]
    real_blockers = [str(b) for b in verdict_blockers if str(b) not in phase0_blockers]
    if real_blockers:
        target = suggestions if fallback_protected else risks
        target.append("StockDB MCP 验收 verdict blockers：" + "；".join(real_blockers))
    if not verdict_passes and not verdict_blockers:
        suggestions.append(
            "StockDB MCP 验收 verdict 为空（passes/blockers 均无），面板可能空白，"
            "需人工确认 observe 输出是否正常"
        )
    for r in verdict_risks:
        if isinstance(r, str) and r.startswith("Phase 0"):
            continue  # 趋势观察，不重复刷屏
        suggestions.append("StockDB MCP verdict risk：" + str(r))

    if stockdb_mcp_scheduler.get("running") is not True:
        risks.append("StockDB MCP 镜像调度器未运行")

    # last_summary 停止语义：policy/budget 明确风险，其余宽窗可观察
    hard_stop_steps = []
    for step_name, step in (stockdb_mcp_last_summary.get("steps") or {}).items():
        if not isinstance(step, dict):
            continue
        stop = step.get("stop_reason")
        if stop == "policy_denied":
            target = suggestions if fallback_protected else risks
            target.append(
                f"StockDB MCP 镜像步骤 {step_name} policy_denied 停止"
                f" actual_attempted={step.get('actual_attempted')}"
                f" pending_count={step.get('pending_count')}"
            )
            hard_stop_steps.append(step_name)
        elif stop in ("budget_exhausted", "mirror_session_budget_exhausted"):
            risks.append(
                f"StockDB MCP 镜像步骤 {step_name} 预算耗尽 stop_reason={stop}"
            )
            hard_stop_steps.append(step_name)
    retryable_steps = stockdb_mcp_last_summary.get("retryable_steps") or []
    soft_retry = [x for x in retryable_steps if str(x) not in hard_stop_steps]
    if soft_retry and not hard_stop_steps:
        suggestions.append("StockDB MCP 镜像仍在宽窗重试：" + ",".join(str(x) for x in soft_retry))
    elif soft_retry and hard_stop_steps:
        suggestions.append(
            "StockDB MCP 硬停止后其它步骤仍 retryable："
            + ",".join(str(x) for x in soft_retry)
            + "（硬停止步骤已单独报告，勿只写继续观察）"
        )
    if stockdb_mcp_state.get("last_error"):
        suggestions.append("StockDB MCP 最近镜像异常：" + str(stockdb_mcp_state.get("last_error")))

    if not money_flow_mirror.get("rows"):
        suggestions.append("StockDB MCP money_flow 镜像尚无数据；当前按 MISSING_DATA 降级，不阻断交易主链")
    elif money_flow_mirror.get("fresh") is not True:
        suggestions.append(
            "StockDB MCP money_flow 镜像陈旧："
            f"latest={money_flow_mirror.get('latest_date')} lag={money_flow_mirror.get('lag_days')}；"
            "消费方按 MISSING_DATA 降级"
        )
    if money_flow_pool.get("coverage") is not None and money_flow_pool.get("pass") is not True:
        suggestions.append(
            f"StockDB MCP money_flow 候选池覆盖率 {money_flow_pool.get('coverage')} < 0.90，继续观察宽窗补齐"
        )

    # 东方财富直连兜底护栏（plan §6/§11 + §10 已知限制 5）：
    # 杀闸只认 RemoteDisconnected/ConnectionReset/RST（一级告警→关总闸）；
    # 其余 http_error（SSL "Max retries exceeded"/超时）由 host failover（KD-2）+ 按域熔断吸收，
    # 降为 suggestion 观察。当 host_hits 表明失败已被备用 host 全量吸收时仅确认 failover 生效。
    _em_counters = (eastmoney_client_snapshot.get("counters") or {}) if isinstance(eastmoney_client_snapshot, dict) else {}
    _em_last_errors = (eastmoney_client_snapshot.get("last_errors") or {}) if isinstance(eastmoney_client_snapshot, dict) else {}
    _em_http_error_total = 0
    for _d, _c in _em_counters.items():
        if isinstance(_c, dict):
            _em_http_error_total += int(_c.get("http_error") or 0)
    _em_rst_hit = any(
        _msg and ("RemoteDisconnected" in str(_msg) or "ConnectionReset" in str(_msg) or "RST" in str(_msg))
        for _msg in _em_last_errors.values()
    )
    if _em_rst_hit:
        risks.append(
            "东财兜底客户端 last_errors 命中 RemoteDisconnected/ConnectionReset/RST；"
            "push2test/push2delay 行为变化，立刻关 eastmoney_fallback_enabled 总闸"
        )
    elif _em_http_error_total > 0:
        suggestions.append(
            f"东财兜底客户端 http_error={_em_http_error_total}（非 RST，SSL/超时由 host failover + 按域熔断吸收）；"
            "观察 push2test/push2delay 命中率与 breaker 状态，出现 RemoteDisconnected/RST 再关 eastmoney_fallback_enabled 总闸"
        )
    _mf_filled = int(mf_gap_fill.get("eastmoney_filled") or 0)
    _mf_failed = int(mf_gap_fill.get("eastmoney_failed") or 0)
    _mf_missing = int(mf_gap_fill.get("eastmoney_missing") or 0)
    _mf_elapsed = float(mf_gap_fill.get("eastmoney_elapsed_seconds") or 0.0)
    _mf_gap_total = _mf_filled + _mf_failed + _mf_missing
    if _mf_gap_total > 0:
        _mf_fill_ratio = _mf_filled / _mf_gap_total
        if _mf_fill_ratio < 0.80:
            suggestions.append(
                f"东财资金流 gap-fill 命中 {_mf_filled}/{_mf_gap_total}（{_mf_fill_ratio:.1%}）< 80%；"
                f"failed={_mf_failed} elapsed={_mf_elapsed:.0f}s，查客户端 snapshot 失败分类"
            )
        if _mf_elapsed > 900:
            suggestions.append(
                f"东财资金流 gap-fill 耗时 {_mf_elapsed:.0f}s > 900s，建议下调 eastmoney_money_flow_history_days"
            )
        if _mf_step.get("empty_anomaly") is True and _mf_step.get("retryable") is not True:
            risks.append(
                "资金流 empty_anomaly=true 但 retryable 未保持；"
                "empty_completed 可能已绕过守卫并终结当晚重试"
            )
        elif _mf_step.get("empty_anomaly") is True:
            suggestions.append(
                "资金流 empty_anomaly=true，应保持 retryable 并把 empty_completed 回滚为 retryable_failed"
            )

    listed_missing = stockdb_mcp_coverage.get("listed_date_missing")
    if isinstance(listed_missing, int) and listed_missing > 0:
        suggestions.append(f"StockDB MCP listed_date 仍有 {listed_missing} 个空洞")
    # billboard 镜像：仅当 prefer_mirror=true（镜像为正式主源候选）时才提示 0 行；
    # 默认 AkShare 主源 + 镜像 shadow 时不参与主链，0 行无动作价值，避免长期噪音。
    if stockdb_mcp_switches.get("billboard_prefer_mirror") is True:
        bb_mirror = stockdb_mcp_coverage.get("billboard") or {}
        if not bb_mirror.get("rows"):
            suggestions.append("StockDB MCP billboard 镜像尚无数据（prefer_mirror=true 时会影响主链）")
        elif bb_mirror.get("fresh") is not True:
            suggestions.append(
                "StockDB MCP billboard 镜像陈旧："
                f"latest={bb_mirror.get('latest_date')} lag={bb_mirror.get('lag_days')}"
            )
    # index_weights：index_rebalance 已启用，权重镜像是其可选增强，保留提示
    iw_mirror = stockdb_mcp_coverage.get("index_weights") or {}
    if not iw_mirror.get("rows"):
        suggestions.append("StockDB MCP index_weights 镜像尚无数据（index_rebalance 权重分位 bonus 无输入）")
    elif iw_mirror.get("fresh") is not True:
        suggestions.append(
            "StockDB MCP index_weights 镜像陈旧："
            f"latest={iw_mirror.get('latest_date')} lag={iw_mirror.get('lag_days')}"
        )

runtime_phase = config_data.get("paper_trading_runtime_phase")
active_trading_window = in_trading_window(now_cst)
index_event_mirror = stockdb_mcp_coverage.get("index_constituent_events") or {}
index_event_db = (
    new_data_db_probe.get("index_events")
    if new_data_db_probe.get("ok") and isinstance(new_data_db_probe.get("index_events"), dict)
    else {}
)
new_data_quality_summary = {
    "session_members": {
        "tick_enabled": tick_enabled_members,
        "tick_missing": missing_tick_session_members,
        "index_rebalance_enabled": index_rebalance_enabled_member,
    },
    "tick": {
        "coordinator": tick_coordinator_stats,
        "disabled_by_load_guard": "tick_data" in disabled_data_lanes,
        "latest_hunt_status": {
            code: strategy_status_summary.get(code) for code in TICK_HUNT_STRATEGY_CODES
        },
        "liquidity_toxicity_observability": (
            "non-triggered avoid MISSING_DATA 不写入 decision_snapshots.avoid_hits；"
            "只能结合 tick_data lane 与协调器诊断，不得伪造完整缺数率"
        ),
    },
    "index_rebalance": {
        "mirror": index_event_mirror,
        "latest_event_distribution": index_event_db,
        "latest_strategy_status": strategy_status_summary.get(
            INDEX_REBALANCE_STRATEGY_CODE
        ),
    },
    "main_money_flow": {
        "in_frozen_session": MAIN_MONEY_FLOW_CODE in enabled_member_codes,
        "latest_strategy_status": strategy_status_summary.get(MAIN_MONEY_FLOW_CODE),
        "v2_gate": "15:35",
    },
    "db_probe": {
        "ok": new_data_db_probe.get("ok"),
        "error": new_data_db_probe.get("error"),
    },
}

if not new_data_db_probe.get("ok"):
    suggestions.append(
        "本轮 tick/index 数据质量只读 DB 探针失败："
        + str(new_data_db_probe.get("error") or "unknown")
    )

invalid_index_actions = int(index_event_db.get("invalid_action_count") or 0)
if invalid_index_actions > 0:
    risks.append(f"index_constituent_events 存在 {invalid_index_actions} 条非法 action")
if stockdb_mcp_switches.get("index") is True:
    if not index_event_mirror.get("rows"):
        suggestions.append("index_constituent_events 镜像尚无事件，index_rebalance 将保持 NOT_TRIGGERED")
    elif index_event_mirror.get("fresh") is not True:
        suggestions.append(
            "index_constituent_events 镜像陈旧："
            f"latest={index_event_mirror.get('latest_date')} lag={index_event_mirror.get('lag_days')}"
        )

if selected_session_is_active:
    if active_trading_window and missing_tick_session_members:
        message = "active session 缺少 tick 策略成员：" + ",".join(missing_tick_session_members)
        if len(missing_tick_session_members) == len(TICK_STRATEGY_CODES):
            risks.append(message + "；无法验收本轮 tick 接入")
        else:
            suggestions.append(message + "；只能验收已进入冻结会话的子集")
    if active_trading_window and tick_enabled_members:
        if not tick_coordinator_stats:
            risks.append("active session 已包含 tick 策略，但 input_manifest 缺 tick_data_coordinator 诊断")
        if "tick_data" in disabled_data_lanes:
            suggestions.append("本周期 tick_data lane 被负载守卫禁用，4 个 tick 策略已 fail-closed 剔除")
        timeout_count = int(tick_coordinator_stats.get("timeouts") or 0)
        if timeout_count > 0:
            suggestions.append(f"本周期 StockDB MCP tick 超时 {timeout_count} 次，检查 MISSING_DATA 占比")
        day_fetches = int(tick_coordinator_stats.get("day_remote_fetches") or 0)
        day_limit = int(tick_coordinator_stats.get("max_fetches_per_day") or 0)
        if day_limit > 0 and day_fetches >= day_limit:
            suggestions.append(f"tick 日预算已耗尽：{day_fetches}/{day_limit}，后续策略将 MISSING_DATA")
        # 东财 tick 当日兜底安全网（plan §6/§11）：stale_rejected 占比 > 50% 即杀闸。
        _outcome_counts = tick_coordinator_stats.get("outcome_counts") or {}
        _tk_fresh = int(_outcome_counts.get("fresh") or 0)
        _tk_stale = int(_outcome_counts.get("stale_rejected") or 0)
        _tk_remote = int(tick_coordinator_stats.get("remote_fetches") or 0)
        if _tk_remote > 0 and _tk_fresh == 0:
            suggestions.append("tick outcome_counts.fresh=0 但有远程取数，tick 链可能未通")
        if (_tk_fresh + _tk_stale) > 0 and _tk_stale / (_tk_fresh + _tk_stale) > 0.5:
            risks.append(
                f"tick stale_rejected 占比 {_tk_stale / (_tk_fresh + _tk_stale):.1%} > 50%；"
                "东财盘中延迟超 15 分钟，立刻关 eastmoney_tick_enabled"
            )
        _budget_s = float(tick_coordinator_stats.get("budget_seconds") or 0.0)
        if _budget_s > 0 and abs(_budget_s - 25.0) > 0.01:
            risks.append(
                f"tick budget_seconds={_budget_s} 不是 25；P1-N4 棘轮可能仍在或 round-3 修复未部署"
            )
        if tick_coordinator_stats and tick_coordinator_stats.get("cycle_holders") is None:
            suggestions.append(
                "tick manifest 缺 cycle_holders，round-4 共享周期口径可能未部署"
            )
        for code in TICK_HUNT_STRATEGY_CODES:
            status = strategy_status_summary.get(code) or {}
            total = int(status.get("latest_symbol_count") or 0)
            missing_ratio = status.get("missing_ratio")
            if total == 0:
                suggestions.append(f"{code} 今日尚无可统计的最新策略状态")
            elif isinstance(missing_ratio, (int, float)) and total >= 5 and missing_ratio >= 0.8:
                suggestions.append(
                    f"{code} 最新标的 MISSING_DATA 占比 {missing_ratio:.1%}（{total} 个），"
                    "tick 数据质量或轮转覆盖偏低"
                )
    if active_trading_window and not index_rebalance_enabled_member:
        suggestions.append("active session 未启用 index_rebalance，无法观察其真实策略贡献")
    _mmf_in_session = MAIN_MONEY_FLOW_CODE in enabled_member_codes
    _mmf_status = strategy_status_summary.get(MAIN_MONEY_FLOW_CODE) or {}
    _after_v2_gate = now_cst.hour > 15 or (now_cst.hour == 15 and now_cst.minute >= 35)
    if not _mmf_in_session:
        suggestions.append(
            "active session 冻结快照无 main_money_flow，V2 不可观察；"
            "需显式 POST /api/strategy-groups/backfill-active-session-main-money-flow"
        )
    elif not _after_v2_gate:
        suggestions.append(
            "V2（main_money_flow 正式日级决策快照）仍等 15:35 日级流程，禁止用盘中快照冒充"
        )
    elif int(_mmf_status.get("latest_symbol_count") or 0) == 0:
        suggestions.append(
            "15:35 已过但今日决策快照尚无 main_money_flow，V2 未闭环"
        )
    index_status = strategy_status_summary.get(INDEX_REBALANCE_STRATEGY_CODE) or {}
    index_missing = int((index_status.get("status_counts") or {}).get("missing_data") or 0)
    if index_missing > 0:
        suggestions.append(
            f"index_rebalance 最新状态中有 {index_missing} 个 MISSING_DATA；"
            "正常无事件应为 NOT_TRIGGERED，需查事件注入或因子异常"
        )

if active_trading_window and runtime_phase != "intraday_active":
    risks.append(f"当前处于连续竞价时段，但调度状态为 {runtime_phase or 'unknown'}")

if not selected_session_is_active:
    if active_trading_window:
        risks.append(
            "连续竞价时段没有 active 模拟盘会话"
            + (
                f"（仅找到已关闭会话 id={selected_session.get('id')}）"
                if selected_session
                else "（会话列表为空）"
            )
        )
    elif selected_session:
        suggestions.append(
            f"当前无 active 会话，巡检回落到已关闭会话 id={selected_session.get('id')}"
            f"（status={selected_session.get('status')}）；其权益/持仓为历史数据，"
            "换账户后与当前 bridge 账户无关，不可当作现状"
        )
else:
    last_tick = parse_iso(session_data.get("last_intraday_tick_at") or selected_session.get("last_intraday_tick_at"))
    interval_seconds = int(runtime_data.get("interval_seconds") or config_data.get("paper_trading_intraday_interval_seconds") or 60)
    stale_seconds = max(180, 3 * interval_seconds)
    if active_trading_window and last_tick is not None:
        lag = (now_cst.astimezone(last_tick.tzinfo) - last_tick).total_seconds()
        if lag > stale_seconds:
            risks.append(f"盘中心跳滞后 {int(lag)} 秒，超过阈值 {stale_seconds} 秒")
    if trade_summary["anomalies"]:
        risks.append(f"最近交易中存在 {len(trade_summary['anomalies'])} 笔异常订单状态")
    if trade_summary.get("submission_unknown_ratio_recent", 0) > 0.05:
        suggestions.append(
            f"最近交易 submission_unknown 占比 {trade_summary['submission_unknown_ratio_recent']:.2%}，"
            "需观察 gm-api agent 下单确认与 /orders/query 找回链路"
        )

if candidate_summary_all.get("ok"):
    if candidate_summary_all.get("seconds", 0) > 20:
        risks.append(f"candidate-summary 全量接口耗时 {candidate_summary_all['seconds']} 秒，超过 20 秒")
else:
    risks.append("candidate-summary 全量接口不可用")

if group_summary_item:
    selection_status = group_summary_item.get("selection_filter_status")
    if selection_status == "selection_filters_contract_degraded":
        suggestions.append("selection_filters 仍处于 contract degraded，需结合 execution_prefilter 一起解读")

if provider_manifest:
    unavailable = sorted([key for key, value in provider_manifest.items() if value == "unavailable"])
    severe = [key for key in unavailable if key != "itick"]
    if unavailable:
        suggestions.append("数据源降级：" + ", ".join(unavailable))
    if severe:
        risks.append("主链路相关 provider 不可用：" + ", ".join(severe))

# 资源：根分区为唯一阻断级信号；build cache / q-hunter 旧 tag 由 deploy_remote 成功路径自洁，仅观察。
if root_usage and root_usage.get("use_percent", 0) >= 80:
    risks.append(
        f"根分区使用率达到 {root_usage['use_percent']}%"
        "（优先核对 DB 卷/日志/非 q-hunter 镜像与卷，勿默认归因旧应用镜像）"
    )
if build_cache_gb is not None and build_cache_gb >= 5:
    suggestions.append(
        f"Docker build cache 约 {build_cache_gb}GB（deploy_remote 成功会 builder prune；"
        f"长期未部署或 prune 失败时再手工清理，不作阻断）"
    )
qh_image_tags = []
if docker_images.get("ok") and docker_images.get("output"):
    for line in docker_images["output"].splitlines():
        ref = (line.split("\t", 1)[0] or "").strip()
        if ref.startswith("q-hunter:"):
            qh_image_tags.append(ref)
if len(qh_image_tags) > 2:
    suggestions.append(
        f"q-hunter 镜像 tag 数={len(qh_image_tags)}（成功部署应仅保留 current+previous）："
        + ", ".join(qh_image_tags)
        + "；可核对 deploy_remote cleanup_images"
    )

# §2.1 运维自动化护栏判定（2026-05-09）

# 启动配置：通过 API 获取启动时的关键配置快照
startup_config_data = (startup_config.get("data") or {}) if startup_config.get("ok") else {}
if not startup_config.get("ok"):
    suggestions.append("启动配置 API 不可用，无法验证 .env 配置是否就位")
else:
    # 检查关键配置
    llm_enabled = startup_config_data.get("llm_enabled", False)
    env = startup_config_data.get("env", "")
    if not llm_enabled:
        suggestions.append("启动配置显示 llm_enabled=False，确认 .env 的 LLM_PROVIDER_TYPE / LLM_API_KEY 是否配置（prod 下会硬阻断启动）")
    # env=prod 但仍然启动成功说明 LLM 已配；dev/staging 允许未配，不告警
    if env == "prod" and not llm_enabled:
        risks.append("启动配置自相矛盾：env=prod 且 llm_enabled=False（理论上 _enforce_prod_llm_requirement 会阻断，异常需查）")

# runtime-health：dragon_tiger 触发率 + event llm_ratio 两项恢复曲线
rh_data = runtime_health.get("data") if runtime_health.get("ok") else None
if isinstance(rh_data, dict):
    dt_section = rh_data.get("dragon_tiger") or {}
    ev_section = rh_data.get("event_score_method") or {}
    dt_total = int(dt_section.get("total_evaluations") or 0)
    dt_ratio = float(dt_section.get("triggered_ratio") or 0.0)
    ev_total = int(ev_section.get("total_events") or 0)
    ev_llm_ratio = float(ev_section.get("llm_ratio") or 0.0)
    ev_fallback_ratio = float(ev_section.get("legacy_fallback_ratio") or 0.0)

    # dragon_tiger 已改为"已完成交易日 × 唯一标的"口径。先检查源样本与
    # 运行池优先保留率，不能再对分钟快照累计触发率直接调阈值。
    dt_daily = [item for item in (dt_section.get("daily") or []) if isinstance(item, dict)]
    current_dt_runtime = dt_section.get("current_runtime") or {}
    source_insufficient_days = [
        item.get("trade_date")
        for item in dt_daily
        if int(item.get("max_cross_section_sample_count") or 0) < 30
    ]
    if source_insufficient_days:
        suggestions.append(
            "dragon_tiger 以下交易日横向样本不足 30："
            + ", ".join(str(day) for day in source_insufficient_days)
            + "；先核查龙虎榜上游/预热，不调整 min_cross_section_pct"
        )
    priority_recall = current_dt_runtime.get("runtime_priority_recall")
    top_signal_recall = current_dt_runtime.get("top_signal_recall")
    if isinstance(priority_recall, (int, float)) and priority_recall < 0.9:
        risks.append(
            f"dragon_tiger 运行池仅保留 {priority_recall:.1%} 的有效龙虎榜候选，"
            "候选预算正在丢失策略信号"
        )
    if isinstance(top_signal_recall, (int, float)) and top_signal_recall < 0.9:
        risks.append(
            f"dragon_tiger 运行池仅保留 {top_signal_recall:.1%} 的龙虎榜高分标的，"
            "需检查候选优先排序"
        )
    if len(dt_daily) >= 3:
        recent_daily = dt_daily[-3:]
        trigger_counts = [int(item.get("unique_triggered") or 0) for item in recent_daily]
        source_healthy = not any(
            int(item.get("max_cross_section_sample_count") or 0) < 30
            for item in recent_daily
        )
        priority_healthy = not isinstance(priority_recall, (int, float)) or priority_recall >= 0.9
        top_signal_healthy = not isinstance(top_signal_recall, (int, float)) or top_signal_recall >= 0.9
        if source_healthy and priority_healthy and top_signal_healthy and all(count < 5 for count in trigger_counts):
            suggestions.append(
                "dragon_tiger 连续 3 个已完成交易日唯一触发数低于 5，且源样本与运行池保留正常；"
                "可评估将 min_cross_section_pct 从 0.85 小幅下调至 0.80"
            )
        if any(count > 15 for count in trigger_counts):
            suggestions.append(
                "dragon_tiger 最近 3 个交易日存在唯一触发数超过 15，"
                "需复核 min_cross_section_pct 是否过松"
            )
    # event 链路：LLM 启用但占比极低说明预算不够 or 命中 budget_exceeded 多
    if ev_total >= 100 and ev_llm_ratio < 0.30 and ev_fallback_ratio > 0.40:
        suggestions.append(
            f"event 评分链路 LLM 占比 {ev_llm_ratio:.2%}、legacy_fallback 占比 {ev_fallback_ratio:.2%}（样本 {ev_total}）；"
            " 检查 llm_call_budget_per_run 是否需要上调，或 .env 的 LLM_PROVIDER_TYPE 是否真实生效"
        )
    # budget_exceeded 占比过高单独提示
    method_counts = ev_section.get("score_method_counts") or {}
    budget_count = int(method_counts.get("llm_budget_exceeded_keyword") or 0)
    if ev_total > 0 and budget_count / max(ev_total, 1) > 0.30:
        suggestions.append(
            f"event 链路 llm_budget_exceeded_keyword 占比 {budget_count}/{ev_total}，"
            "LLM 预算明显不够，建议把 llm_call_budget_per_run 从 500 上调"
        )
    # llm_call_failed_keyword 突增：先查 LLM 服务/API 配置，不直接调预算
    failed_count = int(method_counts.get("llm_call_failed_keyword") or 0)
    if ev_total >= 100 and failed_count / max(ev_total, 1) > 0.10:
        risks.append(
            f"event 链路 llm_call_failed_keyword 占比 {failed_count}/{ev_total}（>10%）："
            "LLM 服务/API 配置或网络异常，先查 .env 的 LLM_PROVIDER_TYPE / LLM_API_KEY 与调用失败原因，"
            "不要直接调预算"
        )
    # 新增：LLM 恢复到高健康度 → 如果曾因噪声上调过 budget,可评估是否回调
    if ev_total >= 200 and ev_llm_ratio > 0.70 and budget_count == 0 and ev_fallback_ratio < 0.05:
        suggestions.append(
            f"event 链路 LLM 占比 {ev_llm_ratio:.2%}（样本 {ev_total}），budget_exceeded=0 且 legacy_fallback<5%；"
            "若曾把 llm_call_budget_per_run 从 200 上调到 500，可考虑回调观察：若仍健康则长期保留 500，否则回 200 节省成本"
        )
elif not runtime_health.get("ok"):
    risks.append("runtime-health API 不可用：" + (runtime_health.get("error") or ""))

# ---------------------------------------------------------------------------
# 当日龙虎榜 T-1 拉取失败告警（2026-08-12 新增，08-10 事故后）
# 日级决策拉取 T-1 榜单失败/不可用会在 paper_trading_daily.py 打 warning；
# 巡检直接从当日容器日志识别，避免只看 runtime_health 事后聚合。
# ---------------------------------------------------------------------------
dt_log = run(
    [
        "bash",
        "-lc",
        "docker logs --since 24h q_hunter_app 2>&1 "
        "| grep -E '龙虎榜 T-1 拉取失败|龙虎榜 T-1 榜单为空|模拟盘龙虎榜加载异常' "
        "| tail -5",
    ]
)
dt_log_lines = [line for line in (dt_log.get("output") or "").splitlines() if line.strip()]
if dt_log.get("ok") and dt_log_lines:
    failed_lines = [l for l in dt_log_lines if ("拉取失败" in l or "加载异常" in l)]
    empty_lines = [l for l in dt_log_lines if "榜单为空" in l]
    if failed_lines:
        risks.append(
            "当日龙虎榜 T-1 拉取失败/不可用（近 24h 日志）:\n"
            + "\n".join(failed_lines[:3])
            + "\n后果：截面分位 100% 回退 legacy_source_sample_insufficient，"
            "先查上游 AkShare/Eastmoney 与缓存 TTL"
        )
    if empty_lines:
        suggestions.append(
            "当日龙虎榜 T-1 榜单为空（近 24h 日志）：" + empty_lines[0][:160]
        )
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 账户级浮盈落袋（Profit Sweep）
# 台账不存在时整段为 not_enabled，不产生风险（未启用是合法状态）。
# ---------------------------------------------------------------------------


def _dec(value):
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _floor_step(amount, step):
    if amount is None or step is None or step <= 0:
        return None
    return ((amount / step).to_integral_value(rounding=ROUND_DOWN) * step).quantize(
        Decimal("0.01")
    )


sweep_ledger = fetch(f"{BASE}/paper-trading/sweep/ledger")
sweep_events = fetch(f"{BASE}/paper-trading/sweep/events?limit=30")
sweep_silence = fetch(f"{BASE}/paper-trading/sweep/order-silence", timeout=max(20, TIMEOUT))
sweep_realization = fetch(f"{BASE}/paper-trading/sweep/realization/orders?limit=100")
sweep_capital_hold_log = run(
    [
        "bash",
        "-lc",
        "docker logs --since 12h q_hunter_app 2>&1 "
        "| grep -o 'capital_hold=[0-9.]*' | tail -3 | tr '\\n' ' '",
    ]
)

sweep_summary = {"enabled": False, "state": "unknown"}
ledger_data = sweep_ledger.get("data") if sweep_ledger.get("ok") else None

if not sweep_ledger.get("ok"):
    sweep_summary["state"] = "api_unavailable"
    risks.append("profit sweep 台账 API 不可用：" + (sweep_ledger.get("error") or ""))
elif not isinstance(ledger_data, dict) or not ledger_data.get("exists"):
    sweep_summary["state"] = "not_enabled"
else:
    status = ledger_data.get("status")
    ratio = _dec(ledger_data.get("sweep_ratio"))
    step = _dec(ledger_data.get("sweep_step"))
    trigger = _dec(ledger_data.get("sweep_trigger"))
    locked = _dec(ledger_data.get("locked_in_account"))
    capital_hold = _dec(ledger_data.get("capital_hold"))
    backing_required = _dec(ledger_data.get("backing_required"))
    last_settled = ledger_data.get("last_settled_trade_date")
    sweep_summary.update(
        {
            "enabled": True,
            "state": status,
            "account_id": ledger_data.get("account_id"),
            "principal": ledger_data.get("principal"),
            "profit_high_water": ledger_data.get("profit_high_water"),
            "swept_total": ledger_data.get("swept_total"),
            "withdrawn_total": ledger_data.get("withdrawn_total"),
            "locked_in_account": ledger_data.get("locked_in_account"),
            "capital_hold": ledger_data.get("capital_hold"),
            "pending_realization": ledger_data.get("pending_realization"),
            "realization_inflight": ledger_data.get("realization_inflight"),
            "realized_cash_reserved": ledger_data.get("realized_cash_reserved"),
            "config": {
                "sweep_ratio": ledger_data.get("sweep_ratio"),
                "sweep_trigger": ledger_data.get("sweep_trigger"),
                "sweep_step": ledger_data.get("sweep_step"),
            },
            "last_settled_trade_date": last_settled,
        }
    )

    if status == "alarm_readonly":
        risks.append(
            "profit sweep 台账处于 alarm_readonly（背书缺口）：账户现金低于在账锁定额，"
            "结算已停摆，需核对是否有未登记的外部出入金"
        )

    # —— 每日结算及时性：15:30 起进入结算窗口；15:45 后应已完成当日结算 ——
    today_str = now_cst.date().isoformat()
    current_minutes = now_cst.hour * 60 + now_cst.minute
    in_settle_window = 15 * 60 + 30 <= current_minutes < 15 * 60 + 45
    after_settle_deadline = current_minutes >= 15 * 60 + 45
    if status == "enabled" and in_settle_window and last_settled != today_str:
        suggestions.append(
            f"profit sweep 今日 ≥15:30 待调度 settle（当前 {now_cst.strftime('%H:%M')}，"
            f"last_settled_trade_date={last_settled}）；勿手工抢跑除非排障，15:45 后再复核"
        )
    if status == "enabled" and after_settle_deadline and last_settled != today_str:
        risks.append(
            f"profit sweep 当日（{today_str}）结算未完成，last_settled_trade_date={last_settled}；"
            "先看订单静默与 bridge 查询是否失败，必要时 strict 对账后手工 settle"
        )

    # —— 背书校验（以 bridge 实际可用现金为准）——
    bridge_available_cash = None
    acct_payload = (bridge_account_snapshot or {}).get("data")
    if isinstance(acct_payload, dict):
        bridge_available_cash = _dec(
            acct_payload.get("available_cash")
            if acct_payload.get("available_cash") is not None
            else acct_payload.get("cash")
        )
    sweep_summary["bridge_available_cash"] = (
        str(bridge_available_cash) if bridge_available_cash is not None else None
    )
    if (
        bridge_available_cash is not None
        and backing_required is not None
        and bridge_available_cash < backing_required - Decimal("1")
    ):
        risks.append(
            f"profit sweep 背书缺口：bridge 可用现金 {bridge_available_cash} < "
            f"应背书额 {backing_required}（locked+reserved）"
        )

    # —— go/no-go 核验：从最近一条 settlement 事件重算 target_swept 与锁定额 ——
    events_payload = sweep_events.get("data") if sweep_events.get("ok") else None
    events = (events_payload or {}).get("items") if isinstance(events_payload, dict) else None
    latest_settlement = None
    settlement_sweeps = {}
    if isinstance(events, list):
        for item in events:
            if not isinstance(item, dict):
                continue
            if item.get("event_type") == "settlement" and latest_settlement is None:
                latest_settlement = item
            if item.get("event_type") == "sweep":
                settlement_sweeps.setdefault(item.get("trade_date"), item)
        sweep_summary["recent_event_types"] = [
            {"event_type": i.get("event_type"), "trade_date": i.get("trade_date")}
            for i in events[:8]
            if isinstance(i, dict)
        ]

    if latest_settlement is not None:
        payload = latest_settlement.get("payload") or {}
        eligible_profit = _dec(payload.get("eligible_profit"))
        actual_target = _dec(payload.get("target_swept"))
        lockable_total = _dec(payload.get("lockable_total"))
        expected_target = None
        if eligible_profit is not None and trigger is not None and ratio is not None:
            if eligible_profit >= trigger:
                expected_target = _floor_step(eligible_profit * ratio, step)
            else:
                expected_target = Decimal("0.00")
        target_match = (
            expected_target is not None
            and actual_target is not None
            and expected_target == actual_target.quantize(Decimal("0.01"))
        )
        verification = {
            "trade_date": latest_settlement.get("trade_date"),
            "eligible_profit": str(eligible_profit) if eligible_profit is not None else None,
            "actual_target_swept": str(actual_target) if actual_target is not None else None,
            "expected_target_swept": str(expected_target) if expected_target is not None else None,
            "formula": "floor(eligible_profit * sweep_ratio / sweep_step) * sweep_step，未达 sweep_trigger 时为 0",
            "target_swept_match": target_match,
            "lockable_total": str(lockable_total) if lockable_total is not None else None,
        }
        # sweep 事件金额必须等于当日 lockable_total
        same_day_sweep = settlement_sweeps.get(latest_settlement.get("trade_date"))
        if same_day_sweep is not None:
            sweep_amount = _dec((same_day_sweep.get("payload") or {}).get("amount"))
            verification["sweep_event_amount"] = (
                str(sweep_amount) if sweep_amount is not None else None
            )
            verification["sweep_amount_match"] = (
                sweep_amount is not None
                and lockable_total is not None
                and sweep_amount == lockable_total
            )
            if verification["sweep_amount_match"] is False:
                risks.append(
                    f"profit sweep 当日 sweep 事件金额 {sweep_amount} 与 lockable_total "
                    f"{lockable_total} 不一致，锁定额账实不符"
                )
        elif lockable_total is not None and lockable_total > 0:
            risks.append(
                f"profit sweep 结算 lockable_total={lockable_total} 但缺少对应 sweep 事件，事件流不完整"
            )
        if expected_target is not None and not target_match:
            risks.append(
                f"profit sweep 锁定目标口径不符：实际 target_swept={actual_target}，"
                f"按 floor({eligible_profit} × {ratio} / {step}) × {step} 应为 {expected_target}"
            )
        sweep_summary["settlement_verification"] = verification

    # —— sizing 是否真的看到了锁定额：盘中日志 capital_hold vs 台账 capital_hold ——
    log_holds = []
    if sweep_capital_hold_log.get("ok"):
        log_holds = re.findall(r"capital_hold=([0-9.]+)", sweep_capital_hold_log.get("output") or "")
    sweep_summary["intraday_log_capital_hold"] = log_holds
    if log_holds and capital_hold is not None:
        latest_log_hold = _dec(log_holds[-1])
        sweep_summary["intraday_log_capital_hold_latest"] = str(latest_log_hold)
        if latest_log_hold is not None and abs(latest_log_hold - capital_hold) > Decimal("1"):
            risks.append(
                f"profit sweep sizing 口径不一致：盘中日志 capital_hold={latest_log_hold}，"
                f"台账 capital_hold={capital_hold}；买入 sizing 可能未扣减锁定额"
            )
    elif capital_hold is not None and capital_hold > 0 and not log_holds:
        suggestions.append(
            "profit sweep 台账 capital_hold>0 但近 12 小时盘中日志未见 capital_hold 字段；"
            "非交易时段属正常，交易时段需确认盘中 tick 是否在跑"
        )

    # —— Phase 2 变现：开关、订单与占用不变量 ——
    realization_payload = sweep_realization.get("data") if sweep_realization.get("ok") else None
    if isinstance(realization_payload, dict):
        realization_enabled = bool(realization_payload.get("enabled"))
        orders = realization_payload.get("items") or []
        non_terminal_statuses = {
            "pending",
            "submitted",
            "accepted",
            "partially_filled",
            "pending_cancel",
            "submission_unknown",
            "reconcile_pending_price",
        }
        non_terminal = [
            o
            for o in orders
            if isinstance(o, dict) and o.get("status") in non_terminal_statuses
        ]
        occupied_sum = Decimal("0")
        for o in non_terminal:
            amount = _dec(o.get("occupied_amount"))
            if amount is not None:
                occupied_sum += amount
        inflight = _dec(ledger_data.get("realization_inflight"))
        sweep_summary["realization"] = {
            "enabled": realization_enabled,
            "order_count": len(orders),
            "non_terminal_count": len(non_terminal),
            "occupied_sum": str(occupied_sum),
            "ledger_inflight": str(inflight) if inflight is not None else None,
            "inflight_matches_occupied": (
                inflight is not None and inflight == occupied_sum
            ),
            "pending_price_orders": [
                o.get("client_order_id")
                for o in non_terminal
                if o.get("status") == "reconcile_pending_price"
            ],
        }
        if inflight is not None and inflight != occupied_sum:
            risks.append(
                f"profit sweep 占用不变量被破坏：台账 realization_inflight={inflight}，"
                f"未终态订单 occupied_amount 合计={occupied_sum}"
            )
        stuck = sweep_summary["realization"]["pending_price_orders"]
        if stuck:
            risks.append(
                f"profit sweep 有 {len(stuck)} 笔变现订单卡在 reconcile_pending_price："
                f"{stuck}；会持续破坏订单静默并阻塞结算，先 POST /sweep/realization/reconcile，"
                "仍不恢复则用 /sweep/realization/force-close（需 note）"
            )
        if realization_enabled:
            suggestions.append(
                "profit sweep Phase 2 变现执行器已启用；需持续核对占用不变量、"
                "成交-对账窗口内不回买、日终转正金额与真实现金一致"
            )

    # —— 订单静默（结算前置条件）——
    silence_payload = sweep_silence.get("data") if sweep_silence.get("ok") else None
    if isinstance(silence_payload, dict):
        sweep_summary["order_silence"] = silence_payload
        if silence_payload.get("reason") == "bridge_query_failed":
            risks.append(
                "profit sweep 订单静默判定失败（bridge 查询不可用）：结算/提现按设计保守停摆，"
                "需先修 bridge"
            )

    # —— 提现在途提醒 ——
    pending_withdrawal = _dec(ledger_data.get("pending_withdrawal"))
    if pending_withdrawal is not None and pending_withdrawal > 0:
        suggestions.append(
            f"profit sweep 存在在途提现申请 {pending_withdrawal}；"
            "需在次日 09:30 前 confirm（校验现金差）或 cancel，否则盘中窗口会自动过期"
        )

# —— 日级 worker 耗时与结算阻塞判定 ——
_dw_scheduler_profile = daily_worker_perf.get("scheduler_profile") or {}
_dw_execute_seconds = _dw_scheduler_profile.get("execute_daily_seconds")
_dw_predownload_thread = daily_worker_perf.get("predownload_thread") or {}
_dw_predownload_seconds = (_dw_predownload_thread.get("last_profile") or {}).get("predownload_seconds")
_dw_order_gate = daily_worker_perf.get("order_gate") or {}
_dw_blocked_seconds = daily_worker_perf.get("sweep_settle_blocked_seconds")
_after_daily_window = (now_cst.hour * 60 + now_cst.minute) >= 15 * 60 + 45

if daily_worker_perf.get("worker_stuck") is True:
    risks.append(
        "日级 worker 已被判定 stuck（last_started_at="
        + str(daily_worker_perf.get("last_started_at"))
        + "）；结算已不再被它阻塞，但提现申请闸门仍会被挡"
    )
if isinstance(_dw_execute_seconds, (int, float)) and _dw_execute_seconds > 1800:
    risks.append(
        "决策链路 execute_daily 耗时 "
        + str(round(_dw_execute_seconds / 60, 1))
        + " 分钟（>30 分），直接损害决策实时性；看 daily_worker_perf.execute_daily.steps_desc 定位大头"
    )
if isinstance(_dw_predownload_seconds, (int, float)) and _dw_predownload_seconds > 900:
    risks.append(
        "收盘后分钟线预热耗时 "
        + str(round(_dw_predownload_seconds / 60, 1))
        + " 分钟（>15 分）；已移出 worker 线程，仅影响次日盘中缓存新鲜度"
    )
if isinstance(_dw_blocked_seconds, (int, float)) and _dw_blocked_seconds > 300:
    risks.append(
        "profit sweep 结算因下单段互斥被推迟 "
        + str(round(_dw_blocked_seconds / 60, 1))
        + " 分钟（>5 分，正常应为秒级）；查下单段是否异常长或下单门未释放"
    )
if isinstance(_dw_order_gate.get("orders_forced"), int) and _dw_order_gate["orders_forced"] > 0:
    risks.append(
        "下单门曾在未获取的情况下放行下单 orders_forced="
        + str(_dw_order_gate["orders_forced"])
        + "：下单与结算可能并发过，必须核对当日 capital_hold 与背书告警"
    )
if isinstance(_dw_order_gate.get("stale_reclaimed"), int) and _dw_order_gate["stale_reclaimed"] > 0:
    risks.append(
        "下单门持有超时被强制回收 stale_reclaimed="
        + str(_dw_order_gate["stale_reclaimed"])
        + "：下单段挂死过（>600s），查 bridge 下单是否卡死"
    )
if _after_daily_window and selected_session_is_active and not daily_worker_perf.get("execute_daily"):
    suggestions.append(
        "未采到日级耗时埋点（input_manifest.daily_perf 缺失）：确认已发布包含 "
        "daily_perf_probe 的版本且 paper_trading_daily_perf_probe_enabled=true；"
        "本日无法给出分步结论"
    )

result = {
    "collected_at": now_cst.isoformat(),
    "bridge": {
        "docker_ps": docker_ps,
        "app_health": app_health,
        "system_config": system_config,
        "bridge_health": bridge_health,
        "runtime_phase": runtime_phase,
        "startup_config": startup_config_data if startup_config.get("ok") else None,
        "bridge_url": bridge_base_url,
        "bridge_account_id": bridge_account_id,
        "bridge_bearer_token_configured": bool(bridge_token),
    },
    "gm_api_agent": {
        "health": bridge_agent_health,
        "session": bridge_session_status,
        "account_snapshot_probe": {
            "ok": bridge_account_snapshot.get("ok"),
            "seconds": bridge_account_snapshot.get("seconds"),
            "summary": {
                "account_id": account_snapshot_data.get("account_id"),
                "total_equity": account_snapshot_data.get("total_equity"),
                "available_cash": account_snapshot_data.get("available_cash"),
                "market_value": account_snapshot_data.get("market_value"),
                "position_count": account_snapshot_data.get("position_count"),
            } if isinstance(account_snapshot_data, dict) else None,
            "error": bridge_account_snapshot.get("error"),
        },
        "command_queue": command_queue_summary,
    },
    "paper_trading": {
        "intraday_runtime": intraday_runtime,
        "selected_session": {
            "id": (selected_session or {}).get("id"),
            "is_active": selected_session_is_active,
            "stale_closed_fallback": bool(selected_session) and not selected_session_is_active,
            "group_id": (selected_session or {}).get("group_id"),
            "group_name": (selected_session or {}).get("group_name"),
            "status": (selected_session or {}).get("status"),
            "last_intraday_tick_at": session_data.get("last_intraday_tick_at") or (selected_session or {}).get("last_intraday_tick_at"),
            "position_count": session_data.get("position_count") or (selected_session or {}).get("position_count"),
            "current_equity": session_data.get("current_equity") or (selected_session or {}).get("current_equity"),
            "available_cash": session_data.get("available_cash") or (selected_session or {}).get("available_cash"),
        },
        "trade_summary": trade_summary,
        "positions": position_summary,
        "daily_worker_perf": daily_worker_perf,
    },
    "strategy_group": {
        "group_summary": group_summary_item,
        "group_preview": (group_preview.get("data") if group_preview and group_preview.get("ok") else group_preview),
        "provider_manifest": provider_manifest,
        "candidate_summary_all_probe": candidate_summary_all,
    },
    "p0_governance": {
        "runtime_health": runtime_health,
    },
    "profit_sweep": sweep_summary,
    "market_universe": {
        "base_snapshot": base_snapshot,
    },
    "stockdb": stockdb_probe_summary,
    "stockdb_mcp": stockdb_mcp_summary,
    "new_data_quality": new_data_quality_summary,
    "eastmoney_fallback": {
        "client_snapshot": eastmoney_client_snapshot,
        "money_flow_gap_fill": mf_gap_fill,
        "note": "snapshot 仅在 active session 完成一个盘中周期后落入 input_manifest；counters.*.http_error 含 RemoteDisconnected 为一级告警",
    },
    "disk": {
        "root_usage": root_usage,
        "df_h": df_h,
        "docker_system_df": docker_system_df,
        "docker_ps_size": docker_ps_size,
        "docker_images": docker_images,
        "build_cache_gb": build_cache_gb,
        "qh_image_tags": qh_image_tags,
        "qh_image_tag_count": len(qh_image_tags),
        "resource_policy": {
            "root_usage_risk_threshold_percent": 80,
            "build_cache_observe_gb": 5,
            "qh_tag_observe_above": 2,
            "note": "根分区≥80%进 risks；build cache / q-hunter 旧 tag 仅 suggestions；deploy_remote 成功路径自洁",
        },
    },
    "risks": risks,
    "suggestions": suggestions,
}

print(json.dumps(result, ensure_ascii=False, indent=2))
"""
    return template.replace("__TIMEOUT__", str(timeout)).replace(
        "__SESSION_ID__", session_expr
    )


def run_remote_python(script: str) -> str:
    proc = subprocess.run(
        ["ssh", "qh", "python3", "-"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        message = proc.stderr.strip() or proc.stdout.strip() or "远端执行失败"
        raise RuntimeError(message)
    return proc.stdout


def main() -> int:
    args = parse_args()
    try:
        output = run_remote_python(build_remote_script(args.timeout, args.session_id))
        payload: Any = json.loads(output)
    except Exception as exc:
        print(
            json.dumps(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
