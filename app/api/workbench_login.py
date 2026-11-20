"""主站工作台的页面登录。原有 API 和利弗莫尔路由不使用这个会话。"""

import hashlib
import secrets
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.services.livermore_auth import verify_password
from app.services.livermore_redis import get_client

router = APIRouter(include_in_schema=False)
_PAGES = Path(__file__).resolve().parents[1] / "pages"
_USER = "q-hunter"
_COOKIE = "qh_workbench_session"
_TTL = 24 * 3600
_PRIVATE = {"Cache-Control": "private, no-store", "Vary": "Cookie"}


def _key(token: str) -> str:
    return "q-hunter:workbench:session:" + hashlib.sha256(token.encode()).hexdigest()


def _store():
    client = get_client()
    if client is None:
        raise HTTPException(503, "暂时无法验证登录，请稍后重试")
    return client


def _redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303, headers=_PRIVATE)


def _form(message: str = "", status: int = 200) -> HTMLResponse:
    html = (_PAGES / "login.html").read_text(encoding="utf-8")
    return HTMLResponse(
        html.replace("<!-- login-message -->", message),
        status_code=status,
        headers=_PRIVATE,
    )


@router.get("/")
@router.get("/static/index.html")
def index(request: Request):
    token = request.cookies.get(_COOKIE)
    if token and settings.qhunter_password_hash:
        try:
            if _store().get(_key(token)) == _USER:
                return FileResponse(_PAGES / "index.html", headers=_PRIVATE)
        except RedisError:
            raise HTTPException(503, "暂时无法验证登录，请稍后重试")
    return _redirect("/login")


@router.get("/login")
def login_page():
    return _form()


@router.post("/login")
async def login(request: Request):
    if (
        request.headers.get("content-type", "").split(";", 1)[0]
        != "application/x-www-form-urlencoded"
    ):
        raise HTTPException(415, "请使用登录表单")
    fields = parse_qs((await request.body()).decode("utf-8", errors="replace"))
    return await run_in_threadpool(
        _submit,
        fields.get("username", [""])[0],
        fields.get("password", [""])[0],
        request.url.scheme == "https",
    )


def _submit(username: str, password: str, secure: bool):
    stored = settings.qhunter_password_hash
    if not stored:
        return _form("登录暂不可用，请稍后重试。", 503)
    if username != _USER or not verify_password(password, stored):
        return _form("用户名或密码不正确。", 401)
    token = secrets.token_urlsafe(32)
    try:
        _store().set(_key(token), _USER, ex=_TTL)
    except RedisError:
        return _form("登录暂不可用，请稍后重试。", 503)
    response = _redirect("/")
    response.set_cookie(
        _COOKIE,
        token,
        max_age=_TTL,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    return response


@router.post("/logout")
def logout(request: Request):
    token = request.cookies.get(_COOKIE)
    if token:
        try:
            _store().delete(_key(token))
        except RedisError:
            raise HTTPException(503, "退出失败，请稍后重试")
    response = _redirect("/login")
    response.delete_cookie(_COOKIE, path="/")
    return response
