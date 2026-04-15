"""交易相关常量统一定义。"""

# 交易成本参数
_COMMISSION_RATE = 0.00025  # 万2.5，双向
_STAMP_TAX_RATE = 0.001  # 印花税 千1，仅卖出
_SLIPPAGE_BPS = 0.0005  # 滑点 5bps
_MIN_COMMISSION = 5.0  # 最低佣金 5 元

# 交易单位参数
_LOT_SIZE = 100  # A股最小买入单位 100 股
