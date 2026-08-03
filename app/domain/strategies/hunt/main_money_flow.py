"""主力资金趋势跟随策略：main_money_flow。

StockDB MCP 盘后镜像（money_flow_daily）主源，只读本地镜像、绝不直连 MCP。
与已退役的 northbound_flow 并列保留（来源/含义/时效不同，不篡改旧 code）。

触发与评分契约（stockdb-balanced-production-adjustment-plan-20260803 §5.4，
2026-08-03 修订版）：
1. money_flow_main 缺失、陈旧或不可解析 → MISSING_DATA；
2. ret_20 或 ma_20 缺失 → MISSING_DATA；
3. 同日候选池分位有效样本 < 30 或当前 symbol 不在分布中 → MISSING_DATA
   （不得退回未经校准的固定阈值评分）；
4. 资金流地板：money_flow_main >= main_net_inflow_min（只滤噪声单，不承担主筛选）；
5. 价格趋势门禁：last_close >= ma_20 × ma20_floor_ratio；
6. 动量门禁：ret_20 >= ret_20_min；
7. 横截面门禁：分位 >= cross_section_pct_min；
8. 全部满足才 TRIGGERED。

评分采用区间归一化（2026-08-03 裁决）：以横截面分位为 base，动量方向贡献固定 10%：
    score = 0.90 × cross_section_pct + 0.10 × (1 if ret_20 > 0 else 0)
    score_method = money_flow_xs_pct_norm

detail 含 gate_binding（四门禁 0/1 + triggered）与 xs_sample_count / base，
供 §11.3 的 floor 否决占比与归一化 score 分布验收核验。
"""

from __future__ import annotations

from app.domain.factors.rolling import cross_section_percentile
from app.domain.strategies.base import (
    StrategyContext,
    StrategyMeta,
    StrategyResult,
    StrategyResultStatus,
)


class MainMoneyFlowStrategy:
    """主力资金净流入 + 资金流地板/趋势/动量/横截面四重门禁后触发。"""

    def __init__(self, meta: StrategyMeta) -> None:
        self.meta = meta

    def evaluate(self, ctx: StrategyContext, symbol: str) -> StrategyResult:
        params = {**self.meta.default_params, **ctx.params}
        main_net_inflow_min = float(params.get("main_net_inflow_min", 300))  # 万元
        cross_section_pct_min = float(params.get("cross_section_pct_min", 0.80))
        ret_20_min = float(params.get("ret_20_min", -0.05))
        ma20_floor_ratio = float(params.get("ma20_floor_ratio", 0.97))
        trade_date = ctx.factor_ctx.trade_date

        mf_r = ctx.get_factor("money_flow_main")
        ret_r = ctx.get_factor("ret_20")
        ma20_r = ctx.get_factor("ma_20")

        # 契约 1/2：依赖数据缺失即 MISSING_DATA（陈旧由镜像 lag 门禁保证）
        if not mf_r.available:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=f"money_flow_main 不可用：{mf_r.reason}",
            )
        if not ret_r.available or not ma20_r.available:
            reason = "ret_20/ma_20 缺失："
            reason += "ret_20=" + (ret_r.reason if not ret_r.available else "ok") + "; "
            reason += "ma_20=" + (ma20_r.reason if not ma20_r.available else "ok")
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason=reason,
            )

        money_flow_main = float(mf_r.value)
        ret20 = float(ret_r.value)
        ma20 = float(ma20_r.value)

        # 契约 3：横截面分位（同日候选池 money_flow_main 分布）
        xs_factors = ctx.factor_ctx.extra.get("cross_section_factors") or {}
        mf_map = (
            xs_factors.get("money_flow_main") if isinstance(xs_factors, dict) else None
        )
        pct = (
            cross_section_percentile(mf_map, symbol, min_samples=30)
            if isinstance(mf_map, dict)
            else None
        )
        if pct is None:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason="同日候选池 money_flow_main 分位样本不足（<30）或不在分布中，不得退回固定阈值评分",
            )
        xs_sample_count = (
            sum(1 for v in mf_map.values() if v is not None)
            if isinstance(mf_map, dict)
            else 0
        )

        # 门禁求值（顺序：资金流地板 → 价格趋势 → 动量 → 横截面，plan §5.4）
        gate_floor = bool(money_flow_main >= main_net_inflow_min)
        last_close: float | None = None
        if (
            ctx.factor_ctx.daily_bars is not None
            and not ctx.factor_ctx.daily_bars.empty
        ):
            try:
                last_close = float(ctx.factor_ctx.daily_bars.iloc[-1]["close"])
            except Exception:
                last_close = None
        # 评审修订 P2：daily_bars 缺失是“数据不可用”，不是“趋势不达标”，
        # 记 MISSING_DATA 避免污染 gate_binding 的 floor/trend 否决占比统计
        if last_close is None:
            return StrategyResult(
                strategy_code=self.meta.code,
                symbol=symbol,
                trade_date=trade_date,
                status=StrategyResultStatus.MISSING_DATA,
                reason="daily_bars 缺失，无法求值趋势门禁",
            )
        gate_trend = bool(last_close >= ma20 * ma20_floor_ratio)
        gate_momentum = bool(ret20 >= ret_20_min)
        gate_xs = bool(pct >= cross_section_pct_min)

        # 未通过的门禁按顺序报告第一个（保持归因确定性）
        if not gate_floor:
            return self._not_triggered(
                symbol,
                trade_date,
                money_flow_main,
                pct,
                ret20,
                ma20,
                last_close,
                main_net_inflow_min,
                cross_section_pct_min,
                ret_20_min,
                ma20_floor_ratio,
                mf_r,
                xs_sample_count,
                gate_floor,
                gate_trend,
                gate_momentum,
                gate_xs,
                f"资金流地板未通过 {money_flow_main:.0f}万/{main_net_inflow_min:.0f}万",
            )
        if not gate_trend:
            return self._not_triggered(
                symbol,
                trade_date,
                money_flow_main,
                pct,
                ret20,
                ma20,
                last_close,
                main_net_inflow_min,
                cross_section_pct_min,
                ret_20_min,
                ma20_floor_ratio,
                mf_r,
                xs_sample_count,
                gate_floor,
                gate_trend,
                gate_momentum,
                gate_xs,
                "价格趋势门禁未通过",
            )
        if not gate_momentum:
            return self._not_triggered(
                symbol,
                trade_date,
                money_flow_main,
                pct,
                ret20,
                ma20,
                last_close,
                main_net_inflow_min,
                cross_section_pct_min,
                ret_20_min,
                ma20_floor_ratio,
                mf_r,
                xs_sample_count,
                gate_floor,
                gate_trend,
                gate_momentum,
                gate_xs,
                f"动量门禁未通过 ret_20={ret20:.4f}",
            )
        if not gate_xs:
            return self._not_triggered(
                symbol,
                trade_date,
                money_flow_main,
                pct,
                ret20,
                ma20,
                last_close,
                main_net_inflow_min,
                cross_section_pct_min,
                ret_20_min,
                ma20_floor_ratio,
                mf_r,
                xs_sample_count,
                gate_floor,
                gate_trend,
                gate_momentum,
                gate_xs,
                f"横截面门禁未通过 pct={pct:.4f}",
            )

        # 契约 8：全部满足 → TRIGGERED（区间归一化评分，2026-08-03 裁决）
        score = 0.90 * pct + (0.10 if ret20 > 0 else 0.0)
        return StrategyResult(
            strategy_code=self.meta.code,
            symbol=symbol,
            trade_date=trade_date,
            status=StrategyResultStatus.TRIGGERED,
            score=round(score, 4),
            reason=(
                f"主力净流入 {money_flow_main:.0f}万 >= {main_net_inflow_min:.0f}万，"
                f"地板/趋势/动量/横截面门禁全部通过"
            ),
            detail={
                "money_flow_main": money_flow_main,
                "base": round(pct, 4),
                "money_flow_pct_xs": round(pct, 4),
                "xs_sample_count": xs_sample_count,
                "ret_20": round(ret20, 4),
                "ma_20": round(ma20, 4),
                "last_close": last_close,
                "main_net_inflow_min": main_net_inflow_min,
                "cross_section_pct_min": cross_section_pct_min,
                "ret_20_min": ret_20_min,
                "ma20_floor_ratio": ma20_floor_ratio,
                "gate_binding": {
                    "floor": int(gate_floor),
                    "trend": int(gate_trend),
                    "momentum": int(gate_momentum),
                    "xs": int(gate_xs),
                    "triggered": 1,
                },
                "data_asof_date": self._data_asof_date(mf_r),
                "score_method": "money_flow_xs_pct_norm",
            },
        )

    @staticmethod
    def _data_asof_date(mf_r) -> str | None:
        ts = (mf_r.meta or {}).get("ts") if mf_r.meta else None
        return str(ts) if ts else None

    def _not_triggered(
        self,
        symbol: str,
        trade_date: str,
        money_flow_main: float,
        pct: float,
        ret20: float,
        ma20: float,
        last_close: float | None,
        main_net_inflow_min: float,
        cross_section_pct_min: float,
        ret_20_min: float,
        ma20_floor_ratio: float,
        mf_r,
        xs_sample_count: int,
        gate_floor: bool,
        gate_trend: bool,
        gate_momentum: bool,
        gate_xs: bool,
        reason: str,
    ) -> StrategyResult:
        # NOT_TRIGGERED 潜在分（评审修订）：观察期用于比较“差多远”；
        # score 保持 0 不变（聚合契约），detail.score_if_triggered 展示潜在分。
        potential = 0.90 * pct + (0.10 if ret20 > 0 else 0.0)
        return StrategyResult(
            strategy_code=self.meta.code,
            symbol=symbol,
            trade_date=trade_date,
            status=StrategyResultStatus.NOT_TRIGGERED,
            score=0.0,
            reason=reason,
            detail={
                "money_flow_main": money_flow_main,
                "base": round(pct, 4),
                "money_flow_pct_xs": round(pct, 4),
                "xs_sample_count": xs_sample_count,
                "ret_20": round(ret20, 4),
                "ma_20": round(ma20, 4),
                "last_close": last_close,
                "main_net_inflow_min": main_net_inflow_min,
                "cross_section_pct_min": cross_section_pct_min,
                "ret_20_min": ret_20_min,
                "ma20_floor_ratio": ma20_floor_ratio,
                "gate_binding": {
                    "floor": int(gate_floor),
                    "trend": int(gate_trend),
                    "momentum": int(gate_momentum),
                    "xs": int(gate_xs),
                    "triggered": 0,
                },
                "data_asof_date": self._data_asof_date(mf_r),
                "score_method": "money_flow_xs_pct_norm",
                "score_if_triggered": round(min(potential, 1.0), 4),
            },
        )
