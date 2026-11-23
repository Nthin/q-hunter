"""利弗莫尔管理模块（plan §6.5）：邀请码发放/作废、注册账号额度监控、账号暂停恢复。

仅 admin-lm 会话通过 /livermore/api/admin 调用。暂停只影响“发起与执行运行”，
登录、历史结果、任务列表、导出均不受影响。
"""

from __future__ import annotations

import secrets
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Integer as _Int
from sqlalchemy import func, or_, select

from app.db.engine import SessionLocal
from app.db.models import LivermoreInviteCode, LivermoreRun, LivermoreUser
from app.services.livermore_data import BJ_TZ
from app.services.livermore_service import LivermoreService, ServiceError

_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去除 I/O/0/1 等易混字符
PAGE_SIZE = 20
TERMINAL = ("completed", "partial", "failed", "cancelled", "interrupted")

MAX_BATCH = 100
MAX_USES_LIMIT = 1000
MAX_RUNS_LIMIT = 100000
MAX_VALID_DAYS = 3650


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    d = _utc(dt)
    return d.astimezone(BJ_TZ).isoformat() if d else None


def gen_invite_code() -> str:
    parts = ["".join(secrets.choice(_CODE_ALPHABET) for _ in range(4)) for _ in range(3)]
    return "LM-" + "-".join(parts)


def _int_or_none(v: Any, name: str, lo: int, hi: int, *, allow_none: bool = True) -> int | None:
    if v is None or v == "":
        if allow_none:
            return None
        raise ServiceError(422, f"{name} 不能为空")
    if isinstance(v, bool) or not isinstance(v, int):
        try:
            v = int(str(v).strip())
        except Exception:
            raise ServiceError(422, f"{name} 必须是整数")
    if v < lo or v > hi:
        raise ServiceError(422, f"{name} 需在 {lo}–{hi} 之间")
    return v


def invite_status(inv: LivermoreInviteCode, now: datetime | None = None) -> str:
    now = now or _now()
    if inv.revoked_at is not None or not inv.enabled:
        return "revoked"
    if inv.expires_at is not None and _utc(inv.expires_at) <= now:
        return "expired"
    if int(inv.used_count) >= int(inv.max_uses):
        return "exhausted"
    return "active"


# ---------------- 成功率统计（plan §6.5 口径，概览与账号列表共用） ----------------

_FINISHED = ("completed", "partial", "failed", "interrupted")


def _empty_stat() -> dict:
    return {
        "completed": 0,
        "partial": 0,
        "failed": 0,
        "interrupted": 0,
        "cancelled": 0,
        "finished": 0,
        "success_rate": None,
    }


def _finalize_stat(d: dict) -> dict:
    d["finished"] = sum(d[k] for k in _FINISHED)
    d["success_rate"] = round(d["completed"] / d["finished"], 4) if d["finished"] else None
    return d


def run_success_stats(db, user_ids: list[int] | None = None) -> dict[int, dict]:
    """按账号统计手动+定时运行：已开始且已结束的运行进分母，取消单列，补跑与未开始的失败不计。"""
    stmt = (
        select(LivermoreRun.user_id, LivermoreRun.status, func.count())
        .where(
            LivermoreRun.origin.in_(["manual", "scheduled"]),
            or_(
                LivermoreRun.status == "cancelled",
                (LivermoreRun.started_at.is_not(None))
                & LivermoreRun.status.in_(_FINISHED),
            ),
        )
        .group_by(LivermoreRun.user_id, LivermoreRun.status)
    )
    if user_ids is not None:
        stmt = stmt.where(LivermoreRun.user_id.in_(user_ids))
    out: dict[int, dict] = {}
    for uid, status, n in db.execute(stmt).all():
        out.setdefault(uid, _empty_stat())[status] += int(n)
    for d in out.values():
        _finalize_stat(d)
    return out


def merge_stats(parts: list[dict]) -> dict:
    total = _empty_stat()
    for p in parts:
        for k in ("completed", "partial", "failed", "interrupted", "cancelled"):
            total[k] += p[k]
    return _finalize_stat(total)


# ---------------- 邀请码 ----------------


def create_invites(body: dict) -> dict:
    count = _int_or_none(body.get("count", 1), "数量", 1, MAX_BATCH, allow_none=False)
    max_uses = _int_or_none(body.get("max_uses", 1), "可注册账号数", 1, MAX_USES_LIMIT, allow_none=False)
    valid_days = _int_or_none(body.get("valid_days"), "有效天数", 1, MAX_VALID_DAYS)
    max_runs = _int_or_none(body.get("max_runs"), "每账号运行次数", 1, MAX_RUNS_LIMIT)
    note = str(body.get("note") or "").strip()
    if len(note) > 128:
        raise ServiceError(422, "备注不能超过 128 字")
    expires_at = _now() + timedelta(days=valid_days) if valid_days else None
    created: list[dict] = []
    with SessionLocal() as db:
        existing = set(db.execute(select(LivermoreInviteCode.code)).scalars())
        while len(created) < count:
            code = gen_invite_code()
            if code in existing:
                continue
            existing.add(code)
            row = LivermoreInviteCode(
                code=code,
                max_uses=max_uses,
                used_count=0,
                enabled=True,
                expires_at=expires_at,
                max_runs=max_runs,
                note=note or None,
            )
            db.add(row)
            db.flush()
            created.append(_invite_dict(row, 0, 0))
        db.commit()
    return {"items": created}


def _invite_dict(inv: LivermoreInviteCode, runs_used: int, blocked: int) -> dict:
    return {
        "id": inv.id,
        "code": inv.code,
        "status": invite_status(inv),
        "max_uses": inv.max_uses,
        "used_count": inv.used_count,
        "max_runs": inv.max_runs,
        "expires_at": _iso(inv.expires_at),
        "revoked_at": _iso(inv.revoked_at),
        "note": inv.note,
        "last_used_at": _iso(inv.last_used_at),
        "created_at": _iso(inv.created_at),
        "runs_used_total": int(runs_used),
        "blocked_users": int(blocked),
    }


def list_invites(*, status: str = "", query: str = "", page: int = 1) -> dict:
    page = max(1, int(page or 1))
    with SessionLocal() as db:
        rows = db.execute(
            select(LivermoreInviteCode).order_by(LivermoreInviteCode.id.desc())
        ).scalars().all()
        agg = {
            r[0]: (int(r[1] or 0), int(r[2] or 0))
            for r in db.execute(
                select(
                    LivermoreUser.invite_code_id,
                    func.sum(LivermoreUser.runs_used),
                    func.sum(func.cast(LivermoreUser.run_blocked, _Int)),
                )
                .where(LivermoreUser.invite_code_id.is_not(None))
                .group_by(LivermoreUser.invite_code_id)
            ).all()
        }
        now = _now()
        q = (query or "").strip().lower()
        items = []
        for inv in rows:
            st = invite_status(inv, now)
            if status and st != status:
                continue
            if q and q not in inv.code.lower() and q not in (inv.note or "").lower():
                continue
            ru, bl = agg.get(inv.id, (0, 0))
            items.append(_invite_dict(inv, ru, bl))
    total = len(items)
    start = (page - 1) * PAGE_SIZE
    return {"items": items[start : start + PAGE_SIZE], "total": total, "page": page, "page_size": PAGE_SIZE}


def revoke_invite(invite_id: int, *, block_users: bool) -> dict:
    with SessionLocal() as db:
        inv = db.execute(
            select(LivermoreInviteCode).where(LivermoreInviteCode.id == invite_id).with_for_update()
        ).scalar_one_or_none()
        if inv is None:
            raise ServiceError(404, "邀请码不存在")
        if inv.revoked_at is None:
            inv.revoked_at = _now()
        inv.enabled = False
        db.commit()
    affected = 0
    if block_users:
        with SessionLocal() as db:
            uids = list(
                db.execute(
                    select(LivermoreUser.id).where(
                        LivermoreUser.invite_code_id == invite_id,
                        LivermoreUser.account_type == "invited",
                        LivermoreUser.run_blocked.is_(False),
                    )
                ).scalars()
            )
        for uid in uids:
            _set_blocked(uid, True, "invite_revoked")
            affected += 1
    return {"id": invite_id, "revoked": True, "blocked_users": affected}


def restore_invite(invite_id: int) -> dict:
    """恢复邀请码，并只解除因该码作废而暂停的账号，不动管理员单独暂停的账号。"""
    with SessionLocal() as db:
        inv = db.execute(
            select(LivermoreInviteCode).where(LivermoreInviteCode.id == invite_id).with_for_update()
        ).scalar_one_or_none()
        if inv is None:
            raise ServiceError(404, "邀请码不存在")
        inv.revoked_at = None
        inv.enabled = True
        db.commit()
        uids = list(
            db.execute(
                select(LivermoreUser.id).where(
                    LivermoreUser.invite_code_id == invite_id,
                    LivermoreUser.run_blocked.is_(True),
                    LivermoreUser.blocked_reason == "invite_revoked",
                )
            ).scalars()
        )
    for uid in uids:
        _set_blocked(uid, False, None)
    return {"id": invite_id, "revoked": False, "unblocked_users": len(uids)}


# ---------------- 账号 ----------------


def _user_dict(u: LivermoreUser, code: str | None, extra: dict | None = None) -> dict:
    quota = u.run_quota
    used = int(u.runs_used or 0)
    d = {
        "id": u.id,
        "username": u.username,
        "account_type": u.account_type,
        "invite_code": code,
        "invite_code_id": u.invite_code_id,
        "run_quota": quota,
        "runs_used": used,
        "runs_remaining": None if quota is None else max(0, int(quota) - used),
        "run_blocked": bool(u.run_blocked),
        "blocked_reason": u.blocked_reason,
        "blocked_at": _iso(u.blocked_at),
        "is_active": bool(u.is_active),
        "created_at": _iso(u.created_at),
    }
    if extra:
        d.update(extra)
    return d


def list_users(
    *, query: str = "", invite_id: int | None = None, status: str = "", account_type: str = "", page: int = 1
) -> dict:
    page = max(1, int(page or 1))
    with SessionLocal() as db:
        stmt = select(LivermoreUser, LivermoreInviteCode.code).outerjoin(
            LivermoreInviteCode, LivermoreInviteCode.id == LivermoreUser.invite_code_id
        ).where(LivermoreUser.account_type != "admin")
        if query.strip():
            like = f"%{query.strip().lower()}%"
            stmt = stmt.where(
                or_(
                    func.lower(LivermoreUser.username).like(like),
                    func.lower(LivermoreInviteCode.code).like(like),
                )
            )
        if invite_id:
            stmt = stmt.where(LivermoreUser.invite_code_id == invite_id)
        if account_type in ("trial", "invited"):
            stmt = stmt.where(LivermoreUser.account_type == account_type)
        if status == "blocked":
            stmt = stmt.where(LivermoreUser.run_blocked.is_(True))
        elif status == "active":
            stmt = stmt.where(LivermoreUser.run_blocked.is_(False))
        elif status == "exhausted":
            stmt = stmt.where(
                LivermoreUser.run_quota.is_not(None),
                LivermoreUser.runs_used >= LivermoreUser.run_quota,
            )
        total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
        rows = db.execute(
            stmt.order_by(LivermoreUser.id.desc()).limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)
        ).all()
        ids = [u.id for u, _ in rows]
        succ = run_success_stats(db, ids) if ids else {}
        stats: dict[int, dict] = {}
        if ids:
            for uid, tot, queued, running, last in db.execute(
                select(
                    LivermoreRun.user_id,
                    func.count(),
                    func.sum(func.cast(LivermoreRun.status == "queued", _Int)),
                    func.sum(func.cast(LivermoreRun.status == "running", _Int)),
                    func.max(LivermoreRun.created_at),
                )
                .where(LivermoreRun.user_id.in_(ids))
                .group_by(LivermoreRun.user_id)
            ).all():
                stats[uid] = {
                    "runs_total": int(tot or 0),
                    "runs_queued": int(queued or 0),
                    "runs_running": int(running or 0),
                    "last_run_at": _iso(last),
                }
        items = [
            _user_dict(
                u,
                code,
                {
                    **stats.get(
                        u.id,
                        {"runs_total": 0, "runs_queued": 0, "runs_running": 0, "last_run_at": None},
                    ),
                    "success": succ.get(u.id) or _finalize_stat(_empty_stat()),
                },
            )
            for u, code in rows
        ]
    return {"items": items, "total": int(total), "page": page, "page_size": PAGE_SIZE}


def user_runs(user_id: int, *, page: int = 1) -> dict:
    page = max(1, int(page or 1))
    with SessionLocal() as db:
        u = db.get(LivermoreUser, user_id)
        if u is None or u.account_type == "admin":
            raise ServiceError(404, "账号不存在")
        total = (
            db.execute(
                select(func.count()).select_from(LivermoreRun).where(LivermoreRun.user_id == user_id)
            ).scalar()
            or 0
        )
        rows = (
            db.execute(
                select(LivermoreRun)
                .where(LivermoreRun.user_id == user_id)
                .order_by(LivermoreRun.id.desc())
                .limit(PAGE_SIZE)
                .offset((page - 1) * PAGE_SIZE)
            )
            .scalars()
            .all()
        )
        items = [
            {
                "id": r.id,
                "origin": r.origin,
                "kind": (r.params_snapshot or {}).get("kind"),
                "pool_name": (r.params_snapshot or {}).get("pool_name"),
                "status": r.status,
                "d_date": r.d_date.isoformat(),
                "total_count": r.total_count,
                "matched_count": r.matched_count,
                "charged": r.started_at is not None and r.origin in ("manual", "scheduled"),
                "business_reason": r.business_reason,
                "created_at": _iso(r.created_at),
                "finished_at": _iso(r.finished_at),
            }
            for r in rows
        ]
    return {"items": items, "total": int(total), "page": page, "page_size": PAGE_SIZE}


def _set_blocked(user_id: int, blocked: bool, reason: str | None) -> bool:
    """设置暂停标志（先提交标志，再另一事务清理排队/运行中，避免与 worker 领取锁序交叉死锁）。"""
    with SessionLocal() as db:
        u = db.execute(
            select(LivermoreUser).where(LivermoreUser.id == user_id).with_for_update()
        ).scalar_one_or_none()
        if u is None or u.account_type == "admin":
            raise ServiceError(404, "账号不存在")
        u.run_blocked = blocked
        u.blocked_reason = reason if blocked else None
        u.blocked_at = _now() if blocked else None
        db.commit()
    if blocked:
        _stop_user_runs(user_id)
    return blocked


def _stop_user_runs(user_id: int) -> None:
    with SessionLocal() as db:
        ids = list(
            db.execute(
                select(LivermoreRun.id).where(
                    LivermoreRun.user_id == user_id,
                    LivermoreRun.status.in_(["queued", "running"]),
                )
            ).scalars()
        )
    for rid in ids:
        with SessionLocal() as db:
            run = db.execute(
                select(LivermoreRun).where(LivermoreRun.id == rid).with_for_update()
            ).scalar_one_or_none()
            if run is None:
                continue
            if run.status == "queued":
                run.status = "cancelled"
                run.finished_at = _now()
                run.business_reason = "账号已被管理员暂停运行（排队中）"
                run.error_category = None
                run.retry_not_before = None
                LivermoreService._fill_unprocessed(db, run, "账号已被暂停，未分析")
            elif run.status == "running":
                run.cancel_requested = True
            db.commit()


def block_user(user_id: int) -> dict:
    _set_blocked(user_id, True, "admin")
    return get_user(user_id)


def unblock_user(user_id: int) -> dict:
    """解除暂停；若所属邀请码仍处于作废状态则不允许，需先恢复邀请码。"""
    with SessionLocal() as db:
        u = db.get(LivermoreUser, user_id)
        if u is None or u.account_type == "admin":
            raise ServiceError(404, "账号不存在")
        if u.invite_code_id:
            inv = db.get(LivermoreInviteCode, u.invite_code_id)
            if inv is not None and inv.revoked_at is not None:
                raise ServiceError(409, "该账号所属邀请码已作废，请先在邀请码页恢复邀请码")
    _set_blocked(user_id, False, None)
    return get_user(user_id)


def set_quota(user_id: int, body: dict) -> dict:
    quota = _int_or_none(body.get("run_quota"), "运行额度", 0, MAX_RUNS_LIMIT)
    with SessionLocal() as db:
        u = db.execute(
            select(LivermoreUser).where(LivermoreUser.id == user_id).with_for_update()
        ).scalar_one_or_none()
        if u is None or u.account_type == "admin":
            raise ServiceError(404, "账号不存在")
        if u.account_type == "trial":
            raise ServiceError(422, "试用账号不限次数，不设置额度")
        u.run_quota = quota
        db.commit()
    return get_user(user_id)


def get_user(user_id: int) -> dict:
    with SessionLocal() as db:
        row = db.execute(
            select(LivermoreUser, LivermoreInviteCode.code)
            .outerjoin(LivermoreInviteCode, LivermoreInviteCode.id == LivermoreUser.invite_code_id)
            .where(LivermoreUser.id == user_id)
        ).first()
        if row is None or row[0].account_type == "admin":
            raise ServiceError(404, "账号不存在")
        return _user_dict(row[0], row[1])


# ---------------- 概览 ----------------


def overview() -> dict:
    now = _now()
    since = now - timedelta(days=14)
    with SessionLocal() as db:
        users = db.execute(
            select(LivermoreUser).where(LivermoreUser.account_type != "admin")
        ).scalars().all()
        invites = db.execute(select(LivermoreInviteCode)).scalars().all()
        inv_status: dict[str, int] = {}
        for inv in invites:
            st = invite_status(inv, now)
            inv_status[st] = inv_status.get(st, 0) + 1
        queue = {
            st: int(n)
            for st, n in db.execute(
                select(LivermoreRun.status, func.count())
                .where(LivermoreRun.status.in_(["queued", "running"]))
                .group_by(LivermoreRun.status)
            ).all()
        }
        recent = db.execute(
            select(LivermoreRun.created_at, LivermoreRun.origin, LivermoreRun.status).where(
                LivermoreRun.created_at >= since
            )
        ).all()
        day_map: dict[str, dict] = {}
        for i in range(14):
            d = (now.astimezone(BJ_TZ) - timedelta(days=13 - i)).date().isoformat()
            day_map[d] = {"date": d, "manual": 0, "scheduled": 0, "retry": 0, "failed": 0}
        for created, origin, status in recent:
            d = _utc(created).astimezone(BJ_TZ).date().isoformat()
            if d in day_map:
                day_map[d][origin] = day_map[d].get(origin, 0) + 1
                if status == "failed":
                    day_map[d]["failed"] += 1
        top = sorted(
            [u for u in users if (u.runs_used or 0) > 0],
            key=lambda u: -(u.runs_used or 0),
        )[:10]
        succ = run_success_stats(db, [u.id for u in users])
        invited_ids = {u.id for u in users if u.account_type == "invited"}
        success_users = sorted(
            [
                {
                    "id": u.id,
                    "username": u.username,
                    "account_type": u.account_type,
                    **succ[u.id],
                }
                for u in users
                if u.id in succ
            ],
            key=lambda r: (-r["finished"], r["username"]),
        )
        invited = [u for u in users if u.account_type == "invited"]
        limited = [u for u in invited if u.run_quota is not None]
        return {
            "generated_at": _iso(now),
            "users": {
                "total": len(users),
                "invited": len(invited),
                "trial": len([u for u in users if u.account_type == "trial"]),
                "blocked": len([u for u in users if u.run_blocked]),
                "exhausted": len([u for u in limited if (u.runs_used or 0) >= u.run_quota]),
            },
            "invites": {"total": len(invites), **{k: inv_status.get(k, 0) for k in ("active", "exhausted", "expired", "revoked")}},
            "runs": {
                "charged_total": sum(int(u.runs_used or 0) for u in users),
                "invited_charged": sum(int(u.runs_used or 0) for u in invited),
                "quota_total": sum(int(u.run_quota) for u in limited),
                "queued": queue.get("queued", 0),
                "running": queue.get("running", 0),
            },
            "success": {
                "overall": merge_stats(list(succ.values())),
                "invited": merge_stats([v for k, v in succ.items() if k in invited_ids]),
                "users": success_users,
            },
            "daily": list(day_map.values()),
            "top_users": [
                {
                    "id": u.id,
                    "username": u.username,
                    "account_type": u.account_type,
                    "run_quota": u.run_quota,
                    "runs_used": int(u.runs_used or 0),
                    "run_blocked": bool(u.run_blocked),
                }
                for u in top
            ],
        }


def _cli(argv: list[str]) -> int:
    """python -m app.services.livermore_admin gen-password：生成随机管理员密码并打印 .env 哈希行。"""
    if len(argv) < 2 or argv[1] != "gen-password":
        print("用法: python -m app.services.livermore_admin gen-password")
        return 2
    from app.services.livermore_auth import hash_password

    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    pw = "".join(secrets.choice(alphabet) for _ in range(20))
    print(f"管理员账号: admin-lm\n明文密码（仅此一次显示）: {pw}\n写入 .env:\nLIVERMORE_ADMIN_PASSWORD_HASH={hash_password(pw)}")
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
