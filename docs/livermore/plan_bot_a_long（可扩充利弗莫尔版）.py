# -*- coding: utf-8 -*-
"""
健辉双轨 · A股中长线选股版 v2.1（利弗莫尔优化版·最终清理）
============================================================
v2.0 → v2.1 修复：
  - 修1：结构止损不再被 -5% 保底吞掉，直接使用结构止损
  - 修2：MAX_STOP_PCT 检查真正生效（结构止损 > 6% 或 < 2% 均跳过）
  - 修3：key_dist_pct 数据不足时返回 None（跳过该股，而非评满分）
  - 修4：detect_double_bottom 加除零保护
  - 修5：check_volume_shrink 注释明确"长期均量不含短期"
  - 新增：MIN_STOP_PCT = 0.02（结构止损下限，避免过近被扫）
  - 性能：get_stock_name 加缓存，80 只股票只请求一次
  - 加固：get_kline 加 dropna，杜绝 NaN 进入下游计算
  - 清理：删除死参数 MOVE_TP_ACTIVATE_PCT / TP1/2/3_RATIO / import math

【利弗莫尔核心思想映射】
  1. 只走最小阻力线 → 周线金叉 + 日线金叉 + 趋势加速
  2. 只在关键点进场 → 回踩必须接近近期低点/双底颈线
  3. 突破必须带量   → 回踩必须缩量（近3日均量 < 20日均量 × 0.8）
  4. 严格止损      → 结构止损（近期低点下方1%），不再机械 -5%
  5. 让利润奔跑    → 三档 33/33/34 + 尾仓移动止盈
  6. 宁可空仓      → 盈亏比硬约束 ≥1.33，无候选是常态

A股特性保留：
  - T+1：今日买入次日方可卖出，止损止盈最早 T+1 生效
  - 涨跌停：实盘止损建议用限价单挂止损价，不用市价止损单

Python 3.8 兼容。
"""

import os
import sys
import time
import argparse
import re
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

try:
    import baostock as bs
    import pandas as pd
except ImportError:
    print("请先安装: python -m pip install baostock pandas")
    raise

# ============================================================
# 配置
# ============================================================
# ============================================================
# ★ 可扩充股票池：内置 65 只仅为【兜底默认】，真正用的是同目录 stock_pool.txt ★
#   扩充股票池只需改 txt，不用碰代码（沿用可扩充版 stock_pool.txt 机制）：
#     1) 首次运行脚本，会在脚本同目录自动生成 stock_pool.txt（已填入内置 65 只）
#     2) 用记事本打开 stock_pool.txt，一行写一个代码，想加多少加多少，保存即可
#     3) 重新运行，会按新池子跑，并打印"已从 stock_pool.txt 读取 XX 只"
#   txt 支持写法（都自动识别）：
#     sh.600000 / sz.000001   标准写法（推荐）
#     600000 / 000001         只写 6 位数字，自动补沪/深前缀
#     600000.SH / 000001.SZ   带交易所后缀
#     沪600000 / 深000001     中文前缀
#     # 开头整行、行内 # 之后  视为注释忽略；空行忽略；重复代码自动去重
# ============================================================
DEFAULT_STOCK_POOL = [
    # ===== 银行/金融 =====
    "sh.601398", "sh.601288", "sh.601988", "sh.601939", "sh.601818",
    "sh.600016", "sh.601328", "sh.600000", "sz.000001", "sh.600015",
    # ===== 基建/建筑 =====
    "sh.601668", "sh.601390", "sh.601186", "sh.601868", "sh.600170",
    "sh.600039", "sz.002761",
    # ===== 能源/资源 =====
    "sh.600157", "sh.600010", "sh.600028", "sh.601857", "sh.601899",
    "sh.600019", "sh.601225", "sh.600188", "sh.601088", "sh.600726",
    "sh.601016", "sh.600307",
    # ===== 科技/制造/芯片 =====
    "sz.000725", "sz.000063", "sz.002475", "sz.000100", "sz.002456",
    "sz.000021", "sz.002281", "sz.000981", "sz.002077",
    # ===== 消费/医药 =====
    "sh.600887", "sh.600900", "sh.600030", "sh.601166", "sz.000333",
    "sz.000858", "sh.600276", "sz.002714", "sz.000876", "sh.600598",
    "sh.600518",
    # ===== 新能源/汽车 =====
    "sh.601012", "sz.002460", "sh.600438", "sz.300750", "sz.002594",
    # ===== 地产/公用/交通 =====
    "sz.000002", "sh.600048", "sh.601601", "sh.601318", "sh.600009",
    "sh.601111", "sh.601006", "sh.600011", "sh.600886", "sh.601816",
    # ===== 化工/周期 =====
    "sh.600227", "sh.600409", "sz.000707", "sh.600727", "sh.603077",
    # ===== 其他活跃 =====
    "sh.600293", "sh.600816", "sh.600231", "sz.000407", "sz.000601",
    "sh.600558", "sz.002086", "sz.002578", "sz.002178", "sh.600094",
    "sz.000042", "sh.600322", "sh.600708", "sh.600383", "sh.600162",
    "sz.000090",
]

POOL_FILE_NAME = "stock_pool.txt"


def pool_file_path() -> str:
    """stock_pool.txt 路径：与脚本同目录（保证双击运行也能找到）。"""
    try:
        base = os.path.dirname(os.path.abspath(__file__))
    except NameError:
        base = os.getcwd()
    return os.path.join(base, POOL_FILE_NAME)


def normalize_code(raw: str) -> Optional[str]:
    """把用户随手写的多种代码写法统一成 baostock 需要的 sh.xxxxxx / sz.xxxxxx。"""
    s = raw.strip().upper().replace(" ", "")
    if not s:
        return None
    s = s.replace("。", ".").replace("．", ".").replace("：", ".")
    if s.startswith("沪"):
        s = "SH." + s[1:]
    elif s.startswith("深"):
        s = "SZ." + s[1:]
    mt = re.match(r"^(\d{6})[.:](SH|SZ|SS)$", s)
    if mt:
        s = mt.group(2) + "." + mt.group(1)
    mt = re.match(r"^(SH|SZ)\.(\d{6})$", s)
    if mt:
        return mt.group(1).lower() + "." + mt.group(2)
    mt = re.match(r"^(\d{6})$", s)
    if mt:
        num = mt.group(1)
        if num[0] in ("6", "9"):
            return "sh." + num
        if num[0] in ("0", "2", "3"):
            return "sz." + num
        return "sh." + num
    return None


def load_stock_pool() -> List[str]:
    """优先读 stock_pool.txt；不存在则自动生成（内置 65 只）；读坏/无有效码退回内置。"""
    path = pool_file_path()
    if not os.path.exists(path):
        try:
            header = (
                "# 股票池文件：一行写一个股票代码，# 开头是注释，空行自动忽略，重复自动去重。\n"
                "# 可写 sh.600000 / sz.000001，也可直接写 600000（自动补前缀）。\n"
                "# 想扩充股票池：直接往下加行即可，保存后重新运行脚本。\n"
            )
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write(header)
                for c in DEFAULT_STOCK_POOL:
                    f.write(c + "\n")
            print("[提示] 首次运行，已在脚本同目录生成股票池文件：{}".format(path))
        except Exception as e:
            print("[警告] 生成 {} 失败（{}），本次使用内置股票池。".format(POOL_FILE_NAME, e))
        return list(DEFAULT_STOCK_POOL)

    content = None
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            with open(path, "r", encoding=enc) as f:
                content = f.read()
            break
        except (UnicodeDecodeError, LookupError):
            continue
        except Exception as e:
            print("[警告] 读取 {} 失败（{}），本次使用内置股票池。".format(POOL_FILE_NAME, e))
            return list(DEFAULT_STOCK_POOL)
    if content is None:
        print("[警告] {} 编码无法识别，本次使用内置股票池。".format(POOL_FILE_NAME))
        return list(DEFAULT_STOCK_POOL)

    pool, seen, bad = [], set(), []
    for line in content.splitlines():
        line = line.split("#", 1)[0]
        for token in re.split(r"[,;，、\s]+", line):
            token = token.strip().strip('"').strip("'")
            if not token:
                continue
            code = normalize_code(token)
            if code is None:
                bad.append(token)
            elif code not in seen:
                seen.add(code)
                pool.append(code)
    if not pool:
        print("[警告] {} 里没解析到有效代码，本次使用内置股票池。".format(POOL_FILE_NAME))
        return list(DEFAULT_STOCK_POOL)
    if bad:
        print("[提示] 已忽略 {} 个无法识别的写法：{}".format(
            len(bad), ", ".join(bad[:8]) + (" 等" if len(bad) > 8 else "")))
    print("[股票池] 已从 {} 读取 {} 只（内置默认 {} 只）".format(
        POOL_FILE_NAME, len(pool), len(DEFAULT_STOCK_POOL)))
    return pool


# 真正的股票池：从 stock_pool.txt 读取（可扩充），失败时降级为内置 DEFAULT_STOCK_POOL
STOCK_POOL = load_stock_pool()

# ---- 原有参数 ----
WEEKLY_EMA_FAST = 12
WEEKLY_EMA_SLOW = 26
DAILY_EMA_FAST = 20
DAILY_EMA_SLOW = 60
ENTRY_BAND = 0.03
STOP_PCT = 0.05                    # 数据不足时的保底止损（正常情况用结构止损）
FIRST_TP_PCT = 0.08
SECOND_TP_PCT = 0.15
MIN_PRICE = 2.0
MAX_PRICE = 50.0
MIN_TURNOVER = 50_000_000
WEEKLY_LOOKBACK_DAYS = 500
DAILY_LOOKBACK_DAYS = 300
TOP_N = 3

# ---- 利弗莫尔参数 ----
ZIGZAG_THRESHOLD = 0.05            # pivot 识别阈值（A股中长线 5%）
DOUBLE_TOLERANCE = 0.03            # 双底两低点差异容忍 3%
DOUBLE_LOOKBACK = 60               # 双底回看 60 个交易日
RECENT_LOW_LOOKBACK = 20           # 近期低点回看 20 个交易日
VOLUME_SHRINK_MULT = 0.80          # 回踩缩量阈值（< 80% 均量视为缩量）
VOLUME_SHORT_DAYS = 3              # 短期量能：近 3 日
VOLUME_LONG_DAYS = 20              # 长期量能：过去 20 日（不含近 3 日）
STOP_BUFFER = 0.01                 # 结构止损在近期低点下方 1%
MAX_STOP_PCT = 0.06                # 结构止损上限（超过跳过）
MIN_STOP_PCT = 0.02                # 结构止损下限（低于跳过，太近易被扫）
TREND_ACCEL_WEEKLY = 4             # 周线 EMA12 近 4 周斜率
TREND_ACCEL_DAILY = 5              # 日线 EMA20 近 5 日斜率
TIME_STOP_DAYS = 10                # 时间止损：10 个交易日
MOVE_TP_TRAILING_PCT = 0.03        # 移动止盈回撤 3% 触发


# ============================================================
# 桌面路径解析 + 输出捕获（Tee）
#   需求：筛选后不闪退 / 结果落 TXT 到桌面（利弗莫尔版选股） / 窗口保持到手动关闭
# ============================================================
def get_desktop_path() -> str:
    """尽量定位到当前用户桌面（兼容 Windows/OneDrive/中文名/macOS/Linux）。
    找不到就退回用户主目录，并尝试创建 Desktop。"""
    home = os.path.expanduser("~")
    profile = os.environ.get("USERPROFILE") or home
    candidates = [
        os.path.join(profile, "Desktop"),
        os.path.join(profile, "OneDrive", "Desktop"),
        os.path.join(profile, "OneDrive", "\u684c\u9762"),
        os.path.join(home, "Desktop"),
        os.path.join(home, "\u684c\u9762"),
    ]
    for c in candidates:
        if os.path.isdir(c):
            return c
    fallback = os.path.join(home, "Desktop")
    try:
        os.makedirs(fallback, exist_ok=True)
        return fallback
    except Exception:
        return home


class Tee:
    """把写入内容同时转发到原终端流并缓存，供运行结束后整体落 TXT。"""
    def __init__(self, stream, buffer: list):
        self._stream = stream
        self._buffer = buffer

    def write(self, data):
        try:
            self._stream.write(data)
        except Exception:
            pass
        self._buffer.append(data)
        return len(data)

    def flush(self):
        try:
            self._stream.flush()
        except Exception:
            pass

    def getvalue(self) -> str:
        return "".join(self._buffer)


# ============================================================
# 基础工具（含名称缓存）
# ============================================================
_NAME_CACHE: Dict[str, str] = {}


def calc_ema(closes: List[float], span: int) -> List[float]:
    ema, mult = [], 2.0 / (span + 1)
    for i, p in enumerate(closes):
        ema.append(p if i == 0 else (p - ema[-1]) * mult + ema[-1])
    return ema


def get_stock_name(code: str) -> str:
    if code in _NAME_CACHE:
        return _NAME_CACHE[code]
    rs = bs.query_stock_basic(code=code)
    name = "未知"
    if rs.error_code == "0" and rs.next():
        row = rs.get_row_data()
        data_dict = dict(zip(rs.fields, row))
        name = data_dict.get("code_name", "未知")
    _NAME_CACHE[code] = name
    return name


def is_st_or_delisted(name: str) -> bool:
    if not name or name == "未知":
        return False
    return "ST" in name.upper() or "退" in name or "*" in name


# ============================================================
# 数据获取（含 dropna 防 NaN 污染下游）
# ============================================================
def get_kline(code: str, frequency: str, lookback_days: int) -> Optional[pd.DataFrame]:
    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    rs = bs.query_history_k_data_plus(
        code, "date,open,high,low,close,volume",
        start_date=start, end_date=end, frequency=frequency, adjustflag="2",
    )
    if rs.error_code != "0":
        return None
    rows = []
    while (rs.error_code == "0") & rs.next():
        rows.append(rs.get_row_data())
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=rs.fields)
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    # 关键加固：剔除任何 OHLCV 缺失的行，杜绝 NaN 进入 calc_ema / 比较 / 除法
    df = df.dropna(subset=["date", "open", "high", "low", "close", "volume"]).reset_index(drop=True)
    if df.empty:
        return None
    return df.sort_values("date").reset_index(drop=True)


# ============================================================
# pivot / 双底
# ============================================================
def find_pivots(highs: List[float], lows: List[float],
                threshold: float = ZIGZAG_THRESHOLD) -> List[Tuple[str, float, int]]:
    pivots = []
    last_type, last_price, last_idx = None, 0.0, 0
    for i in range(len(highs)):
        h, l = highs[i], lows[i]
        if last_type is None:
            last_type, last_price, last_idx = 'H', h, i
            continue
        if last_type == 'H':
            if h > last_price:
                last_price, last_idx = h, i
            elif l < last_price * (1 - threshold):
                pivots.append(('H', last_price, last_idx))
                last_type, last_price, last_idx = 'L', l, i
        else:
            if l < last_price:
                last_price, last_idx = l, i
            elif h > last_price * (1 + threshold):
                pivots.append(('L', last_price, last_idx))
                last_type, last_price, last_idx = 'H', h, i
    if last_type is not None:
        pivots.append((last_type, last_price, last_idx))
    return pivots


def detect_double_bottom(daily_df: pd.DataFrame) -> Tuple[bool, float, str]:
    if len(daily_df) < 20:
        return False, 0.0, "数据不足"
    recent = daily_df.tail(DOUBLE_LOOKBACK) if len(daily_df) > DOUBLE_LOOKBACK else daily_df
    highs = recent["high"].tolist()
    lows = recent["low"].tolist()
    closes = recent["close"].tolist()
    pivots = find_pivots(highs, lows)
    l_idx = [i for i, p in enumerate(pivots) if p[0] == 'L']
    if len(l_idx) < 2:
        return False, 0.0, "低点不足"
    i1, i2 = l_idx[-2], l_idx[-1]
    l1, l2 = pivots[i1][1], pivots[i2][1]
    denom = max(l1, l2)
    if denom <= 0:
        return False, 0.0, "低点价格异常（≤0）"
    if abs(l1 - l2) / denom > DOUBLE_TOLERANCE:
        return False, 0.0, "两个低点差异 {:.2f}% 过大".format(abs(l1 - l2) / denom * 100)
    between = [p[1] for p in pivots[i1 + 1:i2] if p[0] == 'H']
    if not between:
        return False, 0.0, "颈线缺失"
    neckline = max(between)
    cur = closes[-1]
    return True, neckline, "双底确认 低点{:.2f}/{:.2f} 颈线{:.2f} 现价{:.2f}".format(
        l1, l2, neckline, cur)


# ============================================================
# 量能 / 趋势加速 / 关键点 / 结构止损
# ============================================================
def check_volume_shrink(daily_df: pd.DataFrame) -> Tuple[bool, float, str]:
    """
    回踩时量能必须萎缩。
    近 VOLUME_SHORT_DAYS 日均量 < 过去 VOLUME_LONG_DAYS 日均量（不含近期）× VOLUME_SHRINK_MULT。
    """
    if len(daily_df) < VOLUME_LONG_DAYS + VOLUME_SHORT_DAYS:
        return True, 1.0, "数据不足，跳过量能检查"
    recent = daily_df.tail(VOLUME_LONG_DAYS + VOLUME_SHORT_DAYS)
    volumes = recent["volume"].tolist()
    # 短期：最后 3 日；长期：前 20 日（不含最近 3 日），避免重叠
    short_avg = sum(volumes[-VOLUME_SHORT_DAYS:]) / VOLUME_SHORT_DAYS
    long_avg = sum(volumes[:VOLUME_LONG_DAYS]) / VOLUME_LONG_DAYS
    if long_avg <= 0:
        return True, 1.0, "均量为0，跳过"
    ratio = short_avg / long_avg
    ok = ratio < VOLUME_SHRINK_MULT
    return ok, ratio, "近{}日均量/过去{}日均量（不含近{}日）={:.2f}x（阈值<{:.2f}）".format(
        VOLUME_SHORT_DAYS, VOLUME_LONG_DAYS, VOLUME_SHORT_DAYS, ratio, VOLUME_SHRINK_MULT)


def check_trend_acceleration(w_ema12: List[float], d_ema20: List[float]) -> Tuple[bool, str]:
    """周线 EMA12 近 N 周上升，日线 EMA20 近 N 日上升。趋势不仅存在，还必须在加强。"""
    if len(w_ema12) < TREND_ACCEL_WEEKLY + 1:
        return False, "周线数据不足，无法判断加速"
    if len(d_ema20) < TREND_ACCEL_DAILY + 1:
        return False, "日线数据不足，无法判断加速"
    w_base = w_ema12[-TREND_ACCEL_WEEKLY]
    d_base = d_ema20[-TREND_ACCEL_DAILY]
    if w_base <= 0 or d_base <= 0:
        return False, "EMA基准价异常"
    w_slope = (w_ema12[-1] - w_base) / w_base
    d_slope = (d_ema20[-1] - d_base) / d_base
    if w_slope <= 0:
        return False, "周线EMA12近{}周未上升（{:.2f}%）".format(TREND_ACCEL_WEEKLY, w_slope * 100)
    if d_slope <= 0:
        return False, "日线EMA20近{}日未上升（{:.2f}%）".format(TREND_ACCEL_DAILY, d_slope * 100)
    return True, "周线加速{:.2f}% / 日线加速{:.2f}%".format(w_slope * 100, d_slope * 100)


def find_structural_stop(daily_df: pd.DataFrame) -> Tuple[float, str]:
    """止损放在近期低点下方 STOP_BUFFER。返回 (价格, 说明)；价格 = 0 表示数据不足。"""
    if len(daily_df) < RECENT_LOW_LOOKBACK + 1:
        return 0.0, "数据不足"
    recent = daily_df.tail(RECENT_LOW_LOOKBACK)
    recent_low = float(recent["low"].min())
    if recent_low <= 0:
        return 0.0, "近期低点异常"
    structural_stop = recent_low * (1 - STOP_BUFFER)
    return structural_stop, "近期{}日低点{:.2f} 下方{:.0f}%".format(
        RECENT_LOW_LOOKBACK, recent_low, STOP_BUFFER * 100)


def find_nearest_key_point(daily_df: pd.DataFrame, current: float) -> Tuple[float, Optional[float], str]:
    """
    返回 (key_price, key_dist_pct, msg)。
    key_dist_pct = None 表示数据不足，调用方应跳过该股。
    """
    if len(daily_df) < RECENT_LOW_LOOKBACK + 1:
        return 0.0, None, "数据不足"
    recent_low = float(daily_df.tail(RECENT_LOW_LOOKBACK)["low"].min())
    if recent_low <= 0:
        return 0.0, None, "近期低点异常"
    candidates = [recent_low]
    db_ok, db_neck, _ = detect_double_bottom(daily_df)
    if db_ok and db_neck > 0:
        candidates.append(db_neck)
    nearest = min(candidates, key=lambda x: abs(x - current))
    distance_pct = abs(nearest - current) / current * 100
    return nearest, distance_pct, "最近关键点{:.2f}（距当前{:.2f}%）".format(nearest, distance_pct)


# ============================================================
# 中长线分析
# ============================================================
def analyze_stock_long_term(code: str) -> Tuple[Optional[Dict], str]:
    """
    返回 (candidate_dict | None, reason)。reason 仅在不通过时有效。
    """
    name = get_stock_name(code)
    if is_st_or_delisted(name):
        return None, "ST/退市股，跳过"

    # ===== 周线 =====
    wdf = get_kline(code, "w", WEEKLY_LOOKBACK_DAYS)
    if wdf is None or len(wdf) < WEEKLY_EMA_SLOW + 1:
        return None, "周线数据不足"
    w_closes = wdf["close"].tolist()
    w_e12 = calc_ema(w_closes, WEEKLY_EMA_FAST)
    w_e26 = calc_ema(w_closes, WEEKLY_EMA_SLOW)
    if w_e12[-1] <= w_e26[-1]:
        return None, "周线非金叉"

    # ===== 日线 =====
    ddf = get_kline(code, "d", DAILY_LOOKBACK_DAYS)
    if ddf is None or len(ddf) < DAILY_EMA_SLOW + 1:
        return None, "日线数据不足"
    d_closes = ddf["close"].tolist()
    d_volumes = ddf["volume"].tolist()
    current = d_closes[-1]

    if current != current or current <= 0:  # NaN 检测 + 非正保护
        return None, "当前价异常"
    if current < MIN_PRICE or current > MAX_PRICE:
        return None, "价格不在 {:.0f}~{:.0f} 区间".format(MIN_PRICE, MAX_PRICE)

    last_vol = d_volumes[-1]
    if last_vol != last_vol or last_vol < 0:
        return None, "最新成交量异常"
    turnover = current * last_vol
    if turnover < MIN_TURNOVER:
        return None, "成交额不足 {:.1f} 亿".format(MIN_TURNOVER / 1e8)

    d_e20 = calc_ema(d_closes, DAILY_EMA_FAST)
    d_e60 = calc_ema(d_closes, DAILY_EMA_SLOW)
    if d_e20[-1] <= d_e60[-1]:
        return None, "日线非金叉"

    ema20_now = d_e20[-1]
    if ema20_now <= 0:
        return None, "EMA20异常"
    deviation = (current - ema20_now) / ema20_now
    if abs(deviation) > ENTRY_BAND:
        return None, "距EMA20 {:.2f}% 超出 ±{:.0f}%".format(deviation * 100, ENTRY_BAND * 100)

    # ===== 利弗莫尔四关 =====
    accel_ok, accel_msg = check_trend_acceleration(w_e12, d_e20)
    if not accel_ok:
        return None, "趋势未加速 — " + accel_msg

    vol_ok, vol_ratio, vol_msg = check_volume_shrink(ddf)
    if not vol_ok:
        return None, "回踩未缩量 — " + vol_msg

    key_price, key_dist_pct, key_msg = find_nearest_key_point(ddf, current)
    if key_dist_pct is None:
        return None, "关键点数据不足 — " + key_msg
    if key_dist_pct > 5.0:
        return None, "距关键点 {:.2f}% > 5%".format(key_dist_pct)

    # ===== 入场价 =====
    entry = round(current * 0.99, 2)
    if entry >= current or entry <= 0:
        return None, "入场价异常"

    # ===== 结构止损 =====
    struct_stop, struct_msg = find_structural_stop(ddf)
    if struct_stop > 0:
        struct_dist_pct = abs(struct_stop - entry) / entry
        if struct_dist_pct > MAX_STOP_PCT:
            return None, "结构止损距离 {:.2f}% > {:.2f}%（近期低点太远）".format(
                struct_dist_pct * 100, MAX_STOP_PCT * 100)
        if struct_dist_pct < MIN_STOP_PCT:
            return None, "结构止损距离 {:.2f}% < {:.2f}%（太近易被扫）".format(
                struct_dist_pct * 100, MIN_STOP_PCT * 100)
        stop = round(struct_stop, 2)
        stop_source = struct_msg
    else:
        stop = round(entry * (1 - STOP_PCT), 2)
        stop_source = "数据不足·保底-{:.0f}%".format(STOP_PCT * 100)

    if stop >= entry or stop <= 0:
        return None, "止损价异常（{:.2f} vs entry {:.2f}）".format(stop, entry)

    stop_dist_pct = abs(stop - entry) / entry
    if stop_dist_pct <= 0:
        return None, "止损距离异常"

    # ===== 盈亏比硬约束（利弗莫尔红线，保留作为文档与防御） =====
    rr = FIRST_TP_PCT / stop_dist_pct
    if rr < 1.33:
        return None, "盈亏比 {:.2f} < 1.33".format(rr)

    first_tp = round(entry * (1 + FIRST_TP_PCT), 2)
    second_tp = round(entry * (1 + SECOND_TP_PCT), 2)

    # ===== 综合评分 =====
    w_trend_strength = (w_e12[-1] - w_e26[-1]) / w_e26[-1] if w_e26[-1] > 0 else 0
    d_trend_strength = (d_e20[-1] - d_e60[-1]) / d_e60[-1] if d_e60[-1] > 0 else 0
    ema20_proximity = 1 - abs(deviation) / ENTRY_BAND
    shrink_score = 1 - vol_ratio / VOLUME_SHRINK_MULT if vol_ratio < VOLUME_SHRINK_MULT else 0
    key_score = 1 - key_dist_pct / 5.0
    score = (
        w_trend_strength * 2.0 +
        d_trend_strength * 1.5 +
        ema20_proximity * 1.5 +
        shrink_score * 1.0 +
        key_score * 1.0
    )

    return {
        "code": code, "name": name,
        "weekly_state": "周线金叉", "daily_state": "日线金叉",
        "w_ema12": w_e12[-1], "w_ema26": w_e26[-1],
        "d_ema20": d_e20[-1], "d_ema60": d_e60[-1],
        "current": current,
        "ema20_deviation_pct": deviation * 100,
        "turnover_yi": turnover / 100_000_000,
        "entry": entry, "stop": stop,
        "first_tp": first_tp, "second_tp": second_tp,
        "move_tp_activate": first_tp,
        "move_tp_trailing": MOVE_TP_TRAILING_PCT,
        "stop_pct": stop_dist_pct * 100,
        "stop_source": stop_source,
        "first_tp_pct": FIRST_TP_PCT * 100,
        "second_tp_pct": SECOND_TP_PCT * 100,
        "distance_pct": abs(entry - current) / current * 100,
        "lot_cost": entry * 100,
        "key_price": key_price, "key_msg": key_msg,
        "key_dist_pct": key_dist_pct,
        "vol_ratio": vol_ratio, "vol_msg": vol_msg,
        "accel_msg": accel_msg,
        "rr": rr,
        "score": score,
        "w_trend_strength": w_trend_strength * 100,
        "d_trend_strength": d_trend_strength * 100,
    }, "通过"


# ============================================================
# 主流程
# ============================================================
def main():
    parser = argparse.ArgumentParser(description="健辉双轨 · A股中长线选股 v2.1")
    parser.add_argument("--debug", action="store_true", help="输出每只股票的诊断")
    args = parser.parse_args()

    print("健辉双轨 · A股中长线选股 v2.1（利弗莫尔优化·最终清理）")
    print("=" * 72)
    print("股票池来源: {}（可编辑此文件扩充股票池）".format(pool_file_path()))
    print("候选池: {} 只 | 价格 {:.0f}~{:.0f} 元 | 成交额≥{:.1f}亿".format(
        len(STOCK_POOL), MIN_PRICE, MAX_PRICE, MIN_TURNOVER / 1e8))
    print("三重过滤: 周线金叉 + 日线金叉 + 现价在EMA20 ±{:.0f}%".format(ENTRY_BAND * 100))
    print("利弗莫尔四关: 趋势加速 + 回踩缩量 + 关键点接近 + 结构止损 {:.0f}%~{:.0f}%".format(
        MIN_STOP_PCT * 100, MAX_STOP_PCT * 100))
    print("三档止盈: +{:.0f}%(平33%) / +{:.0f}%(平33%) / 移动止盈(尾仓34%，回撤{:.0f}%即平)".format(
        FIRST_TP_PCT * 100, SECOND_TP_PCT * 100, MOVE_TP_TRAILING_PCT * 100))
    print("=" * 72)

    lg = bs.login()
    if lg.error_code != "0":
        print("baostock 登录失败: {}".format(lg.error_msg))
        return

    candidates = []
    logs = []
    for i, code in enumerate(STOCK_POOL, 1):
        name = get_stock_name(code)  # 带缓存：无论通过与否都能显示股票名称
        print("[{:>2}/{}] {} {} ...".format(i, len(STOCK_POOL), code, name), end=" ", flush=True)
        try:
            c, reason = analyze_stock_long_term(code)
        except Exception as e:
            c, reason = None, "异常: {}".format(e)
        if c:
            candidates.append(c)
            print("✓ {} {} {:.2f}元".format(c["code"], c["name"], c["current"]))
            logs.append("{} {}: ✓ 评分 {:.3f}".format(c["code"], c["name"], c["score"]))
        else:
            print("× {}".format(reason))
            logs.append("{} {}: × {}".format(code, name, reason))
        time.sleep(0.15)

    bs.logout()

    if args.debug:
        print("\n" + "=" * 72)
        print("【诊断日志】(代码 名称 结果)")
        print("=" * 72)
        for line in logs:
            print(line)

    print("\n" + "=" * 72)
    if not candidates:
        print("【本周无合格候选，空仓等待】")
        print("说明: 利弗莫尔原则——宁可等六周，不硬给一个点位。")
        print("      中长线三重过滤 + 四关严格，无候选是常态。")
        print("=" * 72)
        return

    candidates.sort(key=lambda x: -x["score"])
    show_n = min(TOP_N, len(candidates))

    print("【合格候选 {} 只，展示前 {} 只（按综合评分排序）】".format(len(candidates), show_n))
    print("=" * 72)

    for idx, c in enumerate(candidates[:show_n], 1):
        print("\n#{}  {} {}  (现价 {:.2f} 元)".format(idx, c["code"], c["name"], c["current"]))
        print("    周线趋势: 金叉 (EMA12={:.2f} > EMA26={:.2f}, 强度{:+.2f}%)".format(
            c["w_ema12"], c["w_ema26"], c["w_trend_strength"]))
        print("    日线趋势: 金叉 (EMA20={:.2f} > EMA60={:.2f}, 强度{:+.2f}%)".format(
            c["d_ema20"], c["d_ema60"], c["d_trend_strength"]))
        print("    加速确认: {}".format(c["accel_msg"]))
        print("    现价偏离EMA20: {:+.2f}%".format(c["ema20_deviation_pct"]))
        print("    回踩缩量: {}".format(c["vol_msg"]))
        print("    最近关键点: {}".format(c["key_msg"]))
        print("    日成交额: 约 {:.2f} 亿元".format(c["turnover_yi"]))
        print("    ─────────────────────────────────")
        print("    参考买入: {:.2f}  (距现价 {:.2f}%)".format(c["entry"], c["distance_pct"]))
        print("    一手100股成本: 约 {:.0f} 元".format(c["lot_cost"]))
        print("    止损    : {:.2f}  (-{:.2f}%)  → {}".format(
            c["stop"], c["stop_pct"], c["stop_source"]))
        print("    第一止盈: {:.2f}  (+{:.0f}%)  → 平33%".format(c["first_tp"], c["first_tp_pct"]))
        print("    第二止盈: {:.2f}  (+{:.0f}%)  → 平33%".format(c["second_tp"], c["second_tp_pct"]))
        print("    移动止盈: 第一止盈触发后，剩余34%仓位回撤{:.0f}%即平".format(c["move_tp_trailing"] * 100))
        print("    盈亏比  : {:.2f}:1".format(c["rr"]))
        print("    时间止损: 买入后 {} 个交易日未突破第一止盈，主动离场".format(TIME_STOP_DAYS))
        print("    综合评分: {:.3f}".format(c["score"]))

    # ============================================================
    # 最优股票（综合评分第一）
    # ============================================================
    best = candidates[0]
    print("\n" + "★" * 72)
    print("【最优股票 · 综合评分第一】")
    print("★" * 72)
    print("股票代码: {} {}".format(best["code"], best["name"]))
    print("综合评分: {:.3f}（趋势强度 + 回踩接近度 + 缩量幅度 + 关键点距离）".format(best["score"]))
    print("")
    print("入选理由：")
    print("  · 周线趋势强度 {:+.2f}%，日线 {:+.2f}%（趋势在加强）".format(
        best["w_trend_strength"], best["d_trend_strength"]))
    print("  · 回踩缩量 {:.2f}x（缩量越充分，抛压越小）".format(best["vol_ratio"]))
    print("  · 距最近关键点 {:.2f}%（关键点支撑强）".format(best["key_dist_pct"]))
    print("  · 结构止损 {:.2f}%（{}），盈亏比 {:.2f}:1".format(
        best["stop_pct"], best["stop_source"], best["rr"]))
    print("")
    print("操作建议（仓位管理）：")
    print("  首笔建仓 : 20% 仓位（试仓，观察趋势是否延续）")
    print("  加仓条件 : 盈利达 5% 以上，且日线 EMA20 继续上移（只在盈利时加）")
    print("  总仓位上限: 单只 ≤ 30%，同一板块 ≤ 50%")
    print("")
    print("  ─────────────────────────────────")
    print("  参考买入: {:.2f}".format(best["entry"]))
    print("  一手成本: 约 {:.0f} 元".format(best["lot_cost"]))
    print("  止损    : {:.2f}  (-{:.2f}%)".format(best["stop"], best["stop_pct"]))
    print("  第一止盈: {:.2f}  (+{:.0f}%)  平33%".format(best["first_tp"], best["first_tp_pct"]))
    print("  第二止盈: {:.2f}  (+{:.0f}%)  平33%".format(best["second_tp"], best["second_tp_pct"]))
    print("  移动止盈: 第一止盈触发后，回撤{:.0f}%平剩余34%".format(best["move_tp_trailing"] * 100))
    print("  时间止损: {} 个交易日未突破第一止盈即离场".format(TIME_STOP_DAYS))
    print("★" * 72)

    print("\n" + "=" * 72)
    print("⚠️  风险提示：以上仅为基于技术指标的参考候选，不构成投资建议。")
    print("   A股T+1：今日买入次日方可卖出；止损止盈最早 T+1 生效。")
    print("   实盘建议用【限价单挂止损价】，不用【市价止损单】，避免跌停无法卖出。")
    print("   中长线持仓几周到几个月，注意仓位管理、涨跌停、除权除息。")
    print("   请根据自身风险承受能力独立决策。")
    print("=" * 72)


if __name__ == "__main__":
    import traceback

    _buf = []
    _out = sys.__stdout__
    _err = sys.__stderr__
    sys.stdout = Tee(_out, _buf)
    sys.stderr = Tee(_err, _buf)

    txt_path = None
    save_err = None
    try:
        main()
    except KeyboardInterrupt:
        print("\n已中断。")
    except Exception as e:
        print("\n运行出错: {}".format(e))
        traceback.print_exc()
    finally:
        # 无论正常结束 / 无候选 / 报错，都把完整结果写成桌面 TXT
        try:
            desktop = get_desktop_path()
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            txt_path = os.path.join(desktop, "可扩充利弗莫尔版选股_{}.txt".format(ts))
            with open(txt_path, "w", encoding="utf-8-sig") as f:
                f.write("".join(_buf))
        except Exception as e:
            txt_path = None
            save_err = e
            traceback.print_exc()

        # 还原真实输出流
        sys.stdout = _out
        sys.stderr = _err

        if txt_path:
            print("\n" + "=" * 72)
            print("结果 TXT 已保存到桌面：")
            print("  {}".format(txt_path))
            print("=" * 72)
        else:
            print("\n" + "=" * 72)
            print("TXT 保存失败：{}".format(save_err))
            print("=" * 72)

        # 关键：窗口保持到用户手动关闭（按回车即退出），杜绝“筛选后闪退”
        try:
            input("\n处理完成。按【回车键】关闭窗口……")
        except Exception:
            pass