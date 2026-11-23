"""池/任务/导入/运行/结果编排（plan §3、§6）。

PG 为事实源；上限与版本检查在受保护短事务中完成；创建运行与幂等键同事务。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import cast, func, or_, select, text
from sqlalchemy.orm import undefer
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError

from app.db.engine import SessionLocal
from app.db.models import (
    LivermorePool,
    LivermoreResult,
    LivermoreRun,
)
from app.domain.livermore import chart as chart_mod
from app.domain.livermore import etf_engine, stock_engine
from app.domain.livermore.contracts import ETF_RULE_VERSION, STOCK_RULE_VERSION
from app.domain.livermore.windows import last_closed_trading_day
from app.services import livermore_limits as L
from app.services import livermore_quota as quota_mod
from app.services.livermore_catalog import has_independent_evidence
from app.services.livermore_data import (
    BJ_TZ,
    CalendarService,
    now_bj,
)
from app.services.livermore_import import decode_text, parse_items, resolve_exchange
from app.services.livermore_redis import get_client
from app.services.livermore_schedule import next_due

logger = logging.getLogger("app.livermore.service")

PREVIEW_PREFIX = "livermore:preview:"
# 短事务上限校验锁（plan §7.1：与 worker 长时 session advisory lock 键分离）
_CAP_LOCK_KEY1 = 0x4C495645  # "LIVE"
_CAP_LOCK_KEY2 = 0x43415053  # "CAPS"


def _lock_caps(db) -> None:
    if db.bind is not None and db.bind.dialect.name != "postgresql":
        return
    db.execute(
        text("SELECT pg_advisory_xact_lock(:k1, :k2)"),
        {"k1": _CAP_LOCK_KEY1, "k2": _CAP_LOCK_KEY2},
    )


class ServiceError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


# 原脚本裁决顺序（与 stock_engine / etf_engine 中 gate 调用顺序一致），用于根因漏斗展示
RULE_ORDER = {
    "stock": [
        "name_filter",
        "weekly_history",
        "weekly_trend",
        "daily_history",
        "price_range",
        "turnover",
        "daily_trend",
        "ema20_deviation",
        "trend_acceleration",
        "volume_shrink",
        "key_point_distance",
        "entry_valid",
        "stop_range",
        "stop_valid",
        "risk_reward",
    ],
    "etf": [
        "daily_history",
        "price_range",
        "turnover",
        "volatility",
        "weekly_history",
        "weekly_trend",
        "weekly_acceleration",
        "daily_trend",
        "daily_acceleration",
        "ema20_deviation",
        "volume_shrink",
        "key_point_distance",
        "risk_reward",
    ],
}
# 历史长度类门槛不通过归“暂无法判断”，不进入未命中漏斗；无计数时不显示
DATA_GATE_RULES = {"weekly_history", "daily_history"}
RULE_LABEL_FALLBACK = {
    "entry_valid": "入场价有效",
    "stop_valid": "止损价有效",
    "weekly_acceleration": "周线加速",
    "daily_acceleration": "日线加速",
}
UNAVAILABLE_CN = {
    "calendar": "交易日历不可用",
    "member_error": "单标的计算异常",
    "input_quality": "行情数据异常",
    "target_date": "缺少目标交易日行情",
    "weekly_history": "周线历史不足",
    "daily_history": "日线历史不足",
    "volume_shrink": "量能数据不足",
    "budget_exceeded": "运行预算用完未分析",
    "not_processed": "未分析",
    "run_error": "运行异常",
}


# 补取：这些暂无法判断是数据/运行层面的，可用冻结成员重取；历史长度不足、行情数据异常不属于可恢复
RECOVERABLE_RULES = {
    "target_date",
    "data_fetch",
    "budget_exceeded",
    "not_processed",
    "run_error",
    "calendar",
    "member_error",
}
NOT_RECOVERABLE_REASON_PREFIX = ("数据源无该证券行情",)


def is_recoverable(rule_id: str | None, reason: str | None) -> bool:
    if rule_id not in RECOVERABLE_RULES:
        return False
    return not any((reason or "").startswith(p) for p in NOT_RECOVERABLE_REASON_PREFIX)


def rule_version_for(kind: str) -> str:
    return STOCK_RULE_VERSION if kind == "stock" else ETF_RULE_VERSION


def params_for(kind: str) -> dict:
    if kind == "stock":
        m = stock_engine
        return {
            "rule_version": STOCK_RULE_VERSION,
            "min_price": m.MIN_PRICE,
            "max_price": m.MAX_PRICE,
            "min_turnover_est": m.MIN_TURNOVER,
            "entry_band": m.ENTRY_BAND,
            "shrink": m.VOLUME_SHRINK_MULT,
            "key_dist_pct": 5.0,
            "stop_min": m.MIN_STOP_PCT,
            "stop_max": m.MAX_STOP_PCT,
            "min_rr": 1.33,
            "daily_lookback_days": 300,
            "weekly_lookback_days": 500,
            "min_daily_bars": m.MIN_DAILY_BARS,
            "min_weekly_bars": m.MIN_WEEKLY_BARS,
        }
    m = etf_engine
    return {
        "rule_version": ETF_RULE_VERSION,
        "min_price": m.MIN_PRICE,
        "max_price": m.MAX_PRICE,
        "min_turnover": m.MIN_TURNOVER,
        "min_vol": m.MIN_DAILY_VOL,
        "entry_band": m.ENTRY_BAND,
        "shrink": m.VOLUME_SHRINK_MULT,
        "key_dist": m.KEY_POINT_MAX_DIST,
        "stop_min": m.MIN_STOP_PCT,
        "stop_max": m.MAX_STOP_PCT,
        "min_rr": m.MIN_RR,
        "daily_lookback_days": 700,
        "min_daily_bars": m.MIN_DAILY_BARS,
        "min_weekly_bars": m.MIN_WEEKLY_BARS,
    }


class LivermoreService:
    def __init__(self, catalog, calendar: CalendarService) -> None:
        self.catalog = catalog
        self.calendar = calendar

    # ---------------- 工作池 ----------------

    def ensure_work_pool(self, user_id: int, kind: str) -> LivermorePool:
        with SessionLocal() as db:
            row = db.execute(
                select(LivermorePool).where(
                    LivermorePool.user_id == user_id,
                    LivermorePool.kind == kind,
                    LivermorePool.mode == "work",
                    LivermorePool.archived_at.is_(None),
                )
            ).scalar_one_or_none()
            if row is None:
                _lock_caps(db)
                row = db.execute(
                    select(LivermorePool).where(
                        LivermorePool.user_id == user_id,
                        LivermorePool.kind == kind,
                        LivermorePool.mode == "work",
                        LivermorePool.archived_at.is_(None),
                    )
                ).scalar_one_or_none()
                if row is None:
                    row = LivermorePool(
                        user_id=user_id, kind=kind, mode="work", members=[], version=1
                    )
                    try:
                        db.add(row)
                        db.commit()
                        db.refresh(row)
                    except IntegrityError:
                        db.rollback()
                        row = db.execute(
                            select(LivermorePool).where(
                                LivermorePool.user_id == user_id,
                                LivermorePool.kind == kind,
                                LivermorePool.mode == "work",
                                LivermorePool.archived_at.is_(None),
                            )
                        ).scalar_one()
            return row

    def get_work_pool(self, user_id: int, kind: str) -> dict:
        row = self.ensure_work_pool(user_id, kind)
        return self._pool_dict(row)

    def _pool_dict(self, row: LivermorePool) -> dict:
        members = row.members or []
        if members:
            meta = self.catalog.get_members(
                [(m["exchange"], m["code"]) for m in members]
            )
            enriched = []
            for m in members:
                info = meta.get((m["exchange"], m["code"]))
                enriched.append(
                    {
                        "exchange": m["exchange"],
                        "code": m["code"],
                        "asset_type": info["asset_type"] if info else m["asset_type"],
                        "name": info["name"] if info else m.get("name") or m["code"],
                        "status": info["status"] if info else m.get("status", "listed"),
                    }
                )
        else:
            enriched = []
        return {
            "id": row.id,
            "kind": row.kind,
            "mode": row.mode,
            "name": row.name,
            "members": enriched,
            "version": row.version,
            "cycle": row.cycle,
            "run_time": row.run_time,
            "enabled": row.enabled,
            "next_due_at": row.next_due_at.astimezone(BJ_TZ).isoformat()
            if row.next_due_at
            else None,
            "archived_at": row.archived_at.astimezone(BJ_TZ).isoformat()
            if row.archived_at
            else None,
            "member_count": len(enriched),
        }

    def _resolve_and_validate_members(
        self,
        kind: str,
        keys: list[tuple[str, str]],
        current_keys: set[tuple[str, str]],
        current_map: dict[tuple[str, str], dict] | None = None,
    ) -> list[dict]:
        seen: set[tuple[str, str]] = set()
        ordered: list[tuple[str, str]] = []
        for k in keys:
            if k not in seen:
                seen.add(k)
                ordered.append(k)
        if len(ordered) > L.MAX_POOL_MEMBERS:
            raise ServiceError(
                422, f"单池最多 {L.MAX_POOL_MEMBERS} 个成员，当前选择 {len(ordered)} 个"
            )
        meta = self.catalog.get_members(ordered)
        stale = self.catalog.is_stale(kind)
        need_spot: list[tuple[str, str]] = []
        for k in ordered:
            if k in current_keys:
                continue
            m_cached = meta.get(k)
            if (
                m_cached is None
                or stale
                or m_cached.get("status") == "unverified"
                or not has_independent_evidence(
                    m_cached["asset_type"],
                    m_cached["status"],
                    m_cached.get("source_evidence"),
                )
            ):
                need_spot.append(k)
        unconfirmed: set[tuple[str, str]] = set()
        if need_spot:
            sv = self.catalog.spot_verify(need_spot, reverify_cached=True)
            if sv["gm_unavailable"]:
                sample_ex, sample_cd = sorted(sv["gm_unavailable"])[0]
                raise ServiceError(
                    503,
                    f"证券核验服务暂不可用，无法确认 {sample_ex}.{sample_cd} 的当前身份与在市状态（非未找到），请稍后重试",
                )
            meta.update(sv["resolved"])
            unconfirmed = sv.get("unconfirmed", set())
        members = []
        cur_lookup = current_map or {}
        for ex, code in ordered:
            is_existing = (ex, code) in current_keys
            if not is_existing and (ex, code) in unconfirmed:
                raise ServiceError(
                    422,
                    f"{ex}.{code} 未获最新名录或定点查询在市确认（不证明已退市），暂不可新增入池",
                )
            m = meta.get((ex, code))
            if m is None and is_existing:
                m = cur_lookup.get((ex, code))
            if m is None:
                raise ServiceError(422, f"{ex}.{code} 未在证券目录中找到，无法添加")
            if kind == "stock" and m["asset_type"] != "stock":
                raise ServiceError(422, f"{code} 是 {m['asset_type']}，不能加入股票池")
            if kind == "etf" and m["asset_type"] not in ("etf", "lof"):
                raise ServiceError(
                    422, f"{code} 类型 {m['asset_type']} 不能加入 ETF 池"
                )
            if not is_existing:
                if m["status"] == "delisted":
                    raise ServiceError(
                        422, f"{code}（{m['name']}）已退市，不能新增为有效成员"
                    )
                if m["status"] == "unverified" or not has_independent_evidence(
                    m["asset_type"], m["status"], m.get("source_evidence")
                ):
                    raise ServiceError(
                        422, f"{ex}.{code} 缺少权威名录或在市证据，暂不可新增入池"
                    )
            members.append(
                {
                    "exchange": ex,
                    "code": code,
                    "asset_type": m["asset_type"],
                    "name": m["name"],
                    "status": m["status"],
                }
            )
        return members

    def set_members(
        self,
        user_id: int,
        pool_id: int,
        keys: list[tuple[str, str]],
        expected_version: int,
    ) -> dict:
        """全量有序替换；校验归属/类型/状态/去重/上限；版本冲突 409。"""
        with SessionLocal() as db:
            row = db.get(LivermorePool, pool_id)
            if row is None or row.user_id != user_id or row.archived_at is not None:
                raise ServiceError(404, "池不存在或已归档")
            if row.version != expected_version:
                raise ServiceError(
                    409, f"池版本冲突：当前版本 {row.version}，请刷新后合并修改"
                )
            pool_kind = row.kind
            pool_mode = row.mode
            pool_enabled = row.enabled
            current_map = {(m["exchange"], m["code"]): dict(m) for m in row.members}
            current_keys = set(current_map.keys())
        if pool_mode == "task" and pool_enabled and len(keys) == 0:
            raise ServiceError(422, "启用中的定时任务至少需保留 1 个有效成员")
        members = self._resolve_and_validate_members(
            pool_kind, keys, current_keys, current_map
        )
        if pool_mode == "task" and pool_enabled and len(members) == 0:
            raise ServiceError(422, "启用中的定时任务至少需保留 1 个有效成员")
        with SessionLocal() as db:
            locked = db.execute(
                select(LivermorePool)
                .where(
                    LivermorePool.id == pool_id,
                    LivermorePool.user_id == user_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if locked is None or locked.archived_at is not None:
                raise ServiceError(404, "池不存在或已归档")
            if locked.version != expected_version:
                raise ServiceError(
                    409, f"池版本冲突：当前版本 {locked.version}，请刷新后合并修改"
                )
            if locked.mode == "task" and locked.enabled and len(members) == 0:
                raise ServiceError(422, "启用中的定时任务至少需保留 1 个有效成员")
            locked.members = members
            locked.version = expected_version + 1
            locked.updated_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(locked)
            return self._pool_dict(locked)

    # ---------------- 导入 ----------------

    def _resolve_import_target(
        self, user_id: int, kind: str, target: str
    ) -> tuple[LivermorePool, str, str]:
        target = (target or "work").strip()
        if target.startswith("task:"):
            try:
                pool_id = int(target.split(":", 1)[1])
            except ValueError:
                raise ServiceError(422, "无效的目标任务标识")
            with SessionLocal() as db:
                row = db.get(LivermorePool, pool_id)
                if (
                    row is None
                    or row.user_id != user_id
                    or row.mode != "task"
                    or row.archived_at is not None
                ):
                    raise ServiceError(404, "任务不存在或已归档")
                if row.kind != kind:
                    raise ServiceError(422, "导入类型与任务类型不一致")
                return row, f"task:{row.id}", "该任务已有该成员"
        if target not in ("work", f"work:{kind}"):
            raise ServiceError(422, "无效的导入目标池")
        pool = self.ensure_work_pool(user_id, kind)
        return pool, f"work:{kind}", "工作池已有该成员"

    def preview_import(
        self,
        session: dict,
        kind: str,
        raw: bytes,
        *,
        target: str = "work",
        full: bool = False,
    ) -> dict:
        user_id = int(session["user_id"])
        if len(raw) > L.MAX_FILE_BYTES:
            raise ServiceError(413, f"文件超过 1 MiB 上限（{len(raw)} 字节）")
        text = decode_text(raw)
        if text is None:
            raise ServiceError(
                422, "文件编码无法识别，请使用 UTF-8 或 GB18030/GBK 保存"
            )
        parsed = parse_items(text, kind, L.MAX_IMPORT_ITEMS)
        if parsed["truncated"]:
            raise ServiceError(422, f"非注释输入项超过 {L.MAX_IMPORT_ITEMS} 个上限")
        if not parsed["items"]:
            raise ServiceError(422, "文件中没有可解析的输入项")
        pool, target_norm, in_pool_reason = self._resolve_import_target(
            user_id, kind, target
        )
        pool_keys = {(m["exchange"], m["code"]) for m in pool.members}
        info = self.catalog.latest_version(kind)
        catalog_version = info["version"] if info else 0
        stale = self.catalog.is_stale(kind)

        keys = []
        for it in parsed["items"]:
            if it["format_ok"]:
                # 目录身份以 (exchange,code) 为准；两所都查以识别交易所后缀不符
                keys.append(("SHSE", it["code"]))
                keys.append(("SZSE", it["code"]))
        meta = self.catalog.get_members(list(set(keys)))
        need_spot: list[tuple[str, str]] = []
        for it in parsed["items"]:
            if not it["format_ok"]:
                continue
            found = meta.get(("SHSE", it["code"])) or meta.get(("SZSE", it["code"]))
            if found is None:
                ex = resolve_exchange(kind, it["hint"], it["code"])
                it["exchange"] = ex
                if ex and (ex, it["code"]) not in need_spot:
                    need_spot.append((ex, it["code"]))
            else:
                it["exchange"] = found["exchange"]
                fk = (found["exchange"], it["code"])
                if (
                    fk not in pool_keys
                    and fk not in need_spot
                    and (
                        stale
                        or found.get("status") == "unverified"
                        or not has_independent_evidence(
                            found["asset_type"],
                            found["status"],
                            found.get("source_evidence"),
                        )
                    )
                ):
                    need_spot.append(fk)
        sv = (
            self.catalog.spot_verify(need_spot, reverify_cached=True)
            if need_spot
            else {"resolved": {}, "gm_unavailable": set(), "unconfirmed": set()}
        )
        meta.update(sv["resolved"])
        gm_unavailable: set[tuple[str, str]] = sv["gm_unavailable"]
        unconfirmed: set[tuple[str, str]] = sv.get("unconfirmed", set())

        seen: set[tuple[str, str]] = set()
        groups: dict[str, list] = {
            g: []
            for g in (
                "addable",
                "in_pool",
                "dup_in_file",
                "format_error",
                "unverified",
                "not_found",
                "type_mismatch",
                "delisted",
            )
        }
        for it in parsed["items"]:
            entry = {"raw": it["raw"], "line": it["line"]}
            if not it["format_ok"]:
                entry["reason"] = "无法识别的代码写法"
                groups["format_error"].append(entry)
                continue
            ex, code = it.get("exchange"), it["code"]
            if ex and (ex, code) in gm_unavailable:
                entry["reason"] = "证券核验服务暂不可用，无法确认身份与状态（非未找到）"
                groups["unverified"].append(entry)
                continue
            m = meta.get((ex, code)) if ex else None
            if m is None and ex:
                m = meta.get(("SHSE", code)) or meta.get(("SZSE", code))
            if it["hint"] and m and it["hint"] != m["exchange"]:
                entry["reason"] = (
                    f"交易所不符：标注 {it['hint']}，目录为 {m['exchange']}"
                )
                groups["type_mismatch"].append(entry)
                continue
            if ex is None:
                entry["reason"] = "代码段不属于沪深目标市场"
                groups["type_mismatch"].append(entry)
                continue
            if (ex, code) in unconfirmed and (ex, code) not in pool_keys:
                if m:
                    entry.update(
                        {
                            "exchange": m["exchange"],
                            "code": code,
                            "name": m["name"],
                            "asset_type": m["asset_type"],
                        }
                    )
                entry["reason"] = (
                    "目录已陈旧或缺少权威在市证据，定点查询未返回确认信息（不证明已退市），暂不可新增"
                )
                groups["unverified"].append(entry)
                continue
            if m is None:
                entry["reason"] = "证券目录与定点核验均未找到"
                groups["not_found"].append(entry)
                continue
            ex = m["exchange"]
            entry.update(
                {
                    "exchange": ex,
                    "code": code,
                    "name": m["name"],
                    "asset_type": m["asset_type"],
                }
            )
            if kind == "stock" and m["asset_type"] != "stock":
                entry["reason"] = f"类型为 {m['asset_type']}，不能加入股票池"
                groups["type_mismatch"].append(entry)
                continue
            if kind == "etf" and m["asset_type"] not in ("etf", "lof"):
                entry["reason"] = f"类型为 {m['asset_type']}，不能加入 ETF 池"
                groups["type_mismatch"].append(entry)
                continue
            if m["status"] == "delisted":
                entry["reason"] = f"已退市（{m.get('delisted_date') or '目录标记'}）"
                groups["delisted"].append(entry)
                continue
            key = (ex, code)
            if key in pool_keys:
                entry["reason"] = in_pool_reason
                groups["in_pool"].append(entry)
                continue
            if m["status"] == "unverified" or not has_independent_evidence(
                m["asset_type"], m["status"], m.get("source_evidence")
            ):
                entry["reason"] = "缺少权威类型或在市证据，暂不可新增"
                groups["unverified"].append(entry)
                continue
            if key in seen:
                entry["reason"] = "文件内重复"
                groups["dup_in_file"].append(entry)
                continue
            seen.add(key)
            groups["addable"].append(entry)

        preview_id = secrets.token_urlsafe(16)
        file_hash = hashlib.sha256(raw).hexdigest()
        payload = {
            "user_id": user_id,
            "session_key": session["_token_key"],
            "kind": kind,
            "target": target_norm,
            "file_hash": file_hash,
            "catalog_version": catalog_version,
            "groups": groups,
            "created_at": time.time(),
        }
        c = get_client()
        if c is None:
            raise ServiceError(503, "预览服务暂不可用（Redis），请稍后重试")
        try:
            c.set(
                PREVIEW_PREFIX + preview_id,
                json.dumps(payload, ensure_ascii=False),
                ex=L.PREVIEW_TTL,
            )
        except Exception:
            raise ServiceError(503, "预览服务暂不可用（Redis），请稍后重试")
        shown: dict[str, list] = {}
        truncated: dict[str, bool] = {}
        for g, v in groups.items():
            # 可添加项在不超过逐行勾选上限时完整回传（要能逐行选择）；其余分组与超大可添加项只回传前 N 行
            cap = (
                None
                if (g == "addable" and len(v) <= L.PREVIEW_ROW_SELECT_MAX) or full
                else L.PREVIEW_DISPLAY_CAP
            )
            if cap is not None and len(v) > cap:
                shown[g] = v[:cap]
                truncated[g] = True
            else:
                shown[g] = v
        return {
            "preview_id": preview_id,
            "kind": kind,
            "target": target_norm,
            "file_hash": file_hash,
            "catalog_version": catalog_version,
            "groups": shown,
            "counts": {g: len(v) for g, v in groups.items()},
            "truncated": truncated,
            "select_all_only": len(groups["addable"]) > L.PREVIEW_ROW_SELECT_MAX and not full,
            "expires_in": L.PREVIEW_TTL,
        }

    def confirm_import(
        self,
        session: dict,
        preview_id: str,
        selected: list[dict],
        target: str,
        expected_version: int,
        select_all: bool = False,
    ) -> dict:
        user_id = int(session["user_id"])
        c = get_client()
        if c is None:
            raise ServiceError(503, "预览服务暂不可用（Redis），请重新预览")
        try:
            raw = c.get(PREVIEW_PREFIX + preview_id)
        except Exception:
            raw = None
        if not raw:
            raise ServiceError(422, "预览已过期或不存在，请重新上传预览")
        payload = json.loads(raw)
        if (
            payload["session_key"] != session["_token_key"]
            or payload.get("user_id") != user_id
        ):
            raise ServiceError(403, "该预览不属于当前会话")
        kind = payload["kind"]
        pool, target_norm, _ = self._resolve_import_target(user_id, kind, target)
        if payload.get("target") and payload["target"] != target_norm:
            raise ServiceError(
                422, "导入预览的目标池与确认目标不一致，请针对目标池重新预览"
            )
        addable = {(e["exchange"], e["code"]): e for e in payload["groups"]["addable"]}
        keys: list[tuple[str, str]] = []
        if select_all:
            # 全部可添加项：服务端按预览中保存的完整分组取，不依赖浏览器回传
            keys = list(addable.keys())
        for s in selected:
            key = (s.get("exchange"), s.get("code"))
            if key not in addable:
                raise ServiceError(422, f"{key} 不在预览可添加项中，请重新预览")
            if key not in keys:
                keys.append(key)
        pool_id = pool.id
        with SessionLocal() as db:
            row = db.get(LivermorePool, pool_id)
            if row is None or row.user_id != user_id or row.archived_at is not None:
                raise ServiceError(404, "池不存在或已归档")
            current = [(m["exchange"], m["code"]) for m in row.members]
            merged = current + [k for k in keys if k not in set(current)]
        result = self.set_members(user_id, pool_id, merged, expected_version)
        try:
            c.delete(PREVIEW_PREFIX + preview_id)
        except Exception:
            pass
        return result

    # ---------------- 运行 ----------------

    def resolve_pool(self, user_id: int, pool_ref: str) -> LivermorePool:
        if pool_ref.startswith("task:"):
            try:
                pool_id = int(pool_ref.split(":", 1)[1])
            except ValueError:
                raise ServiceError(422, "无效的任务标识")
            with SessionLocal() as db:
                row = db.get(LivermorePool, pool_id)
                if (
                    row is None
                    or row.user_id != user_id
                    or row.mode != "task"
                    or row.archived_at is not None
                ):
                    raise ServiceError(404, "任务不存在或已归档")
                return row
        kind = pool_ref.split(":", 1)[1] if ":" in pool_ref else pool_ref
        if kind not in ("stock", "etf"):
            raise ServiceError(422, "池类型必须是 stock 或 etf")
        return self.ensure_work_pool(user_id, kind)

    @staticmethod
    def _find_run_by_request_key(
        db, request_key: str, *, user_id: int
    ) -> LivermoreRun | None:
        direct = db.execute(
            select(LivermoreRun).where(
                LivermoreRun.user_id == user_id,
                LivermoreRun.request_key == request_key,
            )
        ).scalar_one_or_none()
        if direct is not None:
            return direct
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            return db.execute(
                select(LivermoreRun)
                .where(
                    LivermoreRun.user_id == user_id,
                    text(
                        "COALESCE(livermore_runs.params_snapshot->'_accepted_request_keys', '[]'::jsonb) "
                        "@> jsonb_build_array(CAST(:rk AS text))"
                    ).bindparams(rk=request_key),
                )
                .order_by(LivermoreRun.id.desc())
                .limit(1)
            ).scalar_one_or_none()
        for row in db.execute(
            select(LivermoreRun)
            .where(LivermoreRun.user_id == user_id)
            .order_by(LivermoreRun.id.desc())
        ).scalars():
            keys = (row.params_snapshot or {}).get("_accepted_request_keys") or []
            if request_key in keys:
                return row
        return None

    @staticmethod
    def _record_accepted_request_key(db, run_id: int, request_key: str) -> LivermoreRun:
        target = db.execute(
            select(LivermoreRun).where(LivermoreRun.id == run_id).with_for_update()
        ).scalar_one()
        ps = dict(target.params_snapshot or {})
        accepted = list(ps.get("_accepted_request_keys") or [])
        if target.request_key and target.request_key not in accepted:
            accepted.append(target.request_key)
        if request_key not in accepted:
            accepted.append(request_key)
            ps["_accepted_request_keys"] = accepted
            target.params_snapshot = ps
            db.commit()
            db.refresh(target)
        return target

    def data_day_preview(self) -> dict:
        """现在发起时将使用的数据日（与 create_run 同一算法），供页面在发起前展示。"""
        now = now_bj()
        cal = self.calendar.get_for_run(now)
        d = last_closed_trading_day(now, cal) if cal else None
        today = now.date().isoformat()
        is_trading_today = bool(cal) and today in cal
        return {
            "now": now.isoformat(),
            "d_date": d,
            "is_trading_day": is_trading_today,
            "before_cutoff": is_trading_today
            and now.strftime("%H:%M") < L.DATA_DAY_CUTOFF,
            "data_day_cutoff": L.DATA_DAY_CUTOFF,
            "fixed_run_time": L.FIXED_RUN_TIME,
        }

    def create_run(
        self,
        user_id: int,
        pool_ref: str,
        request_key: str,
        *,
        origin: str = "manual",
        slot: dict | None = None,
    ) -> tuple[dict, bool]:
        effective_key = f"u:{user_id}:{request_key}" if origin == "manual" else request_key
        # 幂等优先（补核 3 + R2-06）：按当前 user_id 隔离重放已承诺的请求键，杜绝跨用户探测与碰撞
        with SessionLocal() as db:
            existing_early = self._find_run_by_request_key(
                db, effective_key, user_id=user_id
            )
            if existing_early is not None:
                return self._enrich_run_dict(db, existing_early), True

        pool = self.resolve_pool(user_id, pool_ref)
        if not pool.members:
            raise ServiceError(422, "空池不能发起筛选，请先添加成员")
        if len(pool.members) > L.MAX_POOL_MEMBERS:
            raise ServiceError(422, "池成员超过上限")
        now = now_bj()
        r_date = now.date()
        cal = self.calendar.get_for_run(now)
        if not cal:
            raise ServiceError(
                503, "交易日历暂不可用或覆盖区间不完整，无法确定目标交易日，请稍后重试"
            )
        d_date_str = last_closed_trading_day(now, cal)
        if not d_date_str:
            raise ServiceError(503, "交易日历无已收盘交易日，请稍后重试")
        d_date = date.fromisoformat(d_date_str)
        rule_version = rule_version_for(pool.kind)
        rv = self.catalog.latest_version(pool.kind)
        catalog_version = rv["version"] if rv else 0

        keys = [(m["exchange"], m["code"]) for m in pool.members]
        meta = self.catalog.get_members(keys)

        with SessionLocal() as db:
            _lock_caps(db)
            existing = self._find_run_by_request_key(db, effective_key, user_id=user_id)
            if existing is not None:
                return self._enrich_run_dict(db, existing), True
            pool_cur = db.get(LivermorePool, pool.id)
            if (
                pool_cur is None
                or pool_cur.user_id != user_id
                or pool_cur.archived_at is not None
            ):
                raise ServiceError(404, "池不存在或已归档")
            if not pool_cur.members:
                raise ServiceError(422, "空池不能发起筛选，请先添加成员")
            dup = db.execute(
                select(LivermoreRun)
                .where(
                    LivermoreRun.user_id == user_id,
                    LivermoreRun.pool_id == pool_cur.id,
                    LivermoreRun.pool_version == pool_cur.version,
                    LivermoreRun.r_date == r_date,
                    LivermoreRun.d_date == d_date,
                    LivermoreRun.rule_version == rule_version,
                    LivermoreRun.status.in_(["queued", "running"]),
                    ~cast(LivermoreRun.params_snapshot, JSONB).has_key("rerun_of"),
                )
                .order_by(LivermoreRun.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if dup is not None:
                dup = self._record_accepted_request_key(db, dup.id, effective_key)
                return self._enrich_run_dict(db, dup), True
            recent = db.execute(
                select(LivermoreRun)
                .where(
                    LivermoreRun.user_id == user_id,
                    LivermoreRun.pool_id == pool_cur.id,
                    LivermoreRun.pool_version == pool_cur.version,
                    LivermoreRun.r_date == r_date,
                    LivermoreRun.d_date == d_date,
                    LivermoreRun.rule_version == rule_version,
                    LivermoreRun.finished_at
                    >= now.astimezone(timezone.utc)
                    - timedelta(seconds=L.MANUAL_DEDUP_SECONDS),
                    ~cast(LivermoreRun.params_snapshot, JSONB).has_key("rerun_of"),
                )
                .order_by(LivermoreRun.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if recent is not None and origin == "manual":
                recent = self._record_accepted_request_key(db, recent.id, effective_key)
                return self._enrich_run_dict(db, recent), True
            if origin == "manual":
                reject = quota_mod.check_can_submit(db, user_id)
                if reject:
                    raise ServiceError(403, reject)
                queued = (
                    db.execute(
                        select(func.count())
                        .select_from(LivermoreRun)
                        .where(
                            LivermoreRun.user_id == user_id,
                            LivermoreRun.origin == "manual",
                            LivermoreRun.status == "queued",
                        )
                    ).scalar()
                    or 0
                )
                if queued >= L.MANUAL_QUEUE_MAX:
                    raise ServiceError(
                        429, f"手动排队已达 {L.MANUAL_QUEUE_MAX} 条上限，请稍后再试"
                    )

            snapshot = []
            for m in pool_cur.members:
                info = meta.get((m["exchange"], m["code"]))
                snapshot.append(
                    {
                        "exchange": m["exchange"],
                        "code": m["code"],
                        "asset_type": info["asset_type"] if info else m["asset_type"],
                        "name": info["name"] if info else m.get("name") or m["code"],
                        "status": info["status"]
                        if info
                        else m.get("status", "unknown"),
                    }
                )
            params_snap = {
                **params_for(pool_cur.kind),
                "kind": pool_cur.kind,
                "pool_name": pool_cur.name,
                "pool_mode": pool_cur.mode,
                "_accepted_request_keys": [effective_key],
            }
            run = LivermoreRun(
                user_id=user_id,
                pool_id=pool_cur.id,
                origin=origin,
                pool_version=pool_cur.version,
                members_snapshot=snapshot,
                params_snapshot=params_snap,
                catalog_version=catalog_version,
                rule_version=rule_version,
                r_date=r_date,
                d_date=d_date,
                request_key=effective_key,
                status="queued",
                total_count=len(snapshot),
                slot_key=slot["slot_key"] if slot else None,
                attempt_no=slot["attempt_no"] if slot else 1,
                slot_first_at=slot["slot_first_at"] if slot else None,
            )
            try:
                db.add(run)
                db.commit()
            except IntegrityError:
                db.rollback()
                existing = self._find_run_by_request_key(
                    db, effective_key, user_id=user_id
                )
                if existing is not None:
                    return self._enrich_run_dict(db, existing), True
                raise
            db.refresh(run)
            return self._enrich_run_dict(db, run), False

    @staticmethod
    def _run_dict(run: LivermoreRun) -> dict:
        ps = run.params_snapshot or {}
        return {
            "id": run.id,
            "pool_id": run.pool_id,
            "origin": run.origin,
            "pool_version": run.pool_version,
            "rule_version": run.rule_version,
            "catalog_version": run.catalog_version,
            "r_date": run.r_date.isoformat(),
            "d_date": run.d_date.isoformat(),
            "status": run.status,
            "progress_done": run.progress_done,
            "total_count": run.total_count,
            "matched_count": run.matched_count,
            "unmatched_count": run.unmatched_count,
            "unavailable_count": run.unavailable_count,
            "business_reason": run.business_reason,
            "error_category": run.error_category,
            "attempt_no": run.attempt_no,
            "slot_key": run.slot_key,
            "cancel_requested": run.cancel_requested,
            "created_at": run.created_at.astimezone(BJ_TZ).isoformat(),
            "started_at": run.started_at.astimezone(BJ_TZ).isoformat()
            if run.started_at
            else None,
            "finished_at": run.finished_at.astimezone(BJ_TZ).isoformat()
            if run.finished_at
            else None,
            "kind": ps.get("kind"),
            "pool_name": ps.get("pool_name"),
            "rerun_of": ps.get("rerun_of"),
        }

    @classmethod
    def _enrich_run_dict(cls, db, run: LivermoreRun) -> dict:
        d = cls._run_dict(run)
        ps = run.params_snapshot or {}
        if "kind" not in ps or d["kind"] is None:
            pool = db.get(LivermorePool, run.pool_id) if run.pool_id else None
            if pool is not None:
                d["kind"] = d["kind"] or pool.kind
                if "pool_name" not in ps:
                    d["pool_name"] = pool.name
        return d

    def get_run(self, user_id: int, run_id: int) -> dict:
        with SessionLocal() as db:
            run = db.get(LivermoreRun, run_id)
            if run is None or run.user_id != user_id:
                raise ServiceError(404, "运行不存在")
            d = self._enrich_run_dict(db, run)
            d["members_snapshot"] = run.members_snapshot
            d["params_snapshot"] = {
                k: v
                for k, v in (run.params_snapshot or {}).items()
                if not k.startswith("_")
            }
            return d

    def list_runs(
        self,
        user_id: int,
        *,
        kind: str = "",
        pool_id: int | None = None,
        status: str = "",
        d_from: str = "",
        d_to: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        try:
            df_val = date.fromisoformat(d_from) if d_from else None
            dt_val = date.fromisoformat(d_to) if d_to else None
        except ValueError:
            raise ServiceError(422, "日期格式须为 YYYY-MM-DD")
        with SessionLocal() as db:
            stmt = select(LivermoreRun).where(LivermoreRun.user_id == user_id)
            if pool_id:
                stmt = stmt.where(LivermoreRun.pool_id == pool_id)
            if kind:
                stmt = stmt.where(
                    LivermoreRun.pool_id.in_(
                        select(LivermorePool.id).where(
                            LivermorePool.user_id == user_id,
                            LivermorePool.kind == kind,
                        )
                    )
                )
            if status:
                stmt = stmt.where(LivermoreRun.status == status)
            if df_val is not None:
                stmt = stmt.where(LivermoreRun.d_date >= df_val)
            if dt_val is not None:
                stmt = stmt.where(LivermoreRun.d_date <= dt_val)
            total = (
                db.execute(select(func.count()).select_from(stmt.subquery())).scalar()
                or 0
            )
            rows = (
                db.execute(
                    stmt.order_by(LivermoreRun.id.desc())
                    .offset((max(page, 1) - 1) * page_size)
                    .limit(page_size)
                )
                .scalars()
                .all()
            )
            items = [self._enrich_run_dict(db, r) for r in rows]
            ids = [r.id for r in rows]
            top: dict[int, list[dict]] = {i: [] for i in ids}
            if ids:
                rk = (
                    func.row_number()
                    .over(
                        partition_by=LivermoreResult.run_id,
                        order_by=(
                            LivermoreResult.score.desc().nulls_last(),
                            LivermoreResult.pool_order,
                        ),
                    )
                    .label("rk")
                )
                sub = (
                    select(
                        LivermoreResult.run_id,
                        LivermoreResult.code,
                        LivermoreResult.name,
                        LivermoreResult.score,
                        rk,
                    )
                    .where(
                        LivermoreResult.run_id.in_(ids),
                        LivermoreResult.outcome == "matched",
                    )
                    .subquery()
                )
                for rid, code, nm, sc, _rk in db.execute(
                    select(sub.c.run_id, sub.c.code, sub.c.name, sub.c.score, sub.c.rk)
                    .where(sub.c.rk <= 3)
                    .order_by(sub.c.run_id, sub.c.rk)
                ).all():
                    top[rid].append({"code": code, "name": nm, "score": sc})
            for it in items:
                it["top_matched"] = top.get(it["id"], [])
            return {"total": total, "page": page, "items": items}

    def run_results(
        self,
        user_id: int,
        run_id: int,
        *,
        outcome: str = "",
        reason: str = "",
        rule_id: str = "",
        failed_rule: str = "",
        max_fail: int | None = None,
        sort: str = "",
        order: str = "asc",
        page: int = 1,
        page_size: int = 50,
    ) -> dict:
        sort_cols = {
            "code": LivermoreResult.code,
            "score": LivermoreResult.score,
            "fail_count": LivermoreResult.fail_count,
            "ema20_dev": LivermoreResult.metrics["ema20_dev_pct"].as_float(),
            "key_dist": LivermoreResult.metrics["key_dist_pct"].as_float(),
            "rr": LivermoreResult.metrics["rr"].as_float(),
        }
        if sort and sort not in sort_cols:
            raise ServiceError(422, "不支持的排序列")
        with SessionLocal() as db:
            run = db.get(LivermoreRun, run_id)
            if run is None or run.user_id != user_id:
                raise ServiceError(404, "运行不存在")
            base_stmt = select(LivermoreResult).where(LivermoreResult.run_id == run_id)
            if outcome:
                base_stmt = base_stmt.where(LivermoreResult.outcome == outcome)
            if max_fail is not None:
                base_stmt = base_stmt.where(
                    LivermoreResult.fail_count.is_not(None),
                    LivermoreResult.fail_count <= max_fail,
                )
            f_rule = failed_rule.strip() if failed_rule else ""
            if f_rule and db.bind is not None and db.bind.dialect.name == "postgresql":
                # 该项规则不通过（不论是否首个）：直接按持久条件明细匹配
                base_stmt = base_stmt.where(
                    cast(LivermoreResult.conditions, JSONB).contains(
                        [{"rule_id": f_rule, "status": "fail"}]
                    )
                )
            facet_rows = db.execute(
                select(
                    LivermoreResult.primary_rule_id,
                    LivermoreResult.primary_reason,
                    func.count(),
                )
                .where(LivermoreResult.run_id == run_id)
                .where(LivermoreResult.outcome == outcome if outcome else text("true"))
                .group_by(
                    LivermoreResult.primary_rule_id, LivermoreResult.primary_reason
                )
                .order_by(func.count().desc())
            ).all()
            reason_facets = [
                {"rule_id": rid, "reason": pr, "count": int(cnt)}
                for rid, pr, cnt in facet_rows
                if pr or rid
            ]
            stmt = base_stmt
            if rule_id and rule_id.strip():
                stmt = stmt.where(LivermoreResult.primary_rule_id == rule_id.strip())
            if reason and reason.strip():
                rq = reason.strip()
                stmt = stmt.where(
                    or_(
                        LivermoreResult.primary_reason.ilike(f"%{rq}%"),
                        LivermoreResult.primary_rule_id == rq,
                    )
                )
            if f_rule and (db.bind is None or db.bind.dialect.name != "postgresql"):
                if outcome == "matched":
                    stmt = stmt.order_by(
                        LivermoreResult.score.desc().nulls_last(),
                        LivermoreResult.pool_order,
                    )
                else:
                    stmt = stmt.order_by(LivermoreResult.pool_order)
                all_rows = [
                    r
                    for r in db.execute(stmt).scalars().all()
                    if any(
                        c.get("rule_id") == f_rule and c.get("status") == "fail"
                        for c in (r.conditions or [])
                    )
                ]
                total = len(all_rows)
                start_idx = (max(page, 1) - 1) * page_size
                rows = all_rows[start_idx : start_idx + page_size]
            else:
                total = (
                    db.execute(
                        select(func.count()).select_from(stmt.subquery())
                    ).scalar()
                    or 0
                )
                if sort:
                    col = sort_cols[sort]
                    ordered = col.desc() if order == "desc" else col.asc()
                    stmt = stmt.order_by(ordered.nulls_last(), LivermoreResult.pool_order)
                elif outcome == "matched":
                    stmt = stmt.order_by(
                        LivermoreResult.score.desc().nulls_last(),
                        LivermoreResult.pool_order,
                    )
                else:
                    stmt = stmt.order_by(LivermoreResult.pool_order)
                rows = (
                    db.execute(
                        stmt.offset((max(page, 1) - 1) * page_size).limit(page_size)
                    )
                    .scalars()
                    .all()
                )
            return {
                "total": total,
                "page": page,
                "page_size": page_size,
                "run_status": run.status,
                "reason_facets": reason_facets,
                "items": [self._result_dict(r) for r in rows],
            }

    def run_diagnosis(self, user_id: int, run_id: int) -> dict:
        """未通过根因汇总（plan §3.4）：全部来自持久结果，与主要原因、抽屉、导出同源。

        funnel：按原脚本裁决顺序，first_fail=首个卡住的只数（合计=未命中数），
        any_fail=该项不通过总数（不论顺序），remaining=依次通过到该项之后仍剩余的只数。
        unavailable：暂无法判断按原因类别计数。
        """
        with SessionLocal() as db:
            run = db.get(LivermoreRun, run_id)
            if run is None or run.user_id != user_id:
                raise ServiceError(404, "运行不存在")
            kind = (run.params_snapshot or {}).get("kind") or (
                "etf" if run.rule_version == ETF_RULE_VERSION else "stock"
            )
            rows = db.execute(
                select(
                    LivermoreResult.outcome,
                    LivermoreResult.primary_rule_id,
                    LivermoreResult.primary_reason,
                    LivermoreResult.conditions,
                ).where(LivermoreResult.run_id == run_id)
            ).all()
        order = RULE_ORDER[kind]
        labels: dict[str, str] = {}
        first_fail: dict[str, int] = {}
        any_fail: dict[str, int] = {}
        evaluated = 0
        unavailable: dict[tuple[str, str], int] = {}
        recoverable = 0
        for oc, rid, reason, conds in rows:
            if oc == "unavailable" and is_recoverable(rid, reason):
                recoverable += 1
            for c in conds or []:
                cid = c.get("rule_id")
                if cid and cid not in labels and c.get("label"):
                    labels[cid] = c["label"]
            if oc == "unavailable":
                cat = UNAVAILABLE_CN.get(rid or "", None)
                if rid == "data_fetch":
                    cat = (reason or "取数失败").split("（")[0]
                elif cat is None:
                    cat = (reason or "暂无法判断").split("（")[0]
                k = (rid or "", cat)
                unavailable[k] = unavailable.get(k, 0) + 1
                continue
            evaluated += 1
            if oc == "unmatched" and rid:
                first_fail[rid] = first_fail.get(rid, 0) + 1
            seen: set[str] = set()
            for c in conds or []:
                cid = c.get("rule_id")
                if c.get("status") == "fail" and cid and cid not in seen:
                    seen.add(cid)
                    any_fail[cid] = any_fail.get(cid, 0) + 1
        funnel = []
        remaining = evaluated
        for rid in order:
            ff = first_fail.get(rid, 0)
            af = any_fail.get(rid, 0)
            if rid in DATA_GATE_RULES and ff == 0 and af == 0:
                continue
            remaining -= ff
            funnel.append(
                {
                    "rule_id": rid,
                    "label": labels.get(rid) or RULE_LABEL_FALLBACK.get(rid, rid),
                    "first_fail": ff,
                    "any_fail": af,
                    "remaining": remaining,
                }
            )
        # 未在顺序表中的规则（规则版本变化时保底，不丢计数）
        for rid in sorted(set(first_fail) - set(order)):
            remaining -= first_fail[rid]
            funnel.append(
                {
                    "rule_id": rid,
                    "label": labels.get(rid, rid),
                    "first_fail": first_fail[rid],
                    "any_fail": any_fail.get(rid, 0),
                    "remaining": remaining,
                }
            )
        return {
            "run_id": run_id,
            "kind": kind,
            "evaluated": evaluated,
            "matched": sum(1 for r in rows if r[0] == "matched"),
            "unmatched": sum(1 for r in rows if r[0] == "unmatched"),
            "recoverable_count": recoverable,
            "funnel": funnel,
            "unavailable": [
                {"rule_id": k[0], "label": k[1], "count": v}
                for k, v in sorted(unavailable.items(), key=lambda kv: -kv[1])
            ],
        }

    @staticmethod
    def _result_dict(r: LivermoreResult) -> dict:
        return {
            "exchange": r.exchange,
            "code": r.code,
            "pool_order": r.pool_order,
            "name": r.name,
            "asset_type": r.asset_type,
            "outcome": r.outcome,
            "primary_reason": r.primary_reason,
            "primary_rule_id": r.primary_rule_id,
            "conditions": r.conditions,
            "metrics": r.metrics,
            "reference_plan": r.reference_plan,
            "score": r.score,
            "data_asof": r.data_asof.isoformat() if r.data_asof else None,
            "weekly_asof": r.weekly_asof.isoformat() if r.weekly_asof else None,
            "weekly_partial": r.weekly_partial,
            "source": r.source,
            "input_hash": r.input_hash,
            "fail_count": r.fail_count,
        }

    def result_chart(self, user_id: int, run_id: int, exchange: str, code: str) -> dict:
        """抽屉按需读取走势；无走势（旧报告或不在保存范围）明确返回 available=False，不用现网行情补画。"""
        with SessionLocal() as db:
            run = db.get(LivermoreRun, run_id)
            if run is None or run.user_id != user_id:
                raise ServiceError(404, "运行不存在")
            row = db.execute(
                select(LivermoreResult)
                .options(undefer(LivermoreResult.chart_body))
                .where(
                    LivermoreResult.run_id == run_id,
                    LivermoreResult.exchange == exchange,
                    LivermoreResult.code == code,
                )
            ).scalar_one_or_none()
            if row is None:
                raise ServiceError(404, "结果不存在")
            ch = chart_mod.decode_chart(row.chart_body)
            if ch is None:
                return {"available": False, "reason": "该报告生成时未保存走势，或该证券不在走势保存范围（仅命中与仅差 1–2 项）"}
            return {"available": True, "chart": ch}

    def export_csv(self, user_id: int, run_id: int) -> bytes:
        with SessionLocal() as db:
            run = db.get(LivermoreRun, run_id)
            if run is None or run.user_id != user_id:
                raise ServiceError(404, "运行不存在")
            rows = (
                db.execute(
                    select(LivermoreResult)
                    .where(LivermoreResult.run_id == run_id)
                    .order_by(LivermoreResult.pool_order)
                )
                .scalars()
                .all()
            )
        etf_kind = run.rule_version == ETF_RULE_VERSION
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(
            [
                "代码",
                "交易所",
                "名称",
                "类型",
                "结果",
                "主要原因",
                "评分",
                "收盘/参考价",
                "EMA20偏离%",
                "缩量比",
                "脚本关键点距离%" if etf_kind else "关键点距离%",
                "脚本止损比率%" if etf_kind else "止损比率%",
                "盈亏比",
                "参考买入",
                "参考止损",
                "第一止盈",
                "第二止盈",
                "数据截至",
                "周线截至",
                "含本周部分周",
                "数据来源",
                "规则版本",
                "输入摘要",
                "未通过规则数",
                "全部未通过规则（规则=实际值/阈值）",
            ]
        )
        for r in rows:
            m = r.metrics or {}
            rp = r.reference_plan or {}
            outcome_cn = {
                "matched": "命中",
                "unmatched": "未命中",
                "unavailable": "暂无法判断",
            }.get(r.outcome, r.outcome)
            w.writerow(
                [
                    _safe_csv(r.code),
                    r.exchange,
                    _safe_csv(r.name),
                    r.asset_type,
                    outcome_cn,
                    _safe_csv(r.primary_reason or ""),
                    r.score if r.score is not None else "",
                    m.get("close", ""),
                    m.get("ema20_dev_pct", ""),
                    m.get("vol_ratio", ""),
                    m.get("key_dist_pct", ""),
                    m.get("stop_pct", ""),
                    m.get("rr", ""),
                    rp.get("entry", ""),
                    rp.get("stop", ""),
                    rp.get("first_tp", ""),
                    rp.get("second_tp", ""),
                    r.data_asof.isoformat() if r.data_asof else "",
                    r.weekly_asof.isoformat() if r.weekly_asof else "",
                    "是" if r.weekly_partial else "否",
                    r.source or "",
                    run.rule_version,
                    r.input_hash or "",
                    r.fail_count if r.fail_count is not None else "",
                    _safe_csv(_fail_expr_text(r.conditions)),
                ]
            )
        return buf.getvalue().encode("utf-8-sig")

    # ---------------- 与上一次对比 / 补取 / 整池添加 ----------------

    def compare_run(self, user_id: int, run_id: int) -> dict:
        """与“同池/任务、数据日更早的最近一次已终结完整运行”对比（plan §3.4 增强 1）。"""
        with SessionLocal() as db:
            run = db.get(LivermoreRun, run_id)
            if run is None or run.user_id != user_id:
                raise ServiceError(404, "运行不存在")
            if (run.params_snapshot or {}).get("rerun_of"):
                return {"baseline": None, "reason": "补取运行只含部分成员，不做对比"}
            if run.status in ("queued", "running"):
                return {"baseline": None, "reason": "运行尚未结束"}
            base = None
            if run.pool_id:
                cands = (
                    db.execute(
                        select(LivermoreRun)
                        .where(
                            LivermoreRun.user_id == user_id,
                            LivermoreRun.pool_id == run.pool_id,
                            LivermoreRun.id != run.id,
                            LivermoreRun.d_date < run.d_date,
                            LivermoreRun.status.in_(["completed", "partial"]),
                            ~cast(LivermoreRun.params_snapshot, JSONB).has_key("rerun_of"),
                        )
                        .order_by(LivermoreRun.d_date.desc(), LivermoreRun.id.desc())
                        .limit(1)
                    )
                    .scalars()
                    .all()
                )
                base = cands[0] if cands else None
            if base is None:
                return {"baseline": None, "reason": "没有数据日更早的同池已完成运行可对比"}
            cur: dict[tuple[str, str], tuple[str, str, float | None]] = {}
            for ex, cd, oc, nm, sc in db.execute(
                select(
                    LivermoreResult.exchange,
                    LivermoreResult.code,
                    LivermoreResult.outcome,
                    LivermoreResult.name,
                    LivermoreResult.score,
                ).where(LivermoreResult.run_id == run.id)
            ).all():
                cur[(ex, cd)] = (oc, nm, sc)
            old = {
                (ex, cd): oc
                for ex, cd, oc in db.execute(
                    select(
                        LivermoreResult.exchange,
                        LivermoreResult.code,
                        LivermoreResult.outcome,
                    ).where(LivermoreResult.run_id == base.id)
                ).all()
            }
        groups: dict[str, list[dict]] = {
            "new_matched": [],
            "dropped": [],
            "kept": [],
        }
        counts = {
            "new_member_matched": 0,
            "baseline_unavailable_matched": 0,
            "dropped_now_unavailable": 0,
            "removed_members": len([k for k in old if k not in cur]),
        }
        for key, (oc, nm, sc) in cur.items():
            prev = old.get(key)
            item = {"exchange": key[0], "code": key[1], "name": nm, "score": sc}
            if oc == "matched":
                if prev is None:
                    counts["new_member_matched"] += 1
                elif prev == "unavailable":
                    counts["baseline_unavailable_matched"] += 1
                elif prev == "unmatched":
                    groups["new_matched"].append(item)
                else:
                    groups["kept"].append(item)
            elif prev == "matched":
                if oc == "unavailable":
                    counts["dropped_now_unavailable"] += 1
                else:
                    groups["dropped"].append(item)
        for g in groups.values():
            g.sort(key=lambda x: (-(x["score"] or 0), x["code"]))
        return {
            "baseline": {
                "run_id": base.id,
                "d_date": base.d_date.isoformat(),
                "matched_count": base.matched_count,
            },
            "counts": {
                "new_matched": len(groups["new_matched"]),
                "dropped": len(groups["dropped"]),
                "kept": len(groups["kept"]),
                **counts,
            },
            "items": {k: v[:200] for k, v in groups.items()},
        }

    def create_rerun(self, user_id: int, run_id: int, request_key: str) -> tuple[dict, bool]:
        """补取暂无法判断项：沿用源运行冻结的成员/参数/R/D，只含可恢复项，新建运行不覆盖原报告。"""
        effective_key = f"u:{user_id}:{request_key}"
        with SessionLocal() as db:
            existing_early = self._find_run_by_request_key(db, effective_key, user_id=user_id)
            if existing_early is not None:
                return self._enrich_run_dict(db, existing_early), True
        with SessionLocal() as db:
            _lock_caps(db)
            src = db.get(LivermoreRun, run_id)
            if src is None or src.user_id != user_id:
                raise ServiceError(404, "运行不存在")
            if src.status in ("queued", "running"):
                raise ServiceError(409, "运行尚未结束，不能补取")
            existing = self._find_run_by_request_key(db, effective_key, user_id=user_id)
            if existing is not None:
                return self._enrich_run_dict(db, existing), True
            active = db.execute(
                select(LivermoreRun)
                .where(
                    LivermoreRun.user_id == user_id,
                    LivermoreRun.status.in_(["queued", "running"]),
                    cast(LivermoreRun.params_snapshot, JSONB)["rerun_of"].astext
                    == str(src.id),
                )
                .order_by(LivermoreRun.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if active is not None:
                active = self._record_accepted_request_key(db, active.id, effective_key)
                return self._enrich_run_dict(db, active), True
            rows = db.execute(
                select(
                    LivermoreResult.exchange,
                    LivermoreResult.code,
                    LivermoreResult.primary_rule_id,
                    LivermoreResult.primary_reason,
                ).where(
                    LivermoreResult.run_id == src.id,
                    LivermoreResult.outcome == "unavailable",
                )
            ).all()
            keep = {(ex, cd) for ex, cd, rid, rsn in rows if is_recoverable(rid, rsn)}
            members = [
                dict(m)
                for m in (src.members_snapshot or [])
                if (m["exchange"], m["code"]) in keep
            ]
            if not members:
                raise ServiceError(422, "没有可补取的暂无法判断项（历史不足、行情数据异常等不属于可恢复项）")
            reject = quota_mod.check_can_submit(db, user_id)
            if reject:
                raise ServiceError(403, reject)
            queued = (
                db.execute(
                    select(func.count())
                    .select_from(LivermoreRun)
                    .where(
                        LivermoreRun.user_id == user_id,
                        LivermoreRun.origin == "manual",
                        LivermoreRun.status == "queued",
                    )
                ).scalar()
                or 0
            )
            if queued >= L.MANUAL_QUEUE_MAX:
                raise ServiceError(429, f"手动排队已达 {L.MANUAL_QUEUE_MAX} 条上限，请稍后再试")
            ps = {
                k: v
                for k, v in json.loads(json.dumps(src.params_snapshot or {})).items()
                if k != "_accepted_request_keys"
            }
            ps["rerun_of"] = src.id
            ps["_accepted_request_keys"] = [effective_key]
            run = LivermoreRun(
                user_id=user_id,
                pool_id=src.pool_id,
                origin="manual",
                pool_version=src.pool_version,
                members_snapshot=members,
                params_snapshot=ps,
                catalog_version=src.catalog_version,
                rule_version=src.rule_version,
                r_date=src.r_date,
                d_date=src.d_date,
                request_key=effective_key,
                status="queued",
                total_count=len(members),
            )
            try:
                db.add(run)
                db.commit()
            except IntegrityError:
                db.rollback()
                existing = self._find_run_by_request_key(db, effective_key, user_id=user_id)
                if existing is not None:
                    return self._enrich_run_dict(db, existing), True
                raise
            db.refresh(run)
            return self._enrich_run_dict(db, run), False

    def add_catalog_filtered(
        self,
        user_id: int,
        kind: str,
        expected_version: int,
        *,
        query: str = "",
        exchange: str = "",
        board: str = "",
        include_lof: bool = False,
        hide_risk: bool = False,
        index_code: str = "",
    ) -> dict:
        """整池添加：服务端按同一筛选条件取目录成员并入工作池（不由浏览器回传几千个代码）。"""
        if self.catalog.is_stale(kind):
            raise ServiceError(
                422, "证券目录已超过 7 天未刷新，暂不支持整批添加；请等待每日 19:00 刷新后重试"
            )
        try:
            keys = self.catalog.search_keys(
                kind,
                query=query,
                exchange=exchange,
                board=board,
                include_lof=include_lof,
                hide_risk=hide_risk,
                index_code=index_code,
            )
        except (RuntimeError, ValueError) as exc:
            raise ServiceError(503, f"指数成分暂不可用，未做任何修改：{exc}")
        if not keys:
            raise ServiceError(422, "当前筛选条件下没有可添加的在市证券")
        pool = self.ensure_work_pool(user_id, kind)
        if pool.version != expected_version:
            raise ServiceError(
                409, f"池版本冲突：当前版本 {pool.version}，请刷新后重试"
            )
        current = [(m["exchange"], m["code"]) for m in pool.members]
        have = set(current)
        new = [k for k in keys if k not in have]
        room = L.MAX_POOL_MEMBERS - len(current)
        if len(new) > room:
            raise ServiceError(
                422,
                f"单池最多 {L.MAX_POOL_MEMBERS} 个成员：当前 {len(current)}，筛选结果新增 {len(new)}，还可添加 {max(room, 0)}",
            )
        if not new:
            raise ServiceError(422, "筛选结果均已在池中")
        result = self.set_members(user_id, pool.id, current + new, expected_version)
        result["added"] = len(new)
        return result

    def cancel_run(self, user_id: int, run_id: int) -> dict:
        with SessionLocal() as db:
            run = db.get(LivermoreRun, run_id)
            if run is None or run.user_id != user_id:
                raise ServiceError(404, "运行不存在")
            if run.status in (
                "completed",
                "partial",
                "failed",
                "cancelled",
                "interrupted",
            ):
                raise ServiceError(422, "运行已结束，无法取消")
            if run.status == "queued":
                run.status = "cancelled"
                run.finished_at = now_bj().astimezone(timezone.utc)
                run.business_reason = "用户取消（排队中）"
                run.error_category = None
                self._fill_unprocessed(db, run, "已取消，未分析")
                db.commit()
            else:
                run.cancel_requested = True
                db.commit()
            db.refresh(run)
            return self._enrich_run_dict(db, run)

    @staticmethod
    def recount_run_results(db, run: LivermoreRun) -> tuple[int, int, int, int]:
        """从持久结果明细反算三类计数与进度，确保恢复/中断/取消/终态汇总严格一致（R1-05）。"""
        db.flush()
        rows = (
            db.execute(select(LivermoreResult).where(LivermoreResult.run_id == run.id))
            .scalars()
            .all()
        )
        matched = sum(1 for r in rows if r.outcome == "matched")
        unmatched = sum(1 for r in rows if r.outcome == "unmatched")
        unavailable = sum(1 for r in rows if r.outcome == "unavailable")
        run.matched_count = matched
        run.unmatched_count = unmatched
        run.unavailable_count = unavailable
        run.progress_done = len(rows)
        return matched, unmatched, unavailable, len(rows)

    @classmethod
    def _fill_unprocessed(
        cls,
        db,
        run: LivermoreRun,
        reason: str,
        *,
        rule_id: str = "not_processed",
    ) -> int:
        existing = {
            (r.exchange, r.code)
            for r in db.execute(
                select(LivermoreResult).where(LivermoreResult.run_id == run.id)
            ).scalars()
        }
        added = 0
        for i, m in enumerate(run.members_snapshot):
            if (m["exchange"], m["code"]) in existing:
                continue
            db.add(
                LivermoreResult(
                    run_id=run.id,
                    exchange=m["exchange"],
                    code=m["code"],
                    pool_order=i,
                    name=m.get("name") or m["code"],
                    asset_type=m["asset_type"],
                    outcome="unavailable",
                    primary_reason=reason,
                    primary_rule_id=rule_id,
                    conditions=[],
                    metrics={},
                    reference_plan=None,
                    score=None,
                )
            )
            added += 1
        cls.recount_run_results(db, run)
        return added

    # ---------------- 任务 ----------------

    def create_task(self, user_id: int, kind: str, name: str, cycle: str) -> dict:
        """执行时刻固定 18:05（plan §3.5），不接受自定义时刻。"""
        run_time = L.FIXED_RUN_TIME
        if kind not in ("stock", "etf"):
            raise ServiceError(422, "任务类型必须是 stock 或 etf")
        name = (name or "").strip()
        if not 1 <= len(name) <= L.TASK_NAME_MAX:
            raise ServiceError(422, f"任务名称需 1–{L.TASK_NAME_MAX} 字")
        if cycle not in L.CYCLES:
            raise ServiceError(422, "周期必须是每交易日/每周最后交易日/每月最后交易日")
        work = self.ensure_work_pool(user_id, kind)
        if not work.members:
            raise ServiceError(422, "空工作池不能保存为定时任务")
        now = now_bj()
        cal = self.calendar.get_for_schedule(cycle, run_time, now)
        due = next_due(cycle, run_time, now, cal) if cal else None
        if due is None:
            raise ServiceError(503, "交易日历暂不可用或覆盖不足，无法计算下次运行时刻")
        with SessionLocal() as db:
            _lock_caps(db)
            work_cur = db.get(LivermorePool, work.id)
            if not work_cur or work_cur.user_id != user_id or not work_cur.members:
                raise ServiceError(422, "空工作池不能保存为定时任务")
            total = (
                db.execute(
                    select(func.count())
                    .select_from(LivermorePool)
                    .where(
                        LivermorePool.user_id == user_id,
                        LivermorePool.mode == "task",
                        LivermorePool.archived_at.is_(None),
                    )
                ).scalar()
                or 0
            )
            if total >= L.MAX_TASKS_TOTAL:
                raise ServiceError(422, f"未归档任务已达 {L.MAX_TASKS_TOTAL} 个上限")
            enabled = (
                db.execute(
                    select(func.count())
                    .select_from(LivermorePool)
                    .where(
                        LivermorePool.user_id == user_id,
                        LivermorePool.mode == "task",
                        LivermorePool.archived_at.is_(None),
                        LivermorePool.enabled.is_(True),
                    )
                ).scalar()
                or 0
            )
            if enabled >= L.MAX_TASKS_ENABLED:
                raise ServiceError(
                    422, f"启用任务已达 {L.MAX_TASKS_ENABLED} 个上限，请先暂停其他任务"
                )
            snapshot_members = [
                {
                    "exchange": m["exchange"],
                    "code": m["code"],
                    "asset_type": m["asset_type"],
                    "name": m.get("name") or m["code"],
                    "status": m.get("status", "listed"),
                }
                for m in work_cur.members
            ]
            task = LivermorePool(
                user_id=user_id,
                kind=kind,
                mode="task",
                name=name,
                members=snapshot_members,
                version=1,
                cycle=cycle,
                run_time=run_time,
                enabled=True,
                next_due_at=due,
            )
            db.add(task)
            db.commit()
            db.refresh(task)
            return self._pool_dict(task)

    def _schedule_calendar(
        self, cycle: str = "daily", run_time: str = L.FIXED_RUN_TIME
    ) -> list[str] | None:
        return self.calendar.get_for_schedule(cycle, run_time, now_bj())

    def list_tasks(self, user_id: int, include_archived: bool = False) -> list[dict]:
        with SessionLocal() as db:
            stmt = select(LivermorePool).where(
                LivermorePool.user_id == user_id,
                LivermorePool.mode == "task",
            )
            if not include_archived:
                stmt = stmt.where(LivermorePool.archived_at.is_(None))
            rows = db.execute(stmt.order_by(LivermorePool.id)).scalars().all()
            out = []
            for t in rows:
                d = self._pool_dict(t)
                last = db.execute(
                    select(LivermoreRun)
                    .where(
                        LivermoreRun.pool_id == t.id,
                        LivermoreRun.user_id == user_id,
                    )
                    .order_by(LivermoreRun.id.desc())
                    .limit(1)
                ).scalar_one_or_none()
                d["last_run"] = self._enrich_run_dict(db, last) if last else None
                out.append(d)
            return out

    def get_task(self, user_id: int, task_id: int) -> dict:
        with SessionLocal() as db:
            t = db.get(LivermorePool, task_id)
            if t is None or t.mode != "task" or t.user_id != user_id:
                raise ServiceError(404, "任务不存在")
            return self._pool_dict(t)

    def patch_task(self, user_id: int, task_id: int, patch: dict) -> dict:
        """单一受版本保护的原子事务修改任务设置与成员；404/409/422/503 全路径零部分提交（R1-03）。"""
        if not isinstance(patch, dict):
            raise ServiceError(422, "请求体必须是 JSON 对象")
        has_expected_ver = (
            "expected_version" in patch and patch["expected_version"] is not None
        )
        if has_expected_ver and (
            not isinstance(patch["expected_version"], int)
            or isinstance(patch["expected_version"], bool)
        ):
            raise ServiceError(422, "expected_version 必须是整数")
        if "members" in patch and not has_expected_ver:
            raise ServiceError(422, "修改任务成员必须提供整数 expected_version")
        expected_ver: int | None = (
            patch["expected_version"] if has_expected_ver else None
        )

        new_name: str | None = None
        if "name" in patch:
            new_name = str(patch["name"] if patch["name"] is not None else "").strip()
            if not 1 <= len(new_name) <= L.TASK_NAME_MAX:
                raise ServiceError(422, f"任务名称需 1–{L.TASK_NAME_MAX} 字")
        if "cycle" in patch and patch["cycle"] not in L.CYCLES:
            raise ServiceError(422, "无效周期")
        if "run_time" in patch and patch["run_time"] != L.FIXED_RUN_TIME:
            raise ServiceError(
                422, f"执行时刻固定为 {L.FIXED_RUN_TIME}（北京时间），不可修改"
            )
        if "members" in patch:
            if not isinstance(patch["members"], list):
                raise ServiceError(422, "members 必须是列表")
            for m in patch["members"]:
                if (
                    not isinstance(m, dict)
                    or not m.get("exchange")
                    or not m.get("code")
                ):
                    raise ServiceError(422, "成员必须含 exchange 与 code")

        # 事务外只读快照 + 可选定点核验与日历读取（零写副作用）
        with SessionLocal() as db:
            cur = db.get(LivermorePool, task_id)
            if (
                cur is None
                or cur.user_id != user_id
                or cur.mode != "task"
                or cur.archived_at is not None
            ):
                raise ServiceError(404, "任务不存在或已归档")
            if expected_ver is not None and cur.version != expected_ver:
                raise ServiceError(
                    409, f"任务版本冲突：当前版本 {cur.version}，请刷新后合并修改"
                )
            cur_kind = cur.kind
            cur_map = {(m["exchange"], m["code"]): dict(m) for m in cur.members}
            cur_keys = set(cur_map.keys())
            cur_enabled = cur.enabled
            cur_cycle = cur.cycle
            cur_run_time = cur.run_time

        resolved_members: list[dict] | None = None
        if "members" in patch:
            raw_keys = [(str(m["exchange"]), str(m["code"])) for m in patch["members"]]
            target_enabled_preview = (
                bool(patch["enabled"]) if "enabled" in patch else cur_enabled
            )
            if target_enabled_preview and len(raw_keys) == 0:
                raise ServiceError(422, "启用中的定时任务至少需保留 1 个有效成员")
            resolved_members = self._resolve_and_validate_members(
                cur_kind, raw_keys, cur_keys, cur_map
            )
            if target_enabled_preview and len(resolved_members) == 0:
                raise ServiceError(422, "启用中的定时任务至少需保留 1 个有效成员")

        target_cycle = patch.get("cycle", cur_cycle)
        target_run_time = L.FIXED_RUN_TIME
        target_enabled = bool(patch["enabled"]) if "enabled" in patch else cur_enabled
        need_cal = target_enabled and (
            (not cur_enabled)
            or target_cycle != cur_cycle
            or target_run_time != cur_run_time
        )
        now = now_bj()
        cal = (
            self.calendar.get_for_schedule(target_cycle, target_run_time, now)
            if need_cal
            else None
        )
        if need_cal:
            preview_due = (
                next_due(target_cycle, target_run_time, now, cal) if cal else None
            )
            if preview_due is None:
                raise ServiceError(
                    503, "交易日历暂不可用或覆盖不足，无法计算下次运行时刻"
                )

        # 单一受保护写事务：全部校验通过后一次性原子提交并推进 version
        with SessionLocal() as db:
            _lock_caps(db)
            t = db.execute(
                select(LivermorePool)
                .where(
                    LivermorePool.id == task_id,
                    LivermorePool.user_id == user_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if t is None or t.mode != "task" or t.archived_at is not None:
                raise ServiceError(404, "任务不存在或已归档")
            if expected_ver is not None and t.version != expected_ver:
                raise ServiceError(
                    409, f"任务版本冲突：当前版本 {t.version}，请刷新后合并修改"
                )

            final_members = (
                resolved_members if resolved_members is not None else t.members
            )
            final_enabled = bool(patch["enabled"]) if "enabled" in patch else t.enabled
            final_cycle = patch.get("cycle", t.cycle)
            final_run_time = L.FIXED_RUN_TIME

            if final_enabled and len(final_members) == 0:
                raise ServiceError(422, "空成员任务不能启用，请先添加成员")

            if final_enabled and not t.enabled:
                enabled_cnt = (
                    db.execute(
                        select(func.count())
                        .select_from(LivermorePool)
                        .where(
                            LivermorePool.user_id == user_id,
                            LivermorePool.mode == "task",
                            LivermorePool.archived_at.is_(None),
                            LivermorePool.enabled.is_(True),
                            LivermorePool.id != t.id,
                        )
                    ).scalar()
                    or 0
                )
                if enabled_cnt >= L.MAX_TASKS_ENABLED:
                    raise ServiceError(
                        422, f"启用任务已达 {L.MAX_TASKS_ENABLED} 个上限"
                    )

            schedule_changed = (final_cycle != t.cycle) or (
                final_run_time != t.run_time
            )
            recalc_due = final_enabled and (
                (not t.enabled) or schedule_changed or t.next_due_at is None
            )
            new_due = t.next_due_at
            if recalc_due:
                now_tx = now_bj()
                if (
                    cal is None
                    or final_cycle != target_cycle
                    or final_run_time != target_run_time
                ):
                    cal = self.calendar.get_for_schedule(
                        final_cycle, final_run_time, now_tx
                    )
                new_due = (
                    next_due(final_cycle, final_run_time, now_tx, cal) if cal else None
                )
                if new_due is None:
                    raise ServiceError(
                        503, "交易日历暂不可用或覆盖不足，无法计算下次运行时刻"
                    )

            changed = False
            if new_name is not None and new_name != t.name:
                t.name = new_name
                changed = True
            if final_cycle != t.cycle:
                t.cycle = final_cycle
                changed = True
            if final_run_time != t.run_time:
                t.run_time = final_run_time
                changed = True
            if resolved_members is not None:
                t.members = resolved_members
                changed = True
            if final_enabled != t.enabled:
                t.enabled = final_enabled
                changed = True
            if recalc_due and new_due != t.next_due_at:
                t.next_due_at = new_due
                changed = True
            if changed or expected_ver is not None:
                t.version = t.version + 1
                t.updated_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(t)
            return self._pool_dict(t)

    def archive_task(self, user_id: int, task_id: int) -> dict:
        with SessionLocal() as db:
            t = db.execute(
                select(LivermorePool)
                .where(
                    LivermorePool.id == task_id,
                    LivermorePool.user_id == user_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if t is None or t.mode != "task":
                raise ServiceError(404, "任务不存在")
            t.archived_at = now_bj().astimezone(timezone.utc)
            t.enabled = False
            t.version = t.version + 1
            t.updated_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(t)
            return self._pool_dict(t)


def _fmt_num(v: Any) -> str:
    if isinstance(v, bool) or v is None:
        return "" if v is None else str(v)
    if isinstance(v, (int, float)):
        return f"{v:.6g}"
    return str(v)


def _fail_expr_text(conditions: list[dict] | None) -> str:
    """全部 status=fail 的规则：规则名=实际值 算符 阈值；与页面、抽屉同一份持久条件明细。"""
    parts: list[str] = []
    seen: set[str] = set()
    for c in conditions or []:
        rid = c.get("rule_id")
        if c.get("status") != "fail" or not rid or rid in seen:
            continue
        seen.add(rid)
        th = c.get("threshold")
        if isinstance(th, list):
            th = "~".join(_fmt_num(x) for x in th)
        else:
            th = _fmt_num(th)
        parts.append(
            f"{c.get('label') or rid}={_fmt_num(c.get('actual'))} {c.get('operator') or ''} {th}".strip()
        )
    return "；".join(parts)


def _safe_csv(v: Any) -> str:
    s = str(v)
    if s and s[0] in "=+-@":
        return "'" + s
    return s
