# Windows GM Bridge Migration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:
> executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将 `gmtrade_bridge` 迁移为运行在 Windows 掘金终端本机，并一次性暴露已验证可用的 GM 只读数据查询 HTTP
API，同时保持现有账户/订单桥接契约稳定。

**Architecture:** 保留现有 FastAPI bridge 对外契约，把 `main.py` 中混杂的 GM 查询能力下沉到单独的 query
executor/registry，Windows 本机只连 `127.0.0.1:7001`，服务器继续只访问 bridge HTTP 地址。Q Hunter 侧通过扩展
`BridgeAdapter` 获得新增数据接口访问能力，不强制业务层一次性切换。

**Tech Stack:** Python 3.13、FastAPI、Pydantic、requests、GM SDK (`gm.api` / `gmtrade`)

---

## 0. 约束与文件结构

### 0.1 约束

1. 仓库当前**无自动化测试套件**，且仓库约定**不要新增测试文件**；本计划仅使用手工 HTTP 验证和 `lsp_diagnostics`。
2. 不新增 subscribe/WebSocket/SSE。
3. 不提交 git，除非用户后续显式要求。
4. 对现有 `/health`、`/terminal/health`、`/account`、`/orders`、`/orders/query` 保持兼容。

### 0.2 文件结构

**Create:**

- `gmtrade_bridge/__init__.py`
    - 明确 `gmtrade_bridge` 作为包存在，降低 Windows 下 `uvicorn gmtrade_bridge.main:app` 与同目录模块导入的不确定性。
- `gmtrade_bridge/query_executor.py`
    - 承载 `gm.api` 只读查询导入、配置装配、允许方法注册、统一执行、错误映射、JSON-safe 序列化。

**Modify:**

- `gmtrade_bridge/main.py`
    - 保留 FastAPI app 和现有订单/账户链路；接入 `query_executor.py`，新增只读查询路由，尽量减少新逻辑继续堆叠在本文件。
- `gmtrade_bridge/bridge_config.json`
    - 默认切到 Windows 本机终端模式：`127.0.0.1:7001` + `terminal_enabled=true` + `terminal_mode=local`。
- `app/services/bridge_adapter.py`
    - 增加对新增 bridge 只读接口的封装方法，保留现有方法不变。

**Optional Modify (仅当实际需要):**

- `gmtrade_bridge/requirements.txt`
    - 只有在确认当前依赖声明不足以支持 Windows 直接启动时才修改；若现状已满足，则保持不变。
- `app/services/data/realtime_market.py`
    - 仅在确认能直接受益且改动很小的前提下，预留对新增 bridge 查询接口的接入点；否则本轮不动。

---

### Task 1: 固化 Windows 本机运行默认配置

**Files:**

- Create: `gmtrade_bridge/__init__.py`
- Modify: `gmtrade_bridge/bridge_config.json`

- [ ] **Step 1: 新增包标记文件，稳定模块导入路径**

```python
# gmtrade_bridge/__init__.py
"""gmtrade_bridge package."""
```

- [ ] **Step 2: 将 bridge 默认配置切到 Windows 本机模式**

把 `gmtrade_bridge/bridge_config.json` 改成：

```json
{
  "terminal_enabled": true,
  "serv_addr": "127.0.0.1:7001",
  "strategy_id": "4864d584-28cb-11f1-bcdd-5254003db0a5",
  "terminal_mode": "local",
  "quote_cache_ttl_seconds": 3.0,
  "quote_timeout_seconds": 5.0,
  "allow_submit_without_quote_validation": true,
  "default_sec_type1": 1010
}
```

- [ ] **Step 3: 手工验证配置文件已切到本机模式**

Run:

```bash
python - <<'PY'
import json
from pathlib import Path
path = Path('gmtrade_bridge/bridge_config.json')
print(json.loads(path.read_text(encoding='utf-8')))
PY
```

Expected:

```text
输出中的 terminal_enabled=True、serv_addr=127.0.0.1:7001、terminal_mode=local
```

---

### Task 2: 抽出 GM 只读查询统一执行器

**Files:**

- Create: `gmtrade_bridge/query_executor.py`
- Modify: `gmtrade_bridge/main.py`

- [ ] **Step 1: 在新文件中整理只读查询允许列表和统一执行入口**

在 `gmtrade_bridge/query_executor.py` 实现以下骨架：

```python
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from enum import Enum
from typing import Any


def import_gmquote() -> Any:
    from importlib import import_module

    for module_path in ("gm.api", "gm"):
        try:
            return import_module(module_path)
        except ImportError:
            continue
    raise ImportError("No gm quote module found")


def to_json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return to_json_safe(value.value)
    if isinstance(value, dict):
        return {str(k): to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_json_safe(item) for item in value]
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return to_json_safe(value.to_dict())
    if hasattr(value, "__dict__"):
        return {
            str(key): to_json_safe(val)
            for key, val in vars(value).items()
            if not key.startswith("_") and not callable(val)
        }
    return str(value)


def build_query_response(*, function: str, params: dict[str, Any], value: Any) -> dict[str, Any]:
    data = to_json_safe(value)
    if isinstance(data, list):
        return {
            "provider": "gm",
            "function": function,
            "params": params,
            "items": data,
            "count": len(data),
            "ts": datetime.now().isoformat(),
        }
    return {
        "provider": "gm",
        "function": function,
        "params": params,
        "item": data,
        "count": 0 if data in (None, {}) else 1,
        "ts": datetime.now().isoformat(),
    }
```

- [ ] **Step 2: 在同一文件中实现受控 registry，覆盖探针成功的方法**

继续在 `gmtrade_bridge/query_executor.py` 定义注册表和方法包装：

```python
def build_allowed_queries(gm: Any) -> dict[str, Callable[..., Any]]:
    return {
        "current_price": lambda *, symbol: gm.current_price(symbol),
        "current": lambda *, symbol: gm.current(symbol),
        "history": lambda **kwargs: gm.history(**kwargs),
        "history_n": lambda **kwargs: gm.history_n(**kwargs),
        "get_history_symbol": lambda **kwargs: gm.get_history_symbol(**kwargs),
        "get_trading_dates": lambda *, exchange, start_date, end_date: gm.get_trading_dates(exchange, start_date, end_date),
        "get_instrumentinfos": lambda *, symbols, df=False: gm.get_instrumentinfos(symbols=symbols, df=df),
        "stk_get_index_constituents": lambda *, index_symbol: gm.stk_get_index_constituents(index_symbol),
    }


def execute_query(*, token: str, serv_addr: str, function: str, params: dict[str, Any]) -> dict[str, Any]:
    gm = import_gmquote()
    gm.set_token(token)
    gm.set_serv_addr(serv_addr)
    allowed = build_allowed_queries(gm)
    handler = allowed[function]
    value = handler(**params)
    return build_query_response(function=function, params=params, value=value)
```

- [ ] **Step 3: 在 `main.py` 中把只读查询错误映射统一收口**

在 `gmtrade_bridge/main.py` 引入一个小包装函数，统一把 GM 错误映射到 HTTP 错误：

```python
def _execute_gm_query_http(token: str, config: BridgeRuntimeConfig, function: str, params: dict[str, Any]) -> dict[str, Any]:
    try:
        return execute_query(
            token=token,
            serv_addr=str(config.serv_addr or ""),
            function=function,
            params=params,
        )
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=f"Unsupported gm query function: {function}") from exc
    except Exception as exc:
        text = str(exc)
        if "无法连接到终端服务" in text:
            raise HTTPException(
                status_code=502,
                detail={
                    "function": function,
                    "serv_addr": config.serv_addr,
                    "terminal_mode": config.terminal_mode,
                    "message": text,
                },
            ) from exc
        if "无权限" in text:
            raise HTTPException(status_code=403, detail=text) from exc
        if "不支持的服务" in text:
            raise HTTPException(status_code=501, detail=text) from exc
        raise HTTPException(status_code=502, detail=text) from exc
```

- [ ] **Step 4: 手工验证模块可被导入**

Run:

```bash
python - <<'PY'
from gmtrade_bridge.query_executor import build_query_response
print(build_query_response(function='current_price', params={'symbol': 'SHSE.600000'}, value=[{'price': 9.89}]))
PY
```

Expected:

```text
输出包含 provider/function/params/items/count/ts
```

---

### Task 3: 新增只读查询 HTTP 路由并保持现有路由稳定

**Files:**

- Modify: `gmtrade_bridge/main.py`

- [ ] **Step 1: 在 `main.py` 顶部引入 query executor**

新增导入：

```python
from gmtrade_bridge.query_executor import execute_query
```

若相对导入在当前启动方式下更稳定，可改为：

```python
from .query_executor import execute_query
```

但最终必须保证 `uvicorn gmtrade_bridge.main:app` 可正常启动。

- [ ] **Step 2: 为每个探针成功方法注册独立的 GET 路由**

在 `main.py` 中新增这些路由函数：

```python
@app.get('/market/current-price')
def market_current_price(symbol: str = Query(..., min_length=1), authorization: str | None = Header(None)):
    token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    if config_error:
        raise HTTPException(status_code=503, detail=config_error)
    return _execute_gm_query_http(
        token,
        config,
        'current_price',
        {'symbol': _normalize_gm_symbol(symbol)},
    )


@app.get('/market/current')
def market_current(symbol: str = Query(..., min_length=1), authorization: str | None = Header(None)):
    token = _extract_token(authorization)
    config, config_error = _load_bridge_runtime_config()
    if config_error:
        raise HTTPException(status_code=503, detail=config_error)
    return _execute_gm_query_http(
        token,
        config,
        'current',
        {'symbol': _normalize_gm_symbol(symbol)},
    )
```

按同样模式继续补：

```python
GET /market/history
GET /market/history-n
GET /instruments/history-symbol
GET /instruments/trading-dates
GET /instruments/info
GET /indices/constituents
```

参数要求：

```text
/market/history      -> symbol, frequency, start_time, end_time, adjust=None, df=False
/market/history-n    -> symbol, frequency, count, end_time, adjust=None, df=False
/instruments/history-symbol -> symbol, start_date, end_date, df=False
/instruments/trading-dates  -> exchange, start_date, end_date
/instruments/info           -> symbols, df=False
/indices/constituents       -> index_symbol
```

- [ ] **Step 3: 保留现有 `/quotes/snapshot` 不变，不用新路由替换旧行为**

检查 `main.py` 中这段路由仍保留：

```python
@app.get('/quotes/snapshot')
def quotes_snapshot(...):
    ...
```

不要把旧接口重定向到新路由，避免引入不必要回归。

- [ ] **Step 4: 手工启动 bridge 并验证路由注册成功**

Run:

```bash
uvicorn gmtrade_bridge.main:app --host 127.0.0.1 --port 4400
```

Expected:

```text
服务启动成功，无 ImportError / syntax error / duplicate route error
```

- [ ] **Step 5: 手工验证至少 3 个新增路由**

Run:

```bash
curl -H "Authorization: Bearer $GM_TOKEN" "http://127.0.0.1:4400/market/current-price?symbol=SHSE.600000"
curl -H "Authorization: Bearer $GM_TOKEN" "http://127.0.0.1:4400/market/current?symbol=SHSE.600000"
curl -H "Authorization: Bearer $GM_TOKEN" "http://127.0.0.1:4400/instruments/trading-dates?exchange=SHSE&start_date=2026-04-01&end_date=2026-04-10"
```

Expected:

```text
HTTP 200，返回 JSON，且包含 provider/function/params/count
```

---

### Task 4: 扩展 Q Hunter 的 BridgeAdapter

**Files:**

- Modify: `app/services/bridge_adapter.py`

- [ ] **Step 1: 提取一个内部 GET 帮助函数，避免新增方法重复 requests 逻辑**

在 `BridgeAdapter` 中增加类似方法：

```python
def _get_json(self, path: str, *, params: dict[str, Any], timeout: int) -> dict[str, Any] | None:
    try:
        resp = requests.get(
            f"{self.base_url}{path}",
            params=params,
            headers=self._headers,
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        logger.warning("bridge GET %s failed: %s", path, exc)
        return None
```

- [ ] **Step 2: 为新增只读接口增加 adapter 方法**

在 `BridgeAdapter` 中补这些方法：

```python
def get_market_current_price(self, symbol: str) -> dict[str, Any] | None: ...
def get_market_current(self, symbol: str) -> dict[str, Any] | None: ...
def get_market_history(self, *, symbol: str, frequency: str, start_time: str, end_time: str, adjust: str | None = None, df: bool = False) -> dict[str, Any] | None: ...
def get_market_history_n(self, *, symbol: str, frequency: str, count: int, end_time: str, adjust: str | None = None, df: bool = False) -> dict[str, Any] | None: ...
def get_history_symbol(self, *, symbol: str, start_date: str, end_date: str, df: bool = False) -> dict[str, Any] | None: ...
def get_trading_dates(self, *, exchange: str, start_date: str, end_date: str) -> dict[str, Any] | None: ...
def get_instrumentinfos(self, *, symbols: str, df: bool = False) -> dict[str, Any] | None: ...
def get_index_constituents(self, index_symbol: str) -> dict[str, Any] | None: ...
```

这些方法内部统一走 `_get_json(...)`，并对 symbol/index_symbol 使用已有 `_to_gm_symbol()` 做格式归一化。

- [ ] **Step 3: 保持现有方法签名不变**

确认以下方法仍可用，且没有行为变化：

```python
health_check()
terminal_health()
place_order(...)
get_order(...)
list_positions()
get_account_snapshot()
get_quote_snapshot(...)
```

- [ ] **Step 4: 手工验证 adapter 至少能打通 2 个新增接口**

Run:

```bash
python - <<'PY'
import os
from app.services.bridge_adapter import BridgeAdapter

adapter = BridgeAdapter(
    base_url='http://127.0.0.1:4400',
    bearer_token=os.environ['GM_TOKEN'],
    account_id='dummy',
)
print(adapter.get_market_current_price('600000'))
print(adapter.get_trading_dates(exchange='SHSE', start_date='2026-04-01', end_date='2026-04-10'))
PY
```

Expected:

```text
两个方法都返回 dict 或 None；在 bridge 正常运行且 token 有效时应返回 dict
```

---

### Task 5: 做最小集成回归与 Windows 启动验收

**Files:**

- Modify: `gmtrade_bridge/main.py`
- Modify: `app/services/bridge_adapter.py`
- Optional Modify: `gmtrade_bridge/requirements.txt`
- Optional Modify: `app/services/data/realtime_market.py`

- [ ] **Step 1: 若 Windows 直接启动暴露出依赖问题，再最小化调整 requirements**

只有在 `uvicorn gmtrade_bridge.main:app` 在 Windows 环境中因为缺少 FastAPI 运行依赖而失败时，才调整
`gmtrade_bridge/requirements.txt`。保持文件最小形态，例如：

```text
fastapi>=0.100.0
uvicorn[standard]>=0.20.0
pydantic>=2.0.0
```

若现状已足够，**不要为“看起来完整”而额外改它**。

- [ ] **Step 2: 运行 LSP 诊断，先清掉明显语法/类型问题**

对以下文件运行诊断并修复：

```text
gmtrade_bridge/main.py
gmtrade_bridge/query_executor.py
app/services/bridge_adapter.py
```

Expected:

```text
至少没有语法错误、导入错误、重复定义错误
```

- [ ] **Step 3: 验证现有旧接口没有回归**

Run:

```bash
curl -H "Authorization: Bearer $GM_TOKEN" "http://127.0.0.1:4400/health"
curl -H "Authorization: Bearer $GM_TOKEN" "http://127.0.0.1:4400/terminal/health"
curl -H "Authorization: Bearer $GM_TOKEN" "http://127.0.0.1:4400/account?account_id=$GM_ACCOUNT_ID"
curl -H "Authorization: Bearer $GM_TOKEN" "http://127.0.0.1:4400/orders/query?account_id=$GM_ACCOUNT_ID"
```

Expected:

```text
/health 返回 ok；其余接口不出现 500/import/config 回归
```

- [ ] **Step 4: 用探针成功集逐项对照 HTTP 端点**

至少覆盖下列 8 项：

```text
current_price
current
history
history_n
get_history_symbol
get_trading_dates
get_instrumentinfos
stk_get_index_constituents
```

完成标准：

```text
每一项都有对应 HTTP 路由，且在 Windows 本机能得到非 5xx 的合理响应
```

- [ ] **Step 5: 更新服务器配置接回 Windows bridge（不改代码）**

把服务器侧 `.env` 中的 bridge 地址切到 Windows 暴露出来的 HTTP 地址：

```env
GMTRADE_BRIDGE_BASE_URL=$WINDOWS_BRIDGE_BASE_URL
```

并手工验证：

```bash
curl "http://127.0.0.1:8000/api/bridge/health"
```

Expected:

```text
Q Hunter 后端能重新读到 bridge 健康状态；不再依赖 FRP 暴露的 GM 终端端口
```

---

## Self-Review

### Spec coverage

1. Windows 本机部署与 `127.0.0.1:7001` 默认配置 → Task 1
2. query executor/受控 registry/统一错误映射 → Task 2
3. 新增 8 个只读 HTTP 接口 → Task 3
4. Q Hunter `BridgeAdapter` 扩展 → Task 4
5. 现有接口回归与 Windows 验收 → Task 5

### Placeholder scan

已清理占位写法；验证命令统一改为使用现成环境变量或固定本机地址。

### Type consistency

计划中统一使用：

- `execute_query(...)`
- `_execute_gm_query_http(...)`
- `get_market_current_price(...)`
- `get_market_current(...)`
- `get_market_history(...)`
- `get_market_history_n(...)`
- `get_history_symbol(...)`
- `get_trading_dates(...)`
- `get_instrumentinfos(...)`
- `get_index_constituents(...)`

后续实施时不要再改名，避免计划和代码脱节。
