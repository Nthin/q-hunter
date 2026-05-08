"""沪深主板股票代码与名称只读查询。"""
from __future__ import annotations

from fastapi import APIRouter

from app.services.data.akshare_provider import AkshareProvider
from app.services.strategy_runtime import (
    MAIN_BOARD_ALLOWLIST,
    classify_board,
    extract_stock_entries,
)

router = APIRouter(prefix="/universe", tags=["universe"])


@router.get("/stock-names")
def list_main_board_stock_names() -> dict:
    """返回沪深主板股票 code+name 列表，供前端做代码→中文名展示。"""
    provider = AkshareProvider()
    result = provider.security_master.get_stock_list()
    items: list[dict[str, str]] = []
    if result.available and result.data is not None:
        for code, name in extract_stock_entries(result.data):
            board = classify_board(code)
            if board in MAIN_BOARD_ALLOWLIST:
                items.append({"code": code, "name": name or "", "board": board or ""})
    return {"items": items, "total": len(items)}
