"""多用户认证与邀请码门禁注册：scrypt 哈希 + PostgreSQL 用户表 + Redis 会话 + Cookie/CSRF（plan §6.3）。

保留默认 livermore 账号（同步 LIVERMORE_USERNAME / LIVERMORE_PASSWORD_HASH，标记为试用账号）；
管理员 admin-lm 由 LIVERMORE_ADMIN_PASSWORD_HASH 同步；
开放注册入口但强制必填有效邀请码（邀请码由管理员生成，注册时复制每账号运行额度）。
Redis 仅存令牌摘要；会话丢失或账号停用要求重新登录，不降级匿名。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.db.engine import SessionLocal
from app.db.models import LivermoreInviteCode, LivermoreUser
from app.services import livermore_limits as L
from app.services.livermore_quota import usage_dict
from app.services.livermore_redis import get_client

logger = logging.getLogger("app.livermore.auth")

COOKIE_NAME = "livermore_session"
SESSION_PREFIX = "livermore:session:"
LOGIN_RATE_PREFIX = "livermore:loginrate:"
REGISTER_RATE_PREFIX = "livermore:regrate:"
CSRF_HEADER = "X-CSRF-Token"

USERNAME_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]{2,32}$")

_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1


class AuthError(Exception):
    def __init__(self, status: int, detail: str, *, rate_count: bool = False) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.rate_count = rate_count


def hash_password(password: str) -> str:
    """生成无 $ 与引号转义歧义的 scrypt 哈希（同时兼容 Docker --env-file 与 dotenv/shell）。"""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
    )
    return f"scrypt:{_SCRYPT_N}:{_SCRYPT_R}:{_SCRYPT_P}:{salt.hex()}:{dk.hex()}"


def _parse_stored_hash(stored: str | None) -> tuple[int, int, int, bytes, str] | None:
    if not stored:
        return None
    sep = ":" if ":" in stored else "$"
    parts = stored.split(sep)
    if len(parts) != 6 or parts[0] != "scrypt":
        return None
    try:
        _, n_s, r_s, p_s, salt_hex, hash_hex = parts
        salt = bytes.fromhex(salt_hex)
        raw_hash = bytes.fromhex(hash_hex)
        if not salt or not raw_hash:
            return None
        return int(n_s), int(r_s), int(p_s), salt, hash_hex.lower()
    except Exception:
        return None


def verify_password(password: str, stored: str | None) -> bool:
    if not password or len(password) > 128:
        return False
    parsed = _parse_stored_hash(stored)
    if parsed is None:
        return False
    n, r, p, salt, hash_hex = parsed
    try:
        dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(hash_hex) // 2,
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def legacy_username() -> str:
    return (settings.livermore_username or "livermore").strip() or "livermore"


def admin_username() -> str:
    return (settings.livermore_admin_username or "admin-lm").strip() or "admin-lm"


def is_admin_account(user: LivermoreUser | None) -> bool:
    """管理员以用户名 + account_type 双重判定，避免仅靠其中一项被误配。"""
    return (
        user is not None
        and user.account_type == "admin"
        and user.username.lower() == admin_username().lower()
    )


def account_configured() -> bool:
    return _parse_stored_hash(settings.livermore_password_hash) is not None


def has_any_configured_account() -> bool:
    if account_configured():
        return True
    try:
        with SessionLocal() as db:
            rows = (
                db.execute(
                    select(LivermoreUser.password_hash).where(
                        LivermoreUser.is_active.is_(True),
                        LivermoreUser.password_hash != "",
                    )
                )
                .scalars()
                .all()
            )
            return any(_parse_stored_hash(h) is not None for h in rows)
    except Exception:
        return False


def ensure_legacy_user(db) -> LivermoreUser:
    """确保默认 livermore 用户行存在，并在环境变量配置有效哈希时同步更新。"""
    uname = legacy_username()
    env_hash = settings.livermore_password_hash if account_configured() else ""
    row = db.execute(
        select(LivermoreUser).where(func.lower(LivermoreUser.username) == uname.lower())
    ).scalar_one_or_none()
    if row is None:
        row = LivermoreUser(username=uname, password_hash=env_hash, is_active=True)
        db.add(row)
        db.flush()
    elif env_hash and row.password_hash != env_hash:
        row.password_hash = env_hash
        db.flush()
    return row


def authenticate_user(username: str, password: str) -> dict[str, Any] | None:
    uname = (username or "").strip()
    if not uname or not password or len(password) > 128:
        return None
    l_name = legacy_username()
    with SessionLocal() as db:
        if uname.lower() == l_name.lower() and account_configured():
            user = ensure_legacy_user(db)
            db.commit()
            db.refresh(user)
        else:
            user = db.execute(
                select(LivermoreUser).where(
                    func.lower(LivermoreUser.username) == uname.lower()
                )
            ).scalar_one_or_none()
        if user is None or not user.is_active:
            return None
        if not verify_password(password, user.password_hash):
            return None
        return {
            "id": int(user.id),
            "username": user.username,
            "role": "admin" if is_admin_account(user) else "user",
            "usage": usage_dict(user),
        }


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def consume_invite_code(db, raw_code: str) -> LivermoreInviteCode:
    """邀请码核验与核销：启用、未作废、未过期、未用尽才可注册。

    无匹配有效邀请码时统一拒绝注册；与新用户落库处于同一数据库事务内，
    若后续用户名冲突回滚，邀请码次数不会被错误消耗。
    """
    code = (raw_code or "").strip()
    if not code:
        raise AuthError(422, "请输入邀请码")
    if len(code) > 64:
        raise AuthError(403, "邀请码无效或已失效", rate_count=True)
    invite = db.execute(
        select(LivermoreInviteCode)
        .where(func.upper(LivermoreInviteCode.code) == code.upper())
        .with_for_update()
    ).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if (
        invite is None
        or not invite.enabled
        or invite.revoked_at is not None
        or invite.max_uses <= 0
        or invite.used_count >= invite.max_uses
        or (invite.expires_at is not None and _as_utc(invite.expires_at) <= now)
    ):
        raise AuthError(403, "邀请码无效或已失效", rate_count=True)
    invite.used_count = int(invite.used_count) + 1
    invite.last_used_at = now
    db.flush()
    return invite


def register_user(username: str, password: str, invite_code: str) -> dict[str, Any]:
    """凭必填有效邀请码注册新用户。"""
    code = (invite_code or "").strip()
    if not code:
        raise AuthError(422, "请输入邀请码")
    uname = (username or "").strip()
    if not USERNAME_RE.match(uname):
        raise AuthError(422, "用户名需为 2–32 位字母、数字、下划线、连字符或中文")
    if not password or len(password) < 6:
        raise AuthError(422, "密码长度至少 6 位")
    if len(password) > 128:
        raise AuthError(422, "密码长度不能超过 128 位")

    reserved = {"livermore", legacy_username().lower(), "admin-lm", admin_username().lower()}
    pw_hash = hash_password(password)
    with SessionLocal() as db:
        # 先核验邀请码，避免无邀请码请求探测已存在用户名；若用户名冲突则整个事务回滚不扣减邀请码
        invite = consume_invite_code(db, code)
        ensure_legacy_user(db)
        if uname.lower() in reserved:
            db.rollback()
            raise AuthError(409, "该用户名已被占用")
        exists = db.execute(
            select(LivermoreUser.id).where(
                func.lower(LivermoreUser.username) == uname.lower()
            )
        ).scalar_one_or_none()
        if exists is not None:
            db.rollback()
            raise AuthError(409, "该用户名已被占用")
        user = LivermoreUser(
            username=uname,
            password_hash=pw_hash,
            is_active=True,
            invite_code_id=invite.id,
            account_type="invited",
            run_quota=invite.max_runs,
            runs_used=0,
        )
        try:
            db.add(user)
            db.commit()
        except IntegrityError:
            db.rollback()
            raise AuthError(409, "该用户名已被占用")
        db.refresh(user)
        return {
            "id": int(user.id),
            "username": user.username,
            "role": "user",
            "usage": usage_dict(user),
        }


def install_env_credentials(
    env_path: str | Path,
    username: str,
    password: str,
    *,
    backup_suffix: str = ".pre-livermore.bak",
) -> dict[str, Any]:
    """幂等写入 .env 中的 LIVERMORE_USERNAME 与 LIVERMORE_PASSWORD_HASH（R2-07）。

    - 若首次备份文件不存在则先原样备份并设 0600（已存在则保留最初基线备份不覆盖）；
    - 原子替换更新目标 .env（0600），消除重复键，不包裹引号、不含 $；
    - 写后重读校验唯一性与 verify_password，返回脱敏状态摘要（绝不含明文或哈希）。
    """
    uname = (username or "").strip()
    if not uname:
        raise ValueError("username 不能为空")
    if not password or len(password) < 6:
        raise ValueError("password 长度至少 6 位")

    target = Path(env_path)
    if not target.exists():
        raise FileNotFoundError(f"目标环境文件不存在: {target}")

    bak_path = Path(str(target) + backup_suffix)
    backup_created = False
    if not bak_path.exists():
        shutil.copy2(target, bak_path)
        os.chmod(bak_path, 0o600)
        backup_created = True

    pw_hash = hash_password(password)
    raw_lines = target.read_text(encoding="utf-8").splitlines()
    out_lines: list[str] = []
    wrote_user = False
    wrote_hash = False
    for line in raw_lines:
        stripped = line.strip()
        if stripped.startswith("LIVERMORE_USERNAME="):
            if not wrote_user:
                out_lines.append(f"LIVERMORE_USERNAME={uname}")
                wrote_user = True
            continue
        if stripped.startswith("LIVERMORE_PASSWORD_HASH="):
            if not wrote_hash:
                out_lines.append(f"LIVERMORE_PASSWORD_HASH={pw_hash}")
                wrote_hash = True
            continue
        out_lines.append(line)
    if not wrote_user:
        out_lines.append(f"LIVERMORE_USERNAME={uname}")
    if not wrote_hash:
        out_lines.append(f"LIVERMORE_PASSWORD_HASH={pw_hash}")

    fd, tmp_name = tempfile.mkstemp(prefix=".env.lv.", dir=str(target.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as tf:
            tf.write("\n".join(out_lines) + "\n")
        os.replace(tmp_name, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    # 读回独立校验无缺失、无重复、无外层引号且密码可验过
    verify_lines = target.read_text(encoding="utf-8").splitlines()
    u_vals = [
        ln.split("=", 1)[1] for ln in verify_lines if ln.startswith("LIVERMORE_USERNAME=")
    ]
    h_vals = [
        ln.split("=", 1)[1]
        for ln in verify_lines
        if ln.startswith("LIVERMORE_PASSWORD_HASH=")
    ]
    if len(u_vals) != 1 or len(h_vals) != 1:
        raise RuntimeError(f"写入后键数量异常: user={len(u_vals)}, hash={len(h_vals)}")
    if u_vals[0] != uname or not verify_password(password, h_vals[0]):
        raise RuntimeError("写入后密码哈希回读核验失败")

    return {
        "env_file": str(target),
        "backup_file": str(bak_path),
        "backup_created": backup_created,
        "username": uname,
        "hash_configured": True,
        "duplicate_keys": 0,
        "mode_octal": oct(target.stat().st_mode & 0o777),
    }


def _token_key(token: str) -> str:
    return SESSION_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def _rate_limited(prefix: str, ip: str) -> bool:
    c = get_client()
    if c is None:
        return False
    try:
        raw = c.get(prefix + ip)
        return int(raw or 0) >= L.LOGIN_RATE_LIMIT
    except Exception:
        return False


def _record_failure(prefix: str, ip: str) -> int:
    c = get_client()
    if c is None:
        return 0
    try:
        key = prefix + ip
        n = c.incr(key)
        if n == 1:
            c.expire(key, L.LOGIN_RATE_WINDOW)
        return int(n)
    except Exception:
        return 0


def login_rate_limited(ip: str) -> bool:
    return _rate_limited(LOGIN_RATE_PREFIX, ip)


def record_login_failure(ip: str) -> int:
    return _record_failure(LOGIN_RATE_PREFIX, ip)


def register_rate_limited(ip: str) -> bool:
    return _rate_limited(REGISTER_RATE_PREFIX, ip)


def record_register_failure(ip: str) -> int:
    return _record_failure(REGISTER_RATE_PREFIX, ip)


def create_session(
    response: Response,
    request: Request,
    username: str,
    *,
    user_id: int | None = None,
) -> dict[str, Any]:
    c = get_client()
    if c is None:
        raise HTTPException(status_code=503, detail="会话服务暂不可用，请稍后重试")
    if user_id is None:
        with SessionLocal() as db:
            if username.lower() == legacy_username().lower():
                u = ensure_legacy_user(db)
                db.commit()
                db.refresh(u)
            else:
                u = db.execute(
                    select(LivermoreUser).where(
                        func.lower(LivermoreUser.username) == username.lower()
                    )
                ).scalar_one_or_none()
            if u is None or not u.is_active:
                raise HTTPException(status_code=401, detail="账号不存在或已停用")
            user_id = int(u.id)
            username = u.username
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    now = time.time()
    payload = {
        "user_id": int(user_id),
        "username": username,
        "csrf": csrf,
        "created_at": now,
        "expires_at": now + L.SESSION_TTL,
    }
    try:
        c.set(_token_key(token), json.dumps(payload), ex=L.SESSION_TTL)
    except Exception:
        raise HTTPException(status_code=503, detail="会话服务暂不可用，请稍后重试")
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=L.SESSION_TTL,
        httponly=True,
        samesite="lax",
        path="/livermore",
        secure=request.url.scheme == "https",
    )
    return payload


def read_session(request: Request) -> dict[str, Any] | None:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    c = get_client()
    if c is None:
        return None
    tkey = _token_key(token)
    try:
        raw = c.get(tkey)
        if not raw:
            return None
        payload = json.loads(raw)
        if payload.get("expires_at", 0) < time.time():
            c.delete(tkey)
            return None
        uid = payload.get("user_id")
        with SessionLocal() as db:
            if uid is not None:
                user = db.get(LivermoreUser, int(uid))
            else:
                # 兼容升级前仅存 username 的旧 Redis 会话
                uname = str(payload.get("username") or "").strip()
                if not uname:
                    user = None
                elif uname.lower() == legacy_username().lower():
                    user = ensure_legacy_user(db)
                    db.commit()
                    db.refresh(user)
                else:
                    user = db.execute(
                        select(LivermoreUser).where(
                            func.lower(LivermoreUser.username) == uname.lower()
                        )
                    ).scalar_one_or_none()
            if user is None or not user.is_active:
                c.delete(tkey)
                return None
            payload["user_id"] = int(user.id)
            payload["username"] = user.username
            payload["role"] = "admin" if is_admin_account(user) else "user"
            payload["usage"] = usage_dict(user)
        payload["_token_key"] = tkey
        return payload
    except Exception:
        return None


def destroy_session(request: Request, response: Response) -> None:
    token = request.cookies.get(COOKIE_NAME)
    c = get_client()
    if token and c is not None:
        try:
            c.delete(_token_key(token))
        except Exception:
            pass
    response.delete_cookie(COOKIE_NAME, path="/livermore")


def require_session(request: Request) -> dict[str, Any]:
    session = read_session(request)
    if session is None:
        raise HTTPException(status_code=401, detail="未登录或会话已过期，请重新登录")
    return session


def require_admin(request: Request) -> dict[str, Any]:
    session = require_session(request)
    if session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可访问")
    return session


def require_user(request: Request) -> dict[str, Any]:
    """业务会话：管理员账号不进入业务接口，避免管理员产生业务数据。"""
    session = require_session(request)
    if session.get("role") == "admin":
        raise HTTPException(status_code=403, detail="管理员账号请使用管理页面")
    return session


def require_csrf(request: Request, session: dict[str, Any]) -> None:
    token = request.headers.get(CSRF_HEADER)
    if not token or not hmac.compare_digest(token, session.get("csrf", "")):
        raise HTTPException(status_code=403, detail="缺少或无效的 CSRF 令牌，请刷新页面后重试")
    origin = request.headers.get("origin")
    if origin:
        if origin == "null":
            raise HTTPException(status_code=403, detail="跨站请求被拒绝")
        from urllib.parse import urlsplit

        o = urlsplit(origin)
        host = request.headers.get("host", "")
        if o.netloc and o.netloc != host:
            raise HTTPException(status_code=403, detail="跨站请求被拒绝")
