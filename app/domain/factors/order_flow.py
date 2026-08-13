"""订单流因子：abr / northbound_flow。"""

from __future__ import annotations

from typing import Any, cast

from app.services.data.eastmoney_quote_client import (
    BS_ACTIVE_BUY,
    BS_ACTIVE_SELL,
    BS_NEUTRAL_OR_AUCTION,
)
from app.services.data.provider_base import ProviderStatus

from app.domain.factors.base import (
    FactorContext,
    FactorResult,
    missing,
    unavailable,
    ok_result,
)


def compute_abr(ctx: FactorContext) -> FactorResult:
    """主动买入比 (Active Buy Ratio)：推断主动买量 / 总成交量。

    数据：``FactorContext.tick_data``（由 strategy_runtime 经 TickDataCoordinator 注入）。

    字段契约（StockDB MCP tick，qh 实测 2026-08-02）：
    - 时间列：``time`` / ``datetime`` / ``ts`` / ``date``（支持 ``YYYYMMDDHHMMSS`` 数值）
    - 价格列：``current`` / ``price`` / ``close`` / ``last``
    - 量列：``volume`` / ``vol`` / ``qty``（**必填**；StockDB ``volume`` 为**累计成交量**）
    - 可选五档：``a1_p`` / ``b1_p`` 用于靠档判定

    处理顺序（确定性，禁止数据形态猜测）：
    1. 按时间升序排序；
    2. 量序列固定按累计成交量差分：``diff().clip(lower=0)``，负差分（盘中重置）置 0；
    3. 有五档则靠档，否则用相邻价格变动近似方向。

    缺 tick / 字段不足 / 总量为 0 → MISSING_DATA 或 UNAVAILABLE，不填默认值。
    """
    tick = ctx.tick_data
    if tick is None:
        loader = ctx.extra.get("tick_data_loader")
        if callable(loader):
            try:
                loaded = loader()
            except Exception as e:  # noqa: BLE001 — 因子不得拖垮策略评估
                return unavailable(
                    "abr", f"tick_data 加载失败：{type(e).__name__}: {e}"
                )
            tick = loaded
            ctx.tick_data = tick if tick is not None else None
        if tick is None:
            return missing("abr", "tick_data 未加载或不可用")

    try:
        import pandas as pd

        if not isinstance(tick, pd.DataFrame) or tick.empty:
            return missing("abr", "tick_data 为空")

        df = tick.copy()
        time_col = next(
            (c for c in ("time", "datetime", "ts", "date") if c in df.columns),
            None,
        )
        if time_col is not None:
            # 确定性排序：数值时间直接 sort；字符串/混合转字符串后 sort
            sort_key = pd.to_numeric(df[time_col], errors="coerce")
            if sort_key.notna().sum() >= max(1, int(len(df) * 0.5)):
                df = df.assign(_abr_sort=sort_key).sort_values(
                    "_abr_sort", kind="mergesort"
                )
            else:
                df = df.assign(_abr_sort=df[time_col].astype(str)).sort_values(
                    "_abr_sort", kind="mergesort"
                )
            df = df.drop(columns=["_abr_sort"]).reset_index(drop=True)
        else:
            return missing("abr", "tick_data 缺少时间列，无法保证顺序")

        price_col = next(
            (c for c in ("current", "price", "close", "last") if c in df.columns),
            None,
        )
        vol_col = next(
            (c for c in ("volume", "vol", "qty") if c in df.columns),
            None,
        )
        if price_col is None:
            return missing("abr", "tick_data 缺少价格列")
        if vol_col is None:
            # 禁止用每行权重 1 把“成交笔数比”伪装成主动买量比
            return missing("abr", "tick_data 缺少成交量列，拒绝按笔数比估算 abr")

        prices = pd.to_numeric(df[price_col], errors="coerce")
        raw_volumes = pd.to_numeric(df[vol_col], errors="coerce")
        excluded_auction_volume = 0.0
        trade_flag_mode = "bs" in df.columns and "trade_volume" in df.columns
        if trade_flag_mode:
            bs = df["bs"].astype(str).str.strip()
            trade_volumes = pd.to_numeric(df["trade_volume"], errors="coerce")
            auction_mask = bs == BS_NEUTRAL_OR_AUCTION
            excluded_auction_volume = float(
                trade_volumes.where(auction_mask, 0.0).fillna(0.0).sum()
            )
            active_mask = ~auction_mask
            df = df.loc[active_mask].copy()
            prices = prices.loc[active_mask]
            bs = bs.loc[active_mask]
            trade_volumes = trade_volumes.loc[active_mask]
            volumes = trade_volumes
            volume_mode = "eastmoney_incremental_bs"
        else:
            volumes, volume_mode = _normalize_tick_volumes(raw_volumes)

        side = None
        method = "price_change"
        if trade_flag_mode:
            side = pd.Series(0.0, index=df.index, dtype="float64")
            side = side.mask(bs == BS_ACTIVE_BUY, 1.0)
            side = side.mask(bs == BS_ACTIVE_SELL, -1.0)
            method = "trade_flag"
        elif not trade_flag_mode and "a1_p" in df.columns and "b1_p" in df.columns:
            a1 = pd.to_numeric(df["a1_p"], errors="coerce")
            b1 = pd.to_numeric(df["b1_p"], errors="coerce")
            # 成交价 >= 卖一 → 主动买；<= 买一 → 主动卖；中间按价格变动兜底
            side = pd.Series(0.0, index=df.index, dtype="float64")
            side = side.mask(prices >= a1, 1.0)
            side = side.mask(prices <= b1, -1.0)
            mid_mask = side == 0.0
            if mid_mask.any():
                chg = prices.diff()
                side = side.mask(mid_mask & (chg > 0), 1.0)
                side = side.mask(mid_mask & (chg < 0), -1.0)
            method = "quote_touch"
        else:
            chg = prices.diff()
            side = pd.Series(0.0, index=df.index, dtype="float64")
            side = side.mask(chg > 0, 1.0)
            side = side.mask(chg < 0, -1.0)

        valid = prices.notna() & volumes.notna() & (volumes > 0)
        # 首行 diff 后量常为 0，不计入
        side = side.where(valid, 0.0)
        volumes = volumes.where(valid, 0.0)
        total = float(volumes.sum())
        if total <= 0:
            return missing("abr", "tick 有效成交量为 0")
        buy_vol = float(volumes.where(side > 0, 0.0).sum())
        abr = buy_vol / total
        return ok_result(
            "abr",
            round(abr, 6),
            meta={
                "method": method,
                "volume_mode": volume_mode,
                "rows": int(len(df)),
                "valid_rows": int(valid.sum()),
                "buy_volume": buy_vol,
                "total_volume": total,
                **(
                    {"excluded_auction_volume": excluded_auction_volume}
                    if trade_flag_mode
                    else {}
                ),
            },
        )
    except Exception as e:  # noqa: BLE001
        from app.domain.factors.base import FactorStatus

        return FactorResult(name="abr", status=FactorStatus.ERROR, reason=str(e)[:300])


def _normalize_tick_volumes(raw_volumes: Any) -> tuple[Any, str]:
    """将 StockDB tick ``volume`` 固定按累计成交量差分。

    契约依据：qh 实测 ``get_ticks`` 返回 volume 为日内累计手数
    （例 600519: 5443636→5444736→5445136）。
    禁止按“序列是否单调”自动猜测增量/累计形态。
    负差分（极少见重置）clip 到 0；首行 diff 为 NaN → 0。
    """
    import pandas as pd

    volumes = pd.to_numeric(raw_volumes, errors="coerce")
    if len(volumes) < 2:
        # 单点无法差分，无法得到区间增量；返回 0 让上层 MISSING
        return volumes.fillna(0.0) * 0.0, "stockdb_cumulative_diff"

    diffs = volumes.diff().clip(lower=0).fillna(0.0)
    return diffs, "stockdb_cumulative_diff"


def compute_northbound_flow(ctx: FactorContext) -> FactorResult:
    """
    北向资金净买入量（标的级别，单位万元）。

    仅接受已经明确标准化为“净买入万元”的输入；
    若上游只提供未确认单位或语义代理值，应保持 MISSING_DATA。
    """
    if ctx.northbound is None:
        return missing("northbound_flow", "northbound 数据未加载")
    try:
        nb = ctx.northbound
        # 数值直接用
        if isinstance(nb, (int, float)):
            return ok_result("northbound_flow", float(nb))
        # dict 兼容：{'net_buy': ..., 'value': ..., ctx.symbol: ...}
        if isinstance(nb, dict):
            symbol = ctx.symbol
            if symbol in nb:
                return ok_result("northbound_flow", float(nb[symbol]))
            for key in ("net_buy", "net_buy_amount", "value", "amount"):
                if key in nb:
                    return ok_result("northbound_flow", float(nb[key]))
            return missing(
                "northbound_flow", f"northbound dict 中找不到标的 {symbol} 或通用键"
            )
        # DataFrame-like：取最后一行对应列
        try:
            import pandas as pd

            if isinstance(nb, pd.DataFrame):
                if len(nb) == 0:
                    return missing("northbound_flow", "northbound DataFrame 为空")
                last = nb.iloc[-1]
                for key in ("net_buy", "net_buy_amount", "value", "amount"):
                    if key in last.index:
                        return ok_result("northbound_flow", float(last[key]))
                return missing("northbound_flow", "northbound DataFrame 无已知净买入列")
        except ImportError:
            pass
        return missing("northbound_flow", f"northbound 类型不识别：{type(nb)}")
    except Exception as e:
        from app.domain.factors.base import FactorStatus

        return FactorResult(
            name="northbound_flow", status=FactorStatus.ERROR, reason=str(e)
        )


def compute_money_flow_main(ctx: FactorContext) -> FactorResult:
    """个股主力净流入。

    数据源：StockDB MCP 盘后镜像表 ``money_flow_daily``（东财源 2026-04-29 下线后的唯一源）。
    ``money_flow_loader`` 由 ``strategy_runtime`` 注入，只读镜像；镜像陈旧时返回
    MISSING_DATA，因子随之降级，不用陈旧值冒充新值。
    """
    money_flow = ctx.extra.get("money_flow")
    if money_flow is None:
        loader = ctx.extra.get("money_flow_loader")
        if not callable(loader):
            return unavailable("money_flow_main", "money_flow 未接入当前运行模式")
        try:
            result = cast(Any, loader())
        except Exception as e:
            return unavailable(
                "money_flow_main", f"money_flow 加载失败：{type(e).__name__}: {e}"
            )
        if result.status != ProviderStatus.OK or not result.data:
            reason = (
                result.degrade_reason or result.error_message or "money_flow 数据不可用"
            )
            # 镜像存在但陈旧/无该标的 → MISSING_DATA 语义；provider 未接入 → unavailable
            if result.status == ProviderStatus.MISSING_DATA:
                return missing("money_flow_main", reason)
            return unavailable("money_flow_main", reason)
        money_flow = result.data
        ctx.extra["money_flow"] = money_flow

    latest = money_flow.get("latest") if isinstance(money_flow, dict) else None
    if not isinstance(latest, dict):
        return missing("money_flow_main", "money_flow latest 缺失")
    value = latest.get("main_net_inflow")
    if value is None:
        return missing("money_flow_main", "money_flow latest_main_net_inflow 缺失")
    try:
        return ok_result(
            "money_flow_main",
            float(value),
            meta={
                "ts": latest.get("ts"),
                "symbol": money_flow.get("symbol")
                if isinstance(money_flow, dict)
                else None,
                "source": money_flow.get("source")
                if isinstance(money_flow, dict)
                else None,
            },
        )
    except (TypeError, ValueError):
        return missing("money_flow_main", f"money_flow 数值无法解析：{value!r}")


# 因子名称到计算函数的注册映射
REGISTRY: dict[str, object] = {
    "abr": compute_abr,
    "northbound_flow": compute_northbound_flow,
    "money_flow_main": compute_money_flow_main,
}
