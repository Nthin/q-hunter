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


def summarize_position_book(positions):
    rows = [item for item in positions if isinstance(item, dict)]

    def number(value):
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    pnl_rows = [(item, number(item.get("unrealized_pnl"))) for item in rows]
    top_profit = max(pnl_rows, key=lambda pair: pair[1], default=(None, 0.0))
    top_loss = min(pnl_rows, key=lambda pair: pair[1], default=(None, 0.0))
    return {
        "position_count": len(rows),
        "market_value": round(sum(number(item.get("market_value")) for item in rows), 2),
        "unrealized_pnl": round(sum(pnl for _, pnl in pnl_rows), 2),
        "profitable_count": sum(1 for _, pnl in pnl_rows if pnl > 0),
        "losing_count": sum(1 for _, pnl in pnl_rows if pnl < 0),
        "flat_count": sum(1 for _, pnl in pnl_rows if pnl == 0),
        "top_profit": {
            "symbol": top_profit[0].get("symbol"),
            "unrealized_pnl": top_profit[1],
        } if top_profit[0] else None,
        "top_loss": {
            "symbol": top_loss[0].get("symbol"),
            "unrealized_pnl": top_loss[1],
        } if top_loss[0] else None,
    }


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


def query_strategy_data_quality(session_id):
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

# 当前启动配置与 runtime-health。
startup_config = fetch(f"{BASE}/system/startup-config")
runtime_health = fetch(f"{BASE}/system/runtime-health?days=7", timeout=max(20, TIMEOUT))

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

# 日级任务当前状态：分步耗时 + provider 来源分布
daily_perf = session_input_manifest.get("daily_perf") or {}
daily_perf_predownload = session_input_manifest.get("daily_perf_predownload") or {}

# 盘中 tick 分阶段耗时回显（2026-10-20 部署镜像 20261020-155559-4b8c4fb 起）。
# 部署前/未完成首个周期时为空，不判故障；盘中首个周期完成后应非空。
intraday_perf_stats = session_input_manifest.get("intraday_perf") or {}
minute_bars_cache_stats = session_input_manifest.get("minute_bars_cache") or {}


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
    "source": "session.input_manifest.daily_perf",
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
strategy_data_db_probe = query_strategy_data_quality((selected_session or {}).get("id"))
strategy_status_rows = (
    strategy_data_db_probe.get("strategy_status")
    if strategy_data_db_probe.get("ok") and isinstance(strategy_data_db_probe.get("strategy_status"), list)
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
position_book_summary = summarize_position_book(position_summary)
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

# 东方财富直连兜底护栏：杀闸只认 RemoteDisconnected/ConnectionReset/RST；
# 其余 http_error 由 host failover 与按域熔断吸收，进入观察项。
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
        "立刻关 eastmoney_fallback_enabled 总闸"
    )
elif _em_http_error_total > 0:
    suggestions.append(
        f"东财兜底客户端 http_error={_em_http_error_total}（非 RST，已由 host failover/熔断吸收）；"
        "观察备用 host 命中率与 breaker 状态"
    )

runtime_phase = config_data.get("paper_trading_runtime_phase")
active_trading_window = in_trading_window(now_cst)

# ---------------------------------------------------------------------------
# 盘中分钟线 bucket 缓存与 tick 分阶段耗时（2026-10-20 部署镜像
# 20261020-155559-4b8c4fb 新增回显；2026-10-21 修正验收口径）。
# 判断逻辑：
# - 盘中已完成周期但 manifest 缺 minute_bars_cache/intraday_perf →
#   must_handle（回显链路未写入，规则第十条）。
# - 缓存是否跨实例生效：必须同时满足 provider_instances > 1 且 hits > 0。
#   2026-10-21 现场教训：旧实现在单实例复用下 hits 很高，但生产每 tick 新建
#   provider，缓存随实例归零 → hits 恒 0、cache_size 恒等于 calls。
#   因此 provider_instances>1 且 hits==0 是「缓存未生效」的决定性证据（规则第十二条）。
# - misses/calls 只作观察信号：stats 跨 bucket 累积，每桶首个 tick 必然全 miss，
#   稳态期望值为 ~1/(每桶 tick 数)=20%；达到 30% 以上说明存在重复拉取，但不单独
#   判故障，避免把桶边界误判为缓存失效。
# - intraday_perf 仅作分解回显（step1~step9 + loop.*），用于定位 per-symbol
#   成本；不解帧不判故障，异常交由 R1 路径 3 专项（postmarket-review O1）。
_mb_calls = int(minute_bars_cache_stats.get("calls") or 0)
_mb_misses = int(minute_bars_cache_stats.get("misses") or 0)
_mb_hits = int(minute_bars_cache_stats.get("hits") or 0)
_mb_instances = minute_bars_cache_stats.get("provider_instances")
_mb_scope = minute_bars_cache_stats.get("scope")
_mb_verdicts = []
if active_trading_window and runtime_phase == "intraday_active":
    if not minute_bars_cache_stats or not intraday_perf_stats:
        _mb_verdicts.append(
            "must_handle: 盘中周期已完成但 manifest 缺 minute_bars_cache/intraday_perf 回显"
            "（部署 20261020-155559-4b8c4fb 后应存在；缺失即写入链路故障）"
        )
    elif _mb_instances is None:
        _mb_verdicts.append(
            "observe: minute_bars_cache 缺 provider_instances/scope 回显（旧镜像），"
            "无法区分「缓存未生效」与「已生效且全命中」"
        )
    elif _mb_calls > 0 and _mb_hits == 0 and int(_mb_instances) > 1:
        _mb_verdicts.append(
            f"must_handle: 分钟线缓存跨实例未生效（provider_instances={_mb_instances}、"
            f"calls={_mb_calls}、hits=0、cache_size={minute_bars_cache_stats.get('cache_size')}）"
            "——缓存随 provider 实例重建，每 tick 归零"
        )
    elif _mb_calls > 0 and _mb_hits > 0 and int(_mb_instances) > 1:
        _mb_verdicts.append(
            f"pass: 分钟线 bucket 缓存跨实例生效（scope={_mb_scope} "
            f"provider_instances={_mb_instances} calls={_mb_calls} hits={_mb_hits} "
            f"misses={_mb_misses}）"
        )
        if _mb_misses / _mb_calls > 0.30:
            _mb_verdicts.append(
                f"observe: 分钟线 misses/calls={_mb_misses}/{_mb_calls}"
                f"={_mb_misses / _mb_calls:.0%}>30%（稳态期望 ~20%）——疑似桶内重复拉取"
            )
    elif _mb_calls > 0 and _mb_hits > 0:
        _mb_verdicts.append(
            f"observe: 分钟线缓存 provider_instances={_mb_instances}（≤1）且 hits={_mb_hits}"
            "—— 单实例复用下的命中不能证明跨实例生效，需下一 tick 重读"
        )
    elif _mb_calls > 0:
        _mb_verdicts.append(
            f"observe: 分钟线缓存 calls={_mb_calls} 但 hits=0 且 provider_instances="
            f"{_mb_instances}（bucket 首个 tick 属正常）"
        )
minute_bars_cache_effect = {
    "scope": "上一完成盘中周期（input_manifest 快照）；部署 2026-10-20 后生效",
    "stats": minute_bars_cache_stats,
    "intraday_perf_digest": {
        "steps": [
            s for s in (intraday_perf_stats.get("steps") or []) if isinstance(s, dict)
        ][:12],
        "calls": {
            k: v
            for k, v in (intraday_perf_stats.get("calls") or {}).items()
            if k.startswith("loop.")
        },
    }
    if intraday_perf_stats
    else None,
    "verdicts": _mb_verdicts,
}

# ---------------------------------------------------------------------------
# tick 预取生效性与周期预算挤压（2026-10-16 修复后专项，盘中必报）
# 背景：预取调用点曾把已是 ISO 字符串的 state.trade_date 当 date 对象调 .isoformat()，
# 抛 AttributeError 后被同层 except 静默吞掉，自 2026-08-13 接入起从未真正执行。
# 修复后必须确认两件事：(a) 预取真的被调用；(b) 它没有挤压策略评估阶段的取数预算。
# 注意：预取与评估共享同一周期远程墙钟预算（budget_seconds）与每周期取数额度
# （max_fetches_per_cycle），因此预取耗时必然计入评估阶段可用窗口。
# ---------------------------------------------------------------------------
_tk_interval = int(
    runtime_data.get("interval_seconds")
    or config_data.get("paper_trading_intraday_interval_seconds")
    or 60
)
_tk_budget = float(tick_coordinator_stats.get("budget_seconds") or 0.0)
_tk_fetch_elapsed = float(tick_coordinator_stats.get("fetch_elapsed_seconds") or 0.0)
_tk_pf_calls = tick_coordinator_stats.get("prefetch_calls")
_tk_pf_symbols = int(tick_coordinator_stats.get("prefetch_symbols") or 0)
_tk_pf_hits = int(tick_coordinator_stats.get("prefetch_hits") or 0)
_tk_pf_elapsed = float(tick_coordinator_stats.get("prefetch_elapsed_seconds") or 0.0)
_tk_outcome_counts = tick_coordinator_stats.get("outcome_counts") or {}
_tk_budget_exhausted = int(_tk_outcome_counts.get("budget_exhausted") or 0)
_tk_prefetch_skipped = int(_tk_outcome_counts.get("prefetch_skipped") or 0)
_tk_cycle_duration = float(
    session_input_manifest.get("cycle_duration_seconds")
    or tick_coordinator_stats.get("cycle_duration_seconds")
    or 0.0
)
_tk_deadline_ratio = float(session_input_manifest.get("deadline_ratio") or 0.0)
_tk_ewma_duration = float(session_input_manifest.get("ewma_duration_seconds") or 0.0)
_tk_candidate_before = int(session_input_manifest.get("candidate_count_before_budget") or 0)
_tk_candidate_after = int(session_input_manifest.get("candidate_count_after_budget") or 0)
_tk_slow_threshold = 0.85 * _tk_interval
_tk_overrun_ratio = float(config_data.get("paper_trading_intraday_load_overrun_ratio") or 1.2)
_tk_overrun_ratio_source = (
    "runtime_config"
    if config_data.get("paper_trading_intraday_load_overrun_ratio") is not None
    else "script_default（/api/system/config 未暴露该阈值，仅作比较基线）"
)
_tk_prefetch_coverage = (
    _tk_pf_symbols / _tk_candidate_after
    if (_tk_candidate_after > 0 and _tk_pf_calls is not None)
    else None
)
_tk_prefetch_hit_ratio = _tk_pf_hits / _tk_pf_symbols if _tk_pf_symbols > 0 else None
_tk_verdicts = []
if _tk_pf_calls is None:
    _tk_verdicts.append("unknown: manifest 缺 prefetch_calls，无法区分「未调用」与「全命中缓存」")
elif "tick_data" in disabled_data_lanes:
    _tk_verdicts.append("not_applicable: 本周期 tick_data lane 被负载守卫禁用，预取按设计未进入")
elif int(_tk_pf_calls) == 0:
    _tk_verdicts.append(
        "must_handle: 预取未被调用（prefetch_calls=0）——检查预取调用点是否抛异常被 except 静默吞掉"
    )
else:
    if _tk_prefetch_coverage is not None and _tk_prefetch_coverage < 0.5:
        _tk_verdicts.append(
            f"observe: 预取覆盖 {_tk_pf_symbols}/{_tk_candidate_after}"
            f"（{_tk_prefetch_coverage:.1%}）低于切片候选数 50%，预取未跑满运行池"
        )
    if _tk_budget > 0 and _tk_pf_elapsed >= _tk_budget * 0.9:
        _tk_verdicts.append(
            f"observe: 预取耗时 {_tk_pf_elapsed:.2f}s 接近周期远程预算 {_tk_budget:.1f}s，"
            "评估阶段可用取数窗口被压缩"
        )
    if _tk_budget_exhausted > 0:
        _tk_verdicts.append(
            f"observe: budget_exhausted={_tk_budget_exhausted}，须区分「预取自身按预算收手」"
            "与「评估阶段取数被拒」，后者表现为 tick 策略 MISSING_DATA 上升"
        )
    if _tk_prefetch_skipped > 0:
        _tk_verdicts.append(
            f"observe: prefetch_skipped={_tk_prefetch_skipped}，预取已因预算耗尽收手并取消剩余预取"
        )
    if _tk_fetch_elapsed >= _tk_budget > 0:
        _tk_verdicts.append(
            f"observe: fetch_elapsed_seconds={_tk_fetch_elapsed:.2f} 已达预算 {_tk_budget:.1f}s，"
            "本周期后续取数将被 budget_exhausted 拒绝"
        )
    if _tk_cycle_duration >= _tk_slow_threshold:
        _tk_verdicts.append(
            f"must_handle: 周期耗时 {_tk_cycle_duration:.2f}s 达到慢 tick 阈值 "
            f"{_tk_slow_threshold:.1f}s（0.85×{_tk_interval}s），负载守卫将累积降载"
        )
    if _tk_deadline_ratio > _tk_overrun_ratio:
        _tk_verdicts.append(
            f"must_handle: deadline_ratio={_tk_deadline_ratio:.3f} 超 overrun 阈值 {_tk_overrun_ratio}"
        )
    if session_input_manifest.get("load_shed_applied"):
        _tk_verdicts.append(
            "must_handle: 本周期已触发降载（load_shed_applied=true）"
        )
    if session_input_manifest.get("partial_evaluation"):
        # 触发链说明（2026-10-20 实测）：partial_evaluation 的直接产物是
        # intraday_load_reason=deadline_reserved_for_orders（候选循环被剩余时间截断），
        # 与 deadline_ratio 超阈值是两条独立触发路径；deadline_ratio 未超阈不代表周期健康。
        _tk_verdicts.append(
            "must_handle: 本周期 partial_evaluation=true，候选循环被剩余时间截断"
            f"（intraday_load_reason={session_input_manifest.get('intraday_load_reason')}）；"
            "注意 deadline_ratio 正常不能否定此项（10-20 实测 ratio≈0.88 仍持续 partial）"
        )

# 负载守卫状态与预取是否执行无关，单独在链后追加，避免被上面的分支提前截断。
_tk_load_state = session_input_manifest.get("intraday_load_state")
if _tk_load_state and _tk_load_state != "closed":
    _tk_verdicts.append(
        f"must_handle: 负载守卫非闭合（intraday_load_state={_tk_load_state}，"
        f"reason={session_input_manifest.get('intraday_load_reason')}）；"
        "half_open 为保护性限流、open 时只平仓"
    )
if not _tk_verdicts:
    _tk_verdicts.append("pass: 预取已执行且未观测到预算挤压信号")
tick_prefetch_effect = {
    "scope": "上一完成盘中周期（input_manifest 快照）；非盘中读数可能滞后于最近周期",
    "interval_seconds": _tk_interval,
    "prefetch_calls": _tk_pf_calls,
    "prefetch_symbols": _tk_pf_symbols,
    "prefetch_hits": _tk_pf_hits,
    "prefetch_elapsed_seconds": _tk_pf_elapsed,
    "prefetch_hit_ratio": (
        round(_tk_prefetch_hit_ratio, 4) if _tk_prefetch_hit_ratio is not None else None
    ),
    "prefetch_coverage_of_sliced_candidates": (
        round(_tk_prefetch_coverage, 4) if _tk_prefetch_coverage is not None else None
    ),
    "budget_seconds": _tk_budget,
    "fetch_elapsed_seconds": _tk_fetch_elapsed,
    "cycle_duration_seconds": _tk_cycle_duration,
    "deadline_ratio": _tk_deadline_ratio,
    "ewma_duration_seconds": _tk_ewma_duration,
    "slow_tick_threshold_seconds": round(_tk_slow_threshold, 1),
    "overrun_ratio_threshold": _tk_overrun_ratio,
    "overrun_ratio_threshold_source": _tk_overrun_ratio_source,
    "candidate_count_before_budget": _tk_candidate_before,
    "candidate_count_after_budget": _tk_candidate_after,
    "candidate_budget": session_input_manifest.get("candidate_budget"),
    "next_candidate_budget": session_input_manifest.get("next_candidate_budget"),
    "intraday_load_state": session_input_manifest.get("intraday_load_state"),
    "intraday_load_reason": session_input_manifest.get("intraday_load_reason"),
    "load_shed_applied": session_input_manifest.get("load_shed_applied"),
    "partial_evaluation": session_input_manifest.get("partial_evaluation"),
    "tick_lane_disabled": "tick_data" in disabled_data_lanes,
    "budget_exhausted": _tk_budget_exhausted,
    "prefetch_skipped": _tk_prefetch_skipped,
    "day_remote_fetches": tick_coordinator_stats.get("day_remote_fetches"),
    "max_fetches_per_day": tick_coordinator_stats.get("max_fetches_per_day"),
    "verdicts": _tk_verdicts,
}
index_event_db = (
    strategy_data_db_probe.get("index_events")
    if strategy_data_db_probe.get("ok") and isinstance(strategy_data_db_probe.get("index_events"), dict)
    else {}
)
data_source_strategy_summary = {
    "session_members": {
        "tick_enabled": tick_enabled_members,
        "tick_missing": missing_tick_session_members,
        "index_rebalance_enabled": index_rebalance_enabled_member,
        "main_money_flow_enabled": MAIN_MONEY_FLOW_CODE in enabled_member_codes,
    },
    "tick": {
        "coordinator": tick_coordinator_stats,
        "prefetch_effect": tick_prefetch_effect,
        "minute_bars_cache_effect": minute_bars_cache_effect,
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
        "production_update_status": "frozen_no_writer",
        "latest_event_distribution": index_event_db,
        "latest_strategy_status": strategy_status_summary.get(
            INDEX_REBALANCE_STRATEGY_CODE
        ),
    },
    "main_money_flow": {
        "production_input_status": "unavailable_fail_closed_expected",
        "latest_strategy_status": strategy_status_summary.get(MAIN_MONEY_FLOW_CODE),
    },
    "db_probe": {
        "ok": strategy_data_db_probe.get("ok"),
        "error": strategy_data_db_probe.get("error"),
    },
}

if not strategy_data_db_probe.get("ok"):
    suggestions.append(
        "策略数据质量只读 DB 探针失败："
        + str(strategy_data_db_probe.get("error") or "unknown")
    )

invalid_index_actions = int(index_event_db.get("invalid_action_count") or 0)
if invalid_index_actions > 0:
    risks.append(f"index_constituent_events 存在 {invalid_index_actions} 条非法 action")
if selected_session_is_active:
    if active_trading_window and missing_tick_session_members:
        message = "active session 缺少 tick 策略成员：" + ",".join(missing_tick_session_members)
        if len(missing_tick_session_members) == len(TICK_STRATEGY_CODES):
            risks.append(message + "；盘中 tick 策略未进入运行链路")
        else:
            suggestions.append(message + "；仅已启用成员参与当前运行")
    if active_trading_window and tick_enabled_members:
        if not tick_coordinator_stats:
            risks.append("active session 已包含 tick 策略，但 input_manifest 缺 tick_data_coordinator 诊断")
        if "tick_data" in disabled_data_lanes:
            suggestions.append("本周期 tick_data lane 被负载守卫禁用，4 个 tick 策略已 fail-closed 剔除")
        timeout_count = int(tick_coordinator_stats.get("timeouts") or 0)
        if timeout_count > 0:
            suggestions.append(f"本周期 tick 远程取数超时 {timeout_count} 次，检查 MISSING_DATA 占比")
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
                f"tick budget_seconds={_budget_s} 不是当前固定值 25，远程窗口预算配置异常"
            )
        if tick_coordinator_stats and tick_coordinator_stats.get("cycle_holders") is None:
            suggestions.append(
                "tick manifest 缺 cycle_holders，无法确认进程级共享周期状态"
            )
        # 预取调用插桩（2026-10-16）：prefetch_calls=0 与「已调用但全部命中缓存」
        # 必须分开判读；前者是调用点异常被 except 吞掉的典型症状，按需处理项。
        # tick_data lane 被禁用时预取按设计不会进入，不算调用点故障。
        if tick_coordinator_stats.get("prefetch_calls") is None:
            suggestions.append(
                "tick manifest 缺 prefetch_calls，无法区分「预取未调用」与「预取全命中缓存」"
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
    # 候选池覆盖文案一致性（2026-10-16 修复专项）：notes 里的市值覆盖计数必须与
    # market_cap_coverage_summary 同源。旧实现用未过滤股票列表全量作分母，
    # 与 summary 的 scope 分母不同，导致同一接口自相矛盾（生产实例 3197/5572 vs 3044/3044）。
    _mc_summary = group_summary_item.get("market_cap_coverage_summary") or {}
    _mc_derived = _mc_summary.get("derived_count")
    _mc_total = _mc_summary.get("candidate_total")
    _coverage_notes = [
        n
        for n in (group_summary_item.get("notes") or [])
        if isinstance(n, str) and n.startswith("当前市值派生覆盖")
    ]
    _mc_note_nums = None
    if _coverage_notes:
        _m = re.search(r"覆盖\s*(\d+)\s*/\s*(\d+)", _coverage_notes[0])
        if _m:
            _mc_note_nums = (int(_m.group(1)), int(_m.group(2)))
    tick_candidate_note_consistency = {
        "summary_derived": _mc_derived,
        "summary_candidate_total": _mc_total,
        "note_counts": list(_mc_note_nums) if _mc_note_nums else None,
        "coverage_note_count": len(_coverage_notes),
        "consistent": None,
    }
    if _mc_note_nums and _mc_derived is not None and _mc_total is not None:
        tick_candidate_note_consistency["consistent"] = _mc_note_nums == (
            int(_mc_derived),
            int(_mc_total),
        )
        if not tick_candidate_note_consistency["consistent"]:
            risks.append(
                f"候选池市值覆盖文案与 summary 口径漂移：notes {_mc_note_nums[0]}/{_mc_note_nums[1]} "
                f"vs summary {_mc_derived}/{_mc_total}；同一接口存在两套覆盖计数"
            )
    elif _mc_note_nums is None:
        suggestions.append(
            "候选池摘要缺市值覆盖文案，无法核对 notes 与 market_cap_coverage_summary 是否同源"
        )
    if len(_coverage_notes) > 1:
        suggestions.append(
            f"候选池摘要出现 {len(_coverage_notes)} 条市值覆盖文案，应只有 1 条（重算后未去重）"
        )

# tick 预取专项结论：只要 manifest 带协调器快照就报，不依赖 tick 策略成员或交易时段。
# 预取由盘中调度在每个 tick 调用（只受 tick_data lane 门禁），与 tick 策略是否入组无关。
if tick_coordinator_stats:
    for _verdict in tick_prefetch_effect.get("verdicts") or []:
        if _verdict.startswith("must_handle:"):
            risks.append("tick 预取专项核查 " + _verdict)
        elif _verdict.startswith(("observe:", "unknown:")):
            suggestions.append("tick 预取专项核查 " + _verdict)

# 分钟线 bucket 缓存回显专项（2026-10-20 部署后）：与预取专项同口径汇入。
if minute_bars_cache_stats or intraday_perf_stats:
    for _verdict in minute_bars_cache_effect.get("verdicts") or []:
        if _verdict.startswith("must_handle:"):
            risks.append("分钟线缓存专项核查 " + _verdict)
        elif _verdict.startswith(("observe:", "unknown:")):
            suggestions.append("分钟线缓存专项核查 " + _verdict)

if provider_manifest:
    unavailable = sorted([key for key, value in provider_manifest.items() if value == "unavailable"])
    severe = [key for key in unavailable if key != "itick"]
    if unavailable:
        suggestions.append("数据源降级：" + ", ".join(unavailable))
    if severe:
        risks.append("主链路相关 provider 不可用：" + ", ".join(severe))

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

# 当前策略健康：dragon_tiger 运行质量 + event 评分方法分布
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
# 当日龙虎榜 T-1 拉取失败告警：直接读取近 24h 日志，避免只看聚合结果。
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
# 当前账户浮盈落袋与资金不变量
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
    risks.append("profit sweep 台账不存在或未启用，与当前生产配置不一致")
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
    elif status != "enabled":
        risks.append(f"profit sweep 台账状态为 {status}，与当前 enabled 配置不一致")

    # —— 当前交易日结算及时性：15:30 起进入结算窗口；15:45 后应完成 ——
    today_str = now_cst.date().isoformat()
    current_minutes = now_cst.hour * 60 + now_cst.minute
    is_current_trade_day = (group_summary_item or {}).get("trade_date") == today_str
    in_settle_window = 15 * 60 + 30 <= current_minutes < 15 * 60 + 45
    after_settle_deadline = current_minutes >= 15 * 60 + 45
    settled_today = last_settled == today_str
    if not is_current_trade_day:
        settlement_state = "not_due"
    elif settled_today:
        settlement_state = "settled"
    elif current_minutes < 15 * 60 + 30:
        settlement_state = "waiting_window"
    elif in_settle_window:
        settlement_state = "pending_scheduler"
    else:
        settlement_state = "overdue"
    sweep_summary["today_settlement"] = {
        "trade_date": today_str,
        "is_trade_day": is_current_trade_day,
        "state": settlement_state,
        "last_settled_trade_date": last_settled,
    }
    if status == "enabled" and is_current_trade_day and in_settle_window and not settled_today:
        suggestions.append(
            f"profit sweep 已进入结算窗口但尚未 settle（当前 {now_cst.strftime('%H:%M')}）；"
            "15:45 后仍未完成再按异常处理"
        )
    if status == "enabled" and is_current_trade_day and after_settle_deadline and not settled_today:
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

    # —— 从持久事件读回并重算 target_swept 与锁定额 ——
    if not sweep_events.get("ok"):
        risks.append("profit sweep 事件 API 不可用，无法读回结算与 sweep 事件核对资金口径")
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
        if eligible_profit is not None and step is not None:
            expected_target = _floor_step(max(eligible_profit, Decimal("0")), step)
        snap = payload.get("before") if isinstance(payload.get("before"), dict) else {}
        legacy_ratio = _dec(snap.get("sweep_ratio"))
        if legacy_ratio is None:
            legacy_ratio = ratio
        legacy_trigger = _dec(snap.get("sweep_trigger"))
        if legacy_trigger is None:
            legacy_trigger = trigger
        legacy_step = _dec(snap.get("sweep_step")) or step
        legacy_expected = None
        if (
            eligible_profit is not None
            and legacy_ratio is not None
            and legacy_trigger is not None
            and legacy_step is not None
        ):
            if eligible_profit >= legacy_trigger:
                legacy_expected = _floor_step(eligible_profit * legacy_ratio, legacy_step)
            else:
                legacy_expected = Decimal("0.00")
        actual_q = (
            actual_target.quantize(Decimal("0.01")) if actual_target is not None else None
        )
        target_match = expected_target is not None and actual_q == expected_target
        legacy_match = (
            not target_match
            and legacy_expected is not None
            and actual_q == legacy_expected.quantize(Decimal("0.01"))
        )
        verification = {
            "trade_date": latest_settlement.get("trade_date"),
            "eligible_profit": str(eligible_profit) if eligible_profit is not None else None,
            "actual_target_swept": str(actual_target) if actual_target is not None else None,
            "expected_target_swept": str(expected_target) if expected_target is not None else None,
            "formula": "floor(eligible_profit / sweep_step) * sweep_step；触发线与锁定比例已停用",
            "target_swept_match": target_match,
            "legacy_formula_match": legacy_match,
            "lockable_total": str(lockable_total) if lockable_total is not None else None,
        }
        if legacy_match:
            verification["note"] = (
                "最近一次结算仍按已停用的触发线/半额比例计算，不视为账实不符；"
                "新规则自下一交易日结算生效，水下时锁定增量为 0"
            )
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
        if expected_target is not None and not target_match and not legacy_match:
            risks.append(
                f"profit sweep 锁定目标口径不符：实际 target_swept={actual_target}，"
                f"按 floor({eligible_profit} / {step}) × {step} 应为 {expected_target}"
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

    # —— 变现执行器、订单与占用不变量 ——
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
        if not realization_enabled:
            risks.append("profit sweep 变现执行器未启用，与当前生产配置不一致；禁止巡检自动开启")
    else:
        risks.append("profit sweep 变现订单 API 不可用，无法核对占用不变量")

    # —— 订单静默（结算前置条件）——
    silence_payload = sweep_silence.get("data") if sweep_silence.get("ok") else None
    if isinstance(silence_payload, dict):
        sweep_summary["order_silence"] = silence_payload
        if silence_payload.get("reason") == "bridge_query_failed":
            risks.append(
                "profit sweep 订单静默判定失败（bridge 查询不可用）：结算/提现按设计保守停摆，"
                "需先修 bridge"
            )
    else:
        risks.append("profit sweep 订单静默 API 不可用，无法确认结算前置条件")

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
_dw_profile_trade_date = _dw_scheduler_profile.get("trade_date") or (
    (daily_worker_perf.get("execute_daily") or {}).get("trade_date")
)
_dw_today = now_cst.date().isoformat()
_dw_is_trade_day = (group_summary_item or {}).get("trade_date") == _dw_today
_after_daily_window = (now_cst.hour * 60 + now_cst.minute) >= 15 * 60 + 45

if daily_worker_perf.get("worker_stuck") is True:
    risks.append(
        "日级 worker 已被判定 stuck（last_started_at="
        + str(daily_worker_perf.get("last_started_at"))
        + "）；结算已不再被它阻塞，但提现申请闸门仍会被挡"
    )
if daily_worker_perf.get("last_error"):
    risks.append("日级 worker 最近错误：" + str(daily_worker_perf.get("last_error")))
if (_dw_predownload_thread.get("last_error")):
    suggestions.append(
        "分钟线预热最近错误：" + str(_dw_predownload_thread.get("last_error"))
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
if (
    _after_daily_window
    and _dw_is_trade_day
    and selected_session_is_active
    and not daily_worker_perf.get("worker_running")
    and _dw_profile_trade_date != _dw_today
):
    risks.append(
        f"当日日级任务未完成：当前交易日={_dw_today}，最近完成 trade_date={_dw_profile_trade_date}"
    )
elif (
    _after_daily_window
    and _dw_is_trade_day
    and selected_session_is_active
    and _dw_profile_trade_date == _dw_today
    and not daily_worker_perf.get("execute_daily")
):
    suggestions.append(
        "当日日级任务已完成但 session.input_manifest.daily_perf 缺失，"
        "无法确认本次决策耗时与 provider 来源分布"
    )

bridge_health_account = (
    bridge_health_data.get("account")
    if isinstance(bridge_health_data.get("account"), dict)
    else {}
)
current_account_summary = {
    "account_id": account_snapshot_data.get("account_id") or bridge_account_id,
    "total_equity": account_snapshot_data.get("total_equity"),
    "total_assets": bridge_health_account.get("total_assets"),
    "available_cash": account_snapshot_data.get("available_cash"),
    "market_value": account_snapshot_data.get("market_value"),
    "floating_pnl": account_snapshot_data.get("floating_pnl")
    if account_snapshot_data.get("floating_pnl") is not None
    else bridge_health_account.get("floating_pnl"),
    "frozen_cash": bridge_health_account.get("frozen_cash"),
    "position_count": account_snapshot_data.get("position_count"),
}
selected_session_summary = {
    "id": (selected_session or {}).get("id"),
    "is_active": selected_session_is_active,
    "stale_closed_fallback": bool(selected_session) and not selected_session_is_active,
    "group_id": (selected_session or {}).get("group_id"),
    "group_name": (selected_session or {}).get("group_name"),
    "status": (selected_session or {}).get("status"),
    "last_intraday_tick_at": session_data.get("last_intraday_tick_at")
    or (selected_session or {}).get("last_intraday_tick_at"),
    "position_count": session_data.get("position_count")
    or (selected_session or {}).get("position_count"),
    "current_equity": session_data.get("current_equity")
    or (selected_session or {}).get("current_equity"),
    "available_cash": session_data.get("available_cash")
    or (selected_session or {}).get("available_cash"),
}
action_status = "blocked" if risks else ("attention" if suggestions else "healthy")

result = {
    "collected_at": now_cst.isoformat(),
    "service_connectivity": {
        "container_status": docker_ps,
        "app_health": app_health,
        "system_config": system_config,
        "startup_config": startup_config_data if startup_config.get("ok") else None,
        "bridge": {
            "health": bridge_health,
            "terminal_health": bridge_terminal_health,
            "url": bridge_base_url,
            "account_id": bridge_account_id,
            "bearer_token_configured": bool(bridge_token),
        },
        "gm_api_agent": {
            "health": bridge_agent_health,
            "session": bridge_session_status,
            "command_queue": command_queue_summary,
        },
        "account_api": {
            "ok": bridge_account_snapshot.get("ok"),
            "seconds": bridge_account_snapshot.get("seconds"),
            "error": bridge_account_snapshot.get("error"),
        },
    },
    "trading_business": {
        "runtime_phase": runtime_phase,
        "intraday_runtime": intraday_runtime,
        "selected_session": selected_session_summary,
        "orders": trade_summary,
        "positions": {
            "summary": position_book_summary,
            "items": position_summary,
        },
        "candidate_pool": {
            "group_summary": group_summary_item,
            "market_cap_note_consistency": tick_candidate_note_consistency,
            "group_preview": (
                group_preview.get("data")
                if group_preview and group_preview.get("ok")
                else group_preview
            ),
            "all_groups_probe": candidate_summary_all,
        },
        "market_universe": base_snapshot,
    },
    "data_source_quality": {
        "provider_manifest": provider_manifest,
        "stockdb": stockdb_probe_summary,
        "tick": data_source_strategy_summary.get("tick"),
        "index_rebalance": data_source_strategy_summary.get("index_rebalance"),
        "main_money_flow": data_source_strategy_summary.get("main_money_flow"),
        "eastmoney": {
            "client_snapshot": eastmoney_client_snapshot,
            "snapshot_scope": "active session 完成盘中周期后写入；非盘中为空不代表故障",
        },
        "db_probe": data_source_strategy_summary.get("db_probe"),
    },
    "strategy_health": {
        "session_members": data_source_strategy_summary.get("session_members"),
        "latest_strategy_status": strategy_status_summary,
        "runtime_health": runtime_health,
    },
    "profit_and_capital": {
        "account": current_account_summary,
        "session": {
            "session_id": selected_session_summary.get("id"),
            "is_active": selected_session_summary.get("is_active"),
            "current_equity": selected_session_summary.get("current_equity"),
            "available_cash": selected_session_summary.get("available_cash"),
        },
        "positions": position_book_summary,
        "profit_sweep": sweep_summary,
    },
    "operational_health": {
        "daily_worker": daily_worker_perf,
    },
    "actions": {
        "status": action_status,
        "must_handle": risks,
        "observe": suggestions,
    },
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
