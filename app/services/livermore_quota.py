"""运行额度与暂停口径（plan §6.5）：全部在服务端强制，记账点与领取运行同一事务。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select

from app.db.models import LivermoreRun, LivermoreUser

BLOCK_MESSAGE = "账号已被暂停运行，历史结果仍可查看，请联系管理员"
QUOTA_MESSAGE = "运行次数已用尽，历史结果仍可查看，请联系管理员增加额度"

# 占用额度的来源：补跑属同一时间槽，不另计
CHARGED_ORIGINS = ("manual", "scheduled")


def usage_dict(user: LivermoreUser) -> dict[str, Any]:
    quota = user.run_quota
    used = int(user.runs_used or 0)
    return {
        "account_type": user.account_type,
        "run_quota": quota,
        "runs_used": used,
        "runs_remaining": None if quota is None else max(0, int(quota) - used),
        "run_blocked": bool(user.run_blocked),
        "blocked_reason": user.blocked_reason,
    }


def _lock_user(db, user_id: int) -> LivermoreUser | None:
    return db.execute(
        select(LivermoreUser).where(LivermoreUser.id == user_id).with_for_update()
    ).scalar_one_or_none()


def _unlimited(user: LivermoreUser) -> bool:
    return user.account_type in ("trial", "admin") or user.run_quota is None


def check_can_submit(db, user_id: int) -> str | None:
    """手动发起前的拒绝原因；None 表示可提交。排队中的手动/定时运行已预占额度。"""
    user = db.get(LivermoreUser, user_id)
    if user is None or not user.is_active:
        return "账号不存在或已停用"
    if user.account_type != "trial" and user.run_blocked:
        return BLOCK_MESSAGE
    if _unlimited(user):
        return None
    pending = (
        db.execute(
            select(func.count())
            .select_from(LivermoreRun)
            .where(
                LivermoreRun.user_id == user_id,
                LivermoreRun.status == "queued",
                LivermoreRun.origin.in_(CHARGED_ORIGINS),
            )
        ).scalar()
        or 0
    )
    if int(user.runs_used or 0) + pending >= int(user.run_quota):
        return QUOTA_MESSAGE
    return None


def charge_run_start(db, run: LivermoreRun) -> str | None:
    """worker 领取运行时调用：在用户行锁下判定并计数；返回拒绝原因（调用方需结案）或 None。

    补跑（retry）不再计数，但账号被暂停时同样拒绝。
    """
    user = _lock_user(db, run.user_id)
    if user is None or not user.is_active:
        return "账号不存在或已停用"
    if user.account_type != "trial" and user.run_blocked:
        return BLOCK_MESSAGE
    if run.origin not in CHARGED_ORIGINS:
        return None
    if not _unlimited(user) and int(user.runs_used or 0) >= int(user.run_quota):
        return QUOTA_MESSAGE
    user.runs_used = int(user.runs_used or 0) + 1
    return None
