"""证券名称归一与 ST 判定（目录搜索与目录过滤共用，plan §3.2）。"""

from __future__ import annotations

import re
import unicodedata

from app.domain.livermore.stock_engine import is_st_or_delisted

_WS = re.compile(r"\s+")


def name_key(name: str | None) -> str:
    """NFKC 全角转半角、去全部空白、大写。仅用于搜索匹配，显示名保持目录原值。"""
    if not name:
        return ""
    return _WS.sub("", unicodedata.normalize("NFKC", name)).upper()


def is_risk_name(name: str | None) -> bool:
    """目录“隐藏 ST/退”：直接复用引擎判定，保证与筛选结果同一口径，不另写第二份规则。"""
    return is_st_or_delisted(name or "")
