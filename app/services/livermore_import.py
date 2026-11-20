"""TXT 名单统一解析（plan §3.3）：后端唯一解析口径，前端不自创规则。

UTF-8(BOM)/GB18030/GBK 严格解码；忽略空行与 # 注释；支持换行/逗号/
中文逗号/分号/顿号/空白分隔；完整代码写法（含 SHSE.600000），不从任意
文本截取六位数字；交易所后缀与目录不符必须报错，不抹掉后缀自动通过。
"""

from __future__ import annotations

import re
from typing import Any

from app.services.livermore_catalog import classify_stock, fund_exchange

_TOKEN_SPLIT = re.compile(r"[,;，、\s]+")
_FULL_CODE = re.compile(
    r"^(?:(SHSE|SZSE|SH|SZ)[.:]?|(沪|深))?(\d{6})(?:[.:](SH|SZ|SS))?$"
)


def decode_text(raw: bytes) -> str | None:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def normalize_token(token: str) -> tuple[str | None, str] | None:
    """返回 (交易所提示或None, 六位代码)；无法识别返回 None。"""
    s = token.strip().upper().replace(" ", "").lstrip("\ufeff")
    s = s.replace("。", ".").replace("．", ".").replace("：", ".")
    if not s:
        return None
    m = _FULL_CODE.match(s)
    if not m:
        return None
    prefix, cn_prefix, code, suffix = m.group(1), m.group(2), m.group(3), m.group(4)
    hint = None
    if prefix in ("SH", "SHSE") or cn_prefix == "沪":
        hint = "SHSE"
    elif prefix in ("SZ", "SZSE") or cn_prefix == "深":
        hint = "SZSE"
    if suffix in ("SH", "SS"):
        if hint and hint != "SHSE":
            return None
        hint = "SHSE"
    elif suffix == "SZ":
        if hint and hint != "SZSE":
            return None
        hint = "SZSE"
    return hint, code


def parse_items(text: str, kind: str, max_items: int) -> dict[str, Any]:
    """解析为带行号/原文的项列表；不做目录核对（由服务层完成）。"""
    items: list[dict] = []
    truncated = False
    for line_no, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.split("#", 1)[0]
        for token in _TOKEN_SPLIT.split(line):
            token = token.strip().strip('"').strip("'")
            if not token:
                continue
            if len(items) >= max_items:
                truncated = True
                break
            parsed = normalize_token(token)
            if parsed is None:
                items.append({"raw": token, "line": line_no, "hint": None,
                              "code": None, "format_ok": False})
            else:
                hint, code = parsed
                items.append({"raw": token, "line": line_no, "hint": hint,
                              "code": code, "format_ok": True})
        if truncated:
            break
    return {"items": items, "truncated": truncated}


def resolve_exchange(kind: str, hint: str | None, code: str) -> str | None:
    """无交易所提示时按代码段推断；有提示时保留待目录校验。"""
    if hint:
        return hint
    if kind == "stock":
        cls = classify_stock(code)
        return cls[0] if cls else None
    return fund_exchange(code)