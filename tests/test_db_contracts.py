"""原生 INSERT 列级契约（九轮评审 P2-⑤ 建议①）。

ORM `default=` 是 Python 侧默认值，对 ``text()`` 原生 INSERT 无效；凡
「NOT NULL 且无 server_default」列必须出现在每个原生 INSERT 的列清单里。

本测试把第八轮 P0（checkpoint ``created_at`` 缺列）与第九轮 P1
（``daily_basic_snapshots.fetched_at`` / ``minute_bars.cached_at`` 缺列）
这类缺陷一次性钉死：扫描全 ``app/`` 的 ``INSERT INTO <table> (…)`` 列清单，
与 ORM 表比对。缺陷落在既有测试路径（conftest 用 ``create_all`` 建库）之外的
原生 SQL 也会被这里抓到。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.db.models import Base

_INSERT_RE = re.compile(
    r"INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*([^)]+?)\s*\)",
    re.I | re.S,
)


def _scan_native_inserts() -> dict[str, list[tuple[str, set[str]]]]:
    """扫描 app/ 全部原生 INSERT 的列清单，按表名聚合。"""
    found: dict[str, list[tuple[str, set[str]]]] = {}
    for py in sorted(Path("app").rglob("*.py")):
        text = py.read_text()
        for m in _INSERT_RE.finditer(text):
            table = m.group(1).lower()
            cols = {c.strip() for c in m.group(2).split(",") if c.strip()}
            found.setdefault(table, []).append((str(py), cols))
    return found


_NATIVE_INSERTS = _scan_native_inserts()


@pytest.mark.parametrize("table_name", sorted(Base.metadata.tables))
def test_native_inserts_cover_not_null_columns(table_name: str) -> None:
    """每个原生 INSERT 必须覆盖该表所有「NOT NULL 且无 server_default」列。"""
    table = Base.metadata.tables[table_name]
    required = {
        c.name
        for c in table.columns
        if not c.nullable
        and c.server_default is None
        # 自增主键由 DB 分配，原生 INSERT 不写 id 是正确做法，排除
        and not (c.primary_key and c.autoincrement)
    }
    if not required:
        return  # 该表无原生 INSERT 必需列
    inserts = _NATIVE_INSERTS.get(table_name)
    if not inserts:
        return  # 该表全部走 ORM 写入，无原生 INSERT
    problems = []
    for path, cols in inserts:
        missing = required - cols
        if missing:
            problems.append(f"{path}: 缺列 {sorted(missing)}")
    assert not problems, "\n".join(problems)
