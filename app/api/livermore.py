"""独立 /livermore/api 路由（plan §6.4）：业务接口统一认证 + CSRF + 用户隔离，所有同步 I/O 走线程池避免阻塞主站事件循环。"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from app.services import livermore_auth as auth
from app.services import livermore_limits as L
from app.services.livermore_runtime import get_runtime
from app.services.livermore_service import ServiceError

logger = logging.getLogger("app.livermore.api")

router = APIRouter(prefix="/livermore/api")

TEMPLATE_DIR = (
    Path(__file__).resolve().parent.parent / "resources" / "livermore" / "templates"
)


def _err(exc: ServiceError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"detail": exc.detail})


def _svc():
    return get_runtime()["service"]


def _catalog():
    return get_runtime()["catalog"]


def _mutating(request: Request) -> dict:
    session = auth.require_session(request)
    auth.require_csrf(request, session)
    return session


# ---------------- 认证与邀请码注册 ----------------


@router.post("/auth/login")
async def login(request: Request, response: Response):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON 对象"})
    username = str(body.get("username") or "")
    password = str(body.get("password") or "")
    ip = request.client.host if request.client else "unknown"

    def _do_login():
        if not auth.has_any_configured_account():
            return JSONResponse(
                status_code=503,
                content={"detail": "利弗莫尔账号尚未配置，请联系部署负责人"},
            )
        if auth.login_rate_limited(ip):
            return JSONResponse(
                status_code=429, content={"detail": "登录尝试过于频繁，请 5 分钟后再试"}
            )
        user = auth.authenticate_user(username, password)
        if user is None:
            n = auth.record_login_failure(ip)
            if n > L.LOGIN_RATE_LIMIT:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "登录尝试过于频繁，请 5 分钟后再试"},
                )
            return JSONResponse(status_code=401, content={"detail": "用户名或密码错误"})
        payload = auth.create_session(
            response, request, user["username"], user_id=user["id"]
        )
        return {
            "authenticated": True,
            "user_id": user["id"],
            "username": user["username"],
            "csrf": payload["csrf"],
            "expires_in": L.SESSION_TTL,
            "limits": L.BUSINESS_LIMITS,
        }

    return await run_in_threadpool(_do_login)


@router.post("/auth/register", status_code=201)
async def register(request: Request, response: Response):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON 对象"})
    username = str(body.get("username") or "")
    password = str(body.get("password") or "")
    invite_code = str(body.get("invite_code") or "")
    ip = request.client.host if request.client else "unknown"

    def _do_register():
        if auth.register_rate_limited(ip):
            return JSONResponse(
                status_code=429,
                content={"detail": "注册尝试过于频繁，请 5 分钟后再试"},
            )
        try:
            user = auth.register_user(username, password, invite_code)
        except auth.AuthError as exc:
            if exc.rate_count:
                n = auth.record_register_failure(ip)
                if n > L.LOGIN_RATE_LIMIT:
                    return JSONResponse(
                        status_code=429,
                        content={"detail": "注册尝试过于频繁，请 5 分钟后再试"},
                    )
            return JSONResponse(status_code=exc.status, content={"detail": exc.detail})
        payload = auth.create_session(
            response, request, user["username"], user_id=user["id"]
        )
        return {
            "authenticated": True,
            "user_id": user["id"],
            "username": user["username"],
            "csrf": payload["csrf"],
            "expires_in": L.SESSION_TTL,
            "limits": L.BUSINESS_LIMITS,
        }

    return await run_in_threadpool(_do_register)


@router.get("/auth/session")
async def session_status(request: Request):
    def _do_session():
        session = auth.read_session(request)
        if session is None:
            return {
                "authenticated": False,
                "account_configured": auth.has_any_configured_account(),
                "limits": L.BUSINESS_LIMITS,
            }
        return {
            "authenticated": True,
            "user_id": session["user_id"],
            "username": session["username"],
            "csrf": session["csrf"],
            "account_configured": True,
            "limits": L.BUSINESS_LIMITS,
        }

    return await run_in_threadpool(_do_session)


@router.post("/auth/logout")
async def logout(request: Request, response: Response):
    def _do_logout():
        session = auth.read_session(request)
        if session is not None:
            auth.require_csrf(request, session)
        auth.destroy_session(request, response)
        return {"authenticated": False}

    return await run_in_threadpool(_do_logout)


# ---------------- 目录 / 模板 ----------------


@router.get("/instruments")
async def instruments(
    request: Request,
    kind: str = "stock",
    query: str = "",
    exchange: str = "",
    board: str = "",
    include_lof: bool = False,
    page: int = 1,
):
    if kind not in ("stock", "etf"):
        return JSONResponse(
            status_code=422, content={"detail": "kind 必须是 stock 或 etf"}
        )

    def _do_search():
        auth.require_session(request)
        return _catalog().search(
            kind,
            query=query,
            exchange=exchange,
            board=board,
            include_lof=include_lof,
            page=page,
        )

    try:
        return await run_in_threadpool(_do_search)
    except ServiceError as exc:
        return _err(exc)


@router.get("/catalog/info")
async def catalog_info(request: Request, kind: str = "stock"):
    def _do_info():
        auth.require_session(request)
        return _catalog().catalog_info(kind)

    return await run_in_threadpool(_do_info)


@router.get("/templates/{kind}")
async def template(request: Request, kind: str):
    await run_in_threadpool(auth.require_session, request)
    if kind not in ("stock", "etf"):
        return JSONResponse(
            status_code=422, content={"detail": "模板类型必须是 stock 或 etf"}
        )
    path = TEMPLATE_DIR / f"{kind}_pool.txt"
    if not path.exists():
        return JSONResponse(status_code=503, content={"detail": "模板文件缺失"})
    return FileResponse(
        path, media_type="text/plain; charset=utf-8", filename=f"{kind}_pool.txt"
    )


# ---------------- 工作池 ----------------


@router.get("/pools/{kind}")
async def get_pool(request: Request, kind: str):
    if kind not in ("stock", "etf"):
        return JSONResponse(
            status_code=422, content={"detail": "池类型必须是 stock 或 etf"}
        )

    def _do_get():
        session = auth.require_session(request)
        return _svc().get_work_pool(session["user_id"], kind)

    return await run_in_threadpool(_do_get)


@router.put("/pools/{kind}/members")
async def put_members(request: Request, kind: str):
    session = await run_in_threadpool(_mutating, request)
    if kind not in ("stock", "etf"):
        return JSONResponse(
            status_code=422, content={"detail": "池类型必须是 stock 或 etf"}
        )
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON"})
    if not isinstance(body, dict):
        return JSONResponse(
            status_code=422, content={"detail": "请求体必须是 JSON 对象"}
        )
    members = body.get("members")
    expected = body.get("expected_version")
    if (
        not isinstance(members, list)
        or not isinstance(expected, int)
        or isinstance(expected, bool)
    ):
        return JSONResponse(
            status_code=422,
            content={"detail": "需要 members 列表与整数 expected_version"},
        )
    keys = []
    for m in members:
        if not isinstance(m, dict) or not m.get("exchange") or not m.get("code"):
            return JSONResponse(
                status_code=422, content={"detail": "成员必须含 exchange 与 code"}
            )
        keys.append((str(m["exchange"]), str(m["code"])))

    def _do_put():
        uid = session["user_id"]
        pool = _svc().ensure_work_pool(uid, kind)
        return _svc().set_members(uid, pool.id, keys, expected)

    try:
        return await run_in_threadpool(_do_put)
    except ServiceError as exc:
        return _err(exc)


# ---------------- 导入 ----------------


@router.post("/imports/preview")
async def import_preview(request: Request, kind: str = "stock", target: str = "work"):
    session = await run_in_threadpool(_mutating, request)
    if kind not in ("stock", "etf"):
        return JSONResponse(
            status_code=422, content={"detail": "kind 必须是 stock 或 etf"}
        )
    raw = await request.body()
    try:
        return await run_in_threadpool(
            lambda: _svc().preview_import(session, kind, raw, target=target)
        )
    except ServiceError as exc:
        return _err(exc)


@router.post("/imports/{preview_id}/confirm")
async def import_confirm(request: Request, preview_id: str):
    session = await run_in_threadpool(_mutating, request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON"})
    if not isinstance(body, dict):
        return JSONResponse(
            status_code=422, content={"detail": "请求体必须是 JSON 对象"}
        )
    selected = body.get("selected")
    target = str(body.get("target") or "work")
    expected = body.get("expected_version")
    if (
        not isinstance(selected, list)
        or not isinstance(expected, int)
        or isinstance(expected, bool)
    ):
        return JSONResponse(
            status_code=422,
            content={"detail": "需要 selected 列表与整数 expected_version"},
        )
    try:
        return await run_in_threadpool(
            lambda: _svc().confirm_import(
                session, preview_id, selected, target, expected
            )
        )
    except ServiceError as exc:
        return _err(exc)


# ---------------- 运行 ----------------


@router.post("/runs", status_code=202)
async def create_run(request: Request):
    session = await run_in_threadpool(_mutating, request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON"})
    if not isinstance(body, dict):
        return JSONResponse(
            status_code=422, content={"detail": "请求体必须是 JSON 对象"}
        )
    pool_ref = str(body.get("pool") or "")
    request_key = str(body.get("request_key") or "")
    if not pool_ref or not request_key:
        return JSONResponse(
            status_code=422, content={"detail": "需要 pool 与 request_key"}
        )
    if len(request_key) > 64:
        return JSONResponse(status_code=422, content={"detail": "request_key 过长"})
    try:
        run, reused = await run_in_threadpool(
            _svc().create_run, session["user_id"], pool_ref, request_key
        )
        return JSONResponse(status_code=202, content={"run": run, "reused": reused})
    except ServiceError as exc:
        return _err(exc)


@router.get("/runs")
async def list_runs(
    request: Request,
    kind: str = "",
    pool_id: int | None = None,
    status: str = "",
    d_from: str = "",
    d_to: str = "",
    page: int = 1,
):
    def _do_list():
        session = auth.require_session(request)
        return _svc().list_runs(
            session["user_id"],
            kind=kind,
            pool_id=pool_id,
            status=status,
            d_from=d_from,
            d_to=d_to,
            page=page,
        )

    try:
        return await run_in_threadpool(_do_list)
    except ServiceError as exc:
        return _err(exc)


@router.get("/runs/{run_id}")
async def get_run(request: Request, run_id: int):
    def _do_get():
        session = auth.require_session(request)
        return _svc().get_run(session["user_id"], run_id)

    try:
        return await run_in_threadpool(_do_get)
    except ServiceError as exc:
        return _err(exc)


@router.get("/runs/{run_id}/diagnosis")
async def run_diagnosis(request: Request, run_id: int):
    def _do_diag():
        session = auth.require_session(request)
        return _svc().run_diagnosis(session["user_id"], run_id)

    try:
        return await run_in_threadpool(_do_diag)
    except ServiceError as exc:
        return _err(exc)


@router.get("/data-day")
async def data_day(request: Request):
    def _do_dd():
        auth.require_session(request)
        return _svc().data_day_preview()

    try:
        return await run_in_threadpool(_do_dd)
    except ServiceError as exc:
        return _err(exc)


@router.get("/runs/{run_id}/results")
async def run_results(
    request: Request,
    run_id: int,
    outcome: str = "",
    reason: str = "",
    rule_id: str = "",
    failed_rule: str = "",
    page: int = 1,
    page_size: int = 50,
):
    def _do_results():
        session = auth.require_session(request)
        return _svc().run_results(
            session["user_id"],
            run_id,
            outcome=outcome,
            reason=reason,
            rule_id=rule_id,
            failed_rule=failed_rule,
            page=page,
            page_size=page_size,
        )

    try:
        return await run_in_threadpool(_do_results)
    except ServiceError as exc:
        return _err(exc)


@router.get("/runs/{run_id}/export")
async def run_export(request: Request, run_id: int):
    def _do_export():
        session = auth.require_session(request)
        return _svc().export_csv(session["user_id"], run_id)

    try:
        data = await run_in_threadpool(_do_export)
    except ServiceError as exc:
        return _err(exc)
    return Response(
        content=data,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="livermore_run_{run_id}.csv"'
        },
    )


@router.post("/runs/{run_id}/cancel")
async def run_cancel(request: Request, run_id: int):
    def _do_cancel():
        session = _mutating(request)
        return _svc().cancel_run(session["user_id"], run_id)

    try:
        return await run_in_threadpool(_do_cancel)
    except ServiceError as exc:
        return _err(exc)


# ---------------- 任务 ----------------


@router.get("/tasks")
async def list_tasks(request: Request):
    def _do_tasks():
        session = auth.require_session(request)
        return {"items": _svc().list_tasks(session["user_id"])}

    return await run_in_threadpool(_do_tasks)


@router.post("/tasks", status_code=201)
async def create_task(request: Request):
    session = await run_in_threadpool(_mutating, request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON"})
    if not isinstance(body, dict):
        return JSONResponse(
            status_code=422, content={"detail": "请求体必须是 JSON 对象"}
        )
    try:
        return await run_in_threadpool(
            _svc().create_task,
            session["user_id"],
            str(body.get("kind") or ""),
            str(body.get("name") or ""),
            str(body.get("cycle") or ""),
        )
    except ServiceError as exc:
        return _err(exc)


@router.get("/tasks/{task_id}")
async def get_task(request: Request, task_id: int):
    def _do_get():
        session = auth.require_session(request)
        return _svc().get_task(session["user_id"], task_id)

    try:
        return await run_in_threadpool(_do_get)
    except ServiceError as exc:
        return _err(exc)


@router.patch("/tasks/{task_id}")
async def patch_task(request: Request, task_id: int):
    session = await run_in_threadpool(_mutating, request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON"})
    if not isinstance(body, dict):
        return JSONResponse(
            status_code=422, content={"detail": "请求体必须是 JSON 对象"}
        )
    try:
        return await run_in_threadpool(
            _svc().patch_task, session["user_id"], task_id, body
        )
    except ServiceError as exc:
        return _err(exc)


@router.delete("/tasks/{task_id}")
async def delete_task(request: Request, task_id: int):
    def _do_delete():
        session = _mutating(request)
        return _svc().archive_task(session["user_id"], task_id)

    try:
        return await run_in_threadpool(_do_delete)
    except ServiceError as exc:
        return _err(exc)
