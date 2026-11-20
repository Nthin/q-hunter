"""利弗莫尔独立选股模块：两套原脚本的纯计算复刻与结构化解释。

D1：股票以《可扩充利弗莫尔版》为基准（stock_script_v2_1），ETF/兼容 LOF 以
《plan_bot_etf_long_v2(带名称)》为基准（etf_script_v2_0）。两版索引、分母、
舍入次序、评分与兼容分支各自保留，不统一到《策略描述》。
"""

from app.domain.livermore.contracts import (  # noqa: F401
    ETF_RULE_VERSION,
    STOCK_RULE_VERSION,
    ConditionStatus,
    Outcome,
)