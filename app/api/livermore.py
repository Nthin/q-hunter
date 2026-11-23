"""独立 /livermore/api 路由（plan §6.4）：业务接口统一认证 + CSRF + 用户隔离，所有同步 I/O 走线程池避免阻塞主站事件循环。"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from app.services import livermore_admin as admin_svc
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
    session = auth.require_user(request)
    auth.require_csrf(request, session)
    return session


def _admin_mutating(request: Request) -> dict:
    session = auth.require_admin(request)
    auth.require_csrf(request, session)
    return session


def _auth_payload(user: dict, csrf: str) -> dict:
    return {
        "authenticated": True,
        "user_id": user["id"],
        "username": user["username"],
        "role": user.get("role", "user"),
        "usage": user.get("usage"),
        "csrf": csrf,
        "expires_in": L.SESSION_TTL,
        "limits": L.BUSINESS_LIMITS,
    }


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
        return _auth_payload(user, payload["csrf"])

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
        return _auth_payload(user, payload["csrf"])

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
            "role": session.get("role", "user"),
            "usage": session.get("usage"),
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
    hide_risk: bool = False,
    index_code: str = "",
    page: int = 1,
):
    if kind not in ("stock", "etf"):
        return JSONResponse(
            status_code=422, content={"detail": "kind 必须是 stock 或 etf"}
        )
    if index_code and index_code not in _catalog().INDEXES:
        return JSONResponse(status_code=422, content={"detail": "不支持的指数"})

    def _do_search():
        auth.require_user(request)
        return _catalog().search(
            kind,
            query=query,
            exchange=exchange,
            board=board,
            include_lof=include_lof,
            hide_risk=hide_risk,
            index_code=index_code,
            page=page,
        )

    try:
        return await run_in_threadpool(_do_search)
    except RuntimeError:
        return JSONResponse(
            status_code=503, content={"detail": "指数成分暂不可用，请稍后重试"}
        )
    except ServiceError as exc:
        return _err(exc)


@router.get("/catalog/indexes")
async def catalog_indexes(request: Request):
    await run_in_threadpool(auth.require_user, request)
    return {"items": [{"code": k, "name": v} for k, v in _catalog().INDEXES.items()]}


@router.post("/pools/{kind}/add-filtered")
async def pool_add_filtered(request: Request, kind: str):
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
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON 对象"})
    expected = body.get("expected_version")
    if not isinstance(expected, int) or isinstance(expected, bool):
        return JSONResponse(status_code=422, content={"detail": "需要整数 expected_version"})
    index_code = str(body.get("index_code") or "")
    if index_code and index_code not in _catalog().INDEXES:
        return JSONResponse(status_code=422, content={"detail": "不支持的指数"})
    try:
        return await run_in_threadpool(
            lambda: _svc().add_catalog_filtered(
                session["user_id"],
                kind,
                expected,
                query=str(body.get("query") or ""),
                exchange=str(body.get("exchange") or ""),
                board=str(body.get("board") or ""),
                include_lof=bool(body.get("include_lof")),
                hide_risk=bool(body.get("hide_risk")),
                index_code=index_code,
            )
        )
    except ServiceError as exc:
        return _err(exc)


@router.get("/catalog/info")
async def catalog_info(request: Request, kind: str = "stock"):
    def _do_info():
        auth.require_user(request)
        return _catalog().catalog_info(kind)

    return await run_in_threadpool(_do_info)


@router.get("/templates/{kind}")
async def template(request: Request, kind: str):
    await run_in_threadpool(auth.require_user, request)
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
        session = auth.require_user(request)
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
async def import_preview(
    request: Request, kind: str = "stock", target: str = "work", full: bool = False
):
    session = await run_in_threadpool(_mutating, request)
    if kind not in ("stock", "etf"):
        return JSONResponse(
            status_code=422, content={"detail": "kind 必须是 stock 或 etf"}
        )
    raw = await request.body()
    try:
        return await run_in_threadpool(
            lambda: _svc().preview_import(session, kind, raw, target=target, full=full)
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
    select_all = bool(body.get("select_all"))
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
                session, preview_id, selected, target, expected, select_all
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
        session = auth.require_user(request)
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
        session = auth.require_user(request)
        return _svc().get_run(session["user_id"], run_id)

    try:
        return await run_in_threadpool(_do_get)
    except ServiceError as exc:
        return _err(exc)


@router.get("/runs/{run_id}/diagnosis")
async def run_diagnosis(request: Request, run_id: int):
    def _do_diag():
        session = auth.require_user(request)
        return _svc().run_diagnosis(session["user_id"], run_id)

    try:
        return await run_in_threadpool(_do_diag)
    except ServiceError as exc:
        return _err(exc)


@router.get("/data-day")
async def data_day(request: Request):
    def _do_dd():
        auth.require_user(request)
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
    max_fail: int | None = None,
    sort: str = "",
    order: str = "asc",
    page: int = 1,
    page_size: int = 50,
):
    if order not in ("asc", "desc"):
        return JSONResponse(status_code=422, content={"detail": "order 必须是 asc 或 desc"})

    def _do_results():
        session = auth.require_user(request)
        return _svc().run_results(
            session["user_id"],
            run_id,
            outcome=outcome,
            reason=reason,
            rule_id=rule_id,
            failed_rule=failed_rule,
            max_fail=max_fail,
            sort=sort,
            order=order,
            page=page,
            page_size=min(max(page_size, 1), 200),
        )

    try:
        return await run_in_threadpool(_do_results)
    except ServiceError as exc:
        return _err(exc)


@router.get("/runs/{run_id}/compare")
async def run_compare(request: Request, run_id: int):
    def _do():
        session = auth.require_user(request)
        return _svc().compare_run(session["user_id"], run_id)

    try:
        return await run_in_threadpool(_do)
    except ServiceError as exc:
        return _err(exc)


@router.get("/runs/{run_id}/chart")
async def run_chart(request: Request, run_id: int, exchange: str, code: str):
    def _do():
        session = auth.require_user(request)
        return _svc().result_chart(session["user_id"], run_id, exchange, code)

    try:
        return await run_in_threadpool(_do)
    except ServiceError as exc:
        return _err(exc)


@router.post("/runs/{run_id}/rerun", status_code=202)
async def run_rerun(request: Request, run_id: int):
    session = await run_in_threadpool(_mutating, request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON"})
    request_key = str((body or {}).get("request_key") or "") if isinstance(body, dict) else ""
    if not request_key or len(request_key) > 64:
        return JSONResponse(status_code=422, content={"detail": "需要合法的 request_key"})
    try:
        run, reused = await run_in_threadpool(
            _svc().create_rerun, session["user_id"], run_id, request_key
        )
        return JSONResponse(status_code=202, content={"run": run, "reused": reused})
    except ServiceError as exc:
        return _err(exc)


@router.get("/runs/{run_id}/export")
async def run_export(request: Request, run_id: int):
    def _do_export():
        session = auth.require_user(request)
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
        session = auth.require_user(request)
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
        session = auth.require_user(request)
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


# ---------------- 管理员（仅 admin-lm） ----------------


async def _json_body(request: Request) -> dict | JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=422, content={"detail": "请求体必须是 JSON 对象"})
    return body


@router.get("/admin/overview")
async def admin_overview(request: Request):
    def _do():
        auth.require_admin(request)
        return admin_svc.overview()

    return await run_in_threadpool(_do)


@router.get("/admin/invites")
async def admin_list_invites(request: Request, status: str = "", query: str = "", page: int = 1):
    def _do():
        auth.require_admin(request)
        return admin_svc.list_invites(status=status, query=query, page=page)

    return await run_in_threadpool(_do)


@router.post("/admin/invites", status_code=201)
async def admin_create_invites(request: Request):
    await run_in_threadpool(_admin_mutating, request)
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    try:
        return await run_in_threadpool(admin_svc.create_invites, body)
    except ServiceError as exc:
        return _err(exc)


@router.post("/admin/invites/{invite_id}/revoke")
async def admin_revoke_invite(request: Request, invite_id: int):
    await run_in_threadpool(_admin_mutating, request)
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    try:
        return await run_in_threadpool(
            lambda: admin_svc.revoke_invite(invite_id, block_users=bool(body.get("block_users")))
        )
    except ServiceError as exc:
        return _err(exc)


@router.post("/admin/invites/{invite_id}/restore")
async def admin_restore_invite(request: Request, invite_id: int):
    await run_in_threadpool(_admin_mutating, request)
    try:
        return await run_in_threadpool(admin_svc.restore_invite, invite_id)
    except ServiceError as exc:
        return _err(exc)


@router.get("/admin/users")
async def admin_list_users(
    request: Request,
    query: str = "",
    invite_id: int | None = None,
    status: str = "",
    account_type: str = "",
    page: int = 1,
):
    def _do():
        auth.require_admin(request)
        return admin_svc.list_users(
            query=query, invite_id=invite_id, status=status, account_type=account_type, page=page
        )

    return await run_in_threadpool(_do)


@router.get("/admin/users/{user_id}/runs")
async def admin_user_runs(request: Request, user_id: int, page: int = 1):
    def _do():
        auth.require_admin(request)
        return admin_svc.user_runs(user_id, page=page)

    try:
        return await run_in_threadpool(_do)
    except ServiceError as exc:
        return _err(exc)


@router.post("/admin/users/{user_id}/block")
async def admin_block_user(request: Request, user_id: int):
    await run_in_threadpool(_admin_mutating, request)
    try:
        return await run_in_threadpool(admin_svc.block_user, user_id)
    except ServiceError as exc:
        return _err(exc)


@router.post("/admin/users/{user_id}/unblock")
async def admin_unblock_user(request: Request, user_id: int):
    await run_in_threadpool(_admin_mutating, request)
    try:
        return await run_in_threadpool(admin_svc.unblock_user, user_id)
    except ServiceError as exc:
        return _err(exc)


@router.patch("/admin/users/{user_id}/quota")
async def admin_set_quota(request: Request, user_id: int):
    await run_in_threadpool(_admin_mutating, request)
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    try:
        return await run_in_threadpool(admin_svc.set_quota, user_id, body)
    except ServiceError as exc:
        return _err(exc)
