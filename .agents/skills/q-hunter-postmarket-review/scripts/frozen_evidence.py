"""盘后 checker 和累计索引共用的按日证据契约。仅读本地原件，不发请求。"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

CST = ZoneInfo("Asia/Shanghai")


def read_object(path: Path):
    with path.open(encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: 不是 JSON 对象")
    return data


def instant(value):
    if not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else None


def local_day(value):
    t = instant(value)
    return t.astimezone(CST).date().isoformat() if t else None


def rows_of(payload, label):
    rows = payload.get("items")
    if not isinstance(rows, list) or payload.get("total") != len(rows):
        raise ValueError(f"{label}: total/items 数量不符")
    ids = set()
    for row in rows:
        if (
            not isinstance(row, dict)
            or type(row.get("id")) is not int
            or row["id"] in ids
        ):
            raise ValueError(f"{label}: 行不是实体、缺 id 或 id 重复")
        ids.add(row["id"])
    return rows


def same_scope(payload, day, sid, label):
    if payload.get("date") != day or payload.get("session_id") != sid:
        raise ValueError(f"{label}: 日期/会话不符，预期 {day}/session-{sid}")


def decision_rows(payload, day, sid):
    same_scope(payload, day, sid, "decisions")
    rows = rows_of(payload, "decisions")
    for r in rows:
        if r.get("session_id") != sid or local_day(r.get("decision_time")) != day:
            raise ValueError(f"decision {r['id']}: 行日期/会话不符")
    return rows


def cumulative_rows(payload, sid):
    rows = rows_of(payload, "trades")
    for r in rows:
        if r.get("session_id") != sid or local_day(r.get("created_at")) is None:
            raise ValueError(f"trade {r['id']}: 累计文件行日期/会话无效")
    return rows


def frozen_sell_costs(freeze, cumulative):
    """截至目标日的累计卖单成本凭据，不依赖该单创建日是否有独立目录。"""
    block = freeze.get("cumulative_sell_costs")
    if block is None:  # 旧件无此投影，不能猜测成本。
        return {}
    if not isinstance(block, dict):
        raise ValueError("累计卖单成本不是对象")
    day, sid = freeze["date"], freeze["session_id"]
    expected = {
        r["id"]: r
        for r in cumulative
        if r.get("direction") == "sell"
        and r.get("realized_fee_coverage") == "full_lifecycle"
        and local_day(r["created_at"]) <= day
        and (
            local_day(r.get("filled_at") or r.get("submitted_at") or r["created_at"])
            or "unknown"
        )
        <= day
    }
    rows = rows_of(block, "cumulative_sell_costs")
    if set(expected) != {r["id"] for r in rows}:
        raise ValueError("累计卖单成本清单与截至目标日的全生命周期卖单不符")
    for r in rows:
        if r.get("session_id") != sid or any(
            r.get(k) != expected[r["id"]].get(k)
            for k in (
                "symbol",
                "filled_quantity",
                "filled_price",
                "gross_pnl",
                "net_pnl",
                "realized_pnl_fee_total",
            )
        ):
            raise ValueError(
                f"trade {r['id']}: 累计卖单成本凭据与委托实体/账面结果不符"
            )
    return {
        r["id"]: r["cost_basis_at_fill"]
        for r in rows
        if r.get("cost_basis_at_fill") is not None
    }


def check_freeze(freeze, day, sid, cumulative, decisions):
    """同日逐单核对后才拼接 SQL 独有的 extra 与 API 独有的决策/费用投影。"""
    same_scope(freeze, day, sid, "daily-freeze")
    cut = freeze.get("trades_daily") or {}
    slices = rows_of(cut, "trades_daily")
    expected = {r["id"]: r for r in cumulative if local_day(r["created_at"]) == day}
    if set(expected) != {r["id"] for r in slices}:
        raise ValueError("当日冻结与累计订单 ID 集合不符")
    directions = Counter(r.get("direction") for r in slices)
    if set(directions) - {"buy", "sell"} or cut.get("by_direction") != {
        k: directions[k] for k in ("buy", "sell")
    }:
        raise ValueError("当日冻结买卖笔数不符")
    merged = []
    for raw in slices:
        api = expected[raw["id"]]
        if (
            raw.get("session_id", sid if freeze.get("schema_version") == 1 else None)
            != sid
            or local_day(raw.get("created_at")) != day
        ):
            raise ValueError(f"trade {raw['id']}: 冻结行日期/会话不符")
        for k in (
            "symbol",
            "direction",
            "order_status",
            "quantity",
            "filled_quantity",
            "submitted_price",
            "filled_price",
            "commission",
            "gross_pnl",
            "net_pnl",
            "created_at",
            "submitted_at",
            "filled_at",
        ):
            a, b = raw.get(k), api.get(k)
            if k.endswith("_at"):
                if (a and not instant(a)) or (b and not instant(b)):
                    raise ValueError(f"trade {raw['id']}: 无效时间 {k}")
                a, b = instant(a), instant(b)
            if a != b:
                raise ValueError(f"trade {raw['id']}: 冻结与累计 {k} 不符 ({a} / {b})")
        extra = raw.get("extra")
        if not isinstance(extra, dict) and extra is not None:
            raise ValueError(f"trade {raw['id']}: extra 不是对象")
        extra = extra or {}
        for k in ("realized_fee_coverage", "realized_pnl_fee_total"):
            if k in extra and extra[k] != api.get(k):
                raise ValueError(f"trade {raw['id']}: 冻结账面 {k} 与累计不符")
        fees = extra.get("execution_fees") or {}
        for k in ("status", "total_fee"):
            if k in fees and fees[k] != (api.get("execution_fees") or {}).get(k):
                raise ValueError(f"trade {raw['id']}: 冻结成交费用 {k} 与累计不符")
        merged.append(
            {
                **api,
                "extra": extra,
                "cost_basis_at_fill": extra.get("cost_basis_at_fill"),
            }
        )
    if decisions is not None:
        stats = freeze.get("decisions_daily") or {}
        if stats.get("total") != len(decisions) or stats.get("by_action") != dict(
            Counter(r.get("final_action") for r in decisions)
        ):
            raise ValueError("当日冻结与完整决策条数/动作分布不符")
    return merged


def target_manifest(freeze, session, day):
    """往日补导时只承认自带目标日标记的 funnel，不回填当时不存在的滚动键。"""
    captured = freeze.get("manifest_asof_run") or {}
    keys = captured.get("keys") or {}
    session_manifest = session.get("input_manifest") or {}
    m = {}
    if not freeze:
        return m
    # session.json 如确在目标日更新并已完成当日 tick，即使 SQL 切片次日才补导，也不丢弃该原件。
    if (
        local_day(session.get("last_intraday_tick_at")) == day
        and local_day(session.get("updated_at")) == day
    ):
        m.update(session_manifest)
    if local_day(captured.get("read_at")) == day:
        completed = keys.get("last_intraday_tick_completed_at") or (
            session.get("last_intraday_tick_at") if m else None
        )
        if local_day(completed) == day:
            m.update(keys)
    latest = (keys.get("entry_funnel") or {}).get("latest") or {}
    if latest.get("trade_date") == day:
        m["entry_funnel"] = keys["entry_funnel"]
    # 日级执行独立于最后一次盘中心跳。两个键必须来自同一份目标会话快照。
    for k in ("daily_perf", "daily_bars_runtime"):
        m.pop(k, None)
    for source in (keys, session_manifest):
        profile, bars = (
            source.get("daily_perf") or {},
            source.get("daily_bars_runtime") or {},
        )
        if (
            profile.get("session_id") == freeze.get("session_id")
            and profile.get("finished_at")
            and profile.get("trade_date") == bars.get("trade_date") == day
            and (
                "run_started_at" not in bars
                or (
                    bars.get("run_started_at")
                    and bars["run_started_at"] == profile.get("started_at")
                )
            )
        ):
            m.update(daily_perf=profile, daily_bars_runtime=bars)
            break
    return m


def session_row(payload, sid):
    if payload.get("id") == sid:
        return payload
    if isinstance(payload.get("items"), list):
        matches = [
            r for r in payload["items"] if isinstance(r, dict) and r.get("id") == sid
        ]
        if len(matches) == 1:
            return matches[0]
    raise ValueError(f"session.json: 无唯一匹配 session-{sid}")
