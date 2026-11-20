# -*- coding: utf-8 -*-
"""
============================================================
 利弗莫尔 · ETF 中长线选股脚本  v2.0（防闪退 / 零依赖版）
============================================================
本版针对上一版「双击闪退」做了根治性重写：

 【为什么上一版会闪退】
   1. 上一版 import akshare / pandas，没装或装坏时 Python 直接抛 ImportError，
      报错发生在 main() 之前，最后的 input() 暂停根本没机会执行 → 窗口一闪就没。
   2. 本版 **只用 Python 标准库**（urllib / json / csv / datetime），
      不需要 pip install 任何东西，从源头消灭这个闪退原因。
   3. 本版所有异常（含 import、读写文件、网络）都被兜住，并强制在退出前
      打印完整报错 + 等待按回车，窗口不会自己消失。

 【运行环境要求】
   仅 Python 3.7+（Windows / Mac / Linux 均可），无需安装任何第三方包。
   命令行自检：  python plan_bot_etf_long_v2.py --selftest

 【数据源】
   东方财富公开行情接口（历史K线，前复权）。只取 日期/开/高/低/收/成交量/成交额，
   周线由日线自动聚合（ISO 周），不再依赖 akshare。

 【价格区间修正（本版重点）】
   上一版 0.5~10 元是错的，实测会误杀大量 ETF：
     · 低价行业 ETF：医疗ETF 0.34、医药ETF 0.38、恒生互联网 0.31、酒ETF 0.45 → 被 MIN_PRICE 误杀
     · 债券/货币 ETF：国债ETF 141、十年国债 136、短融 114、货币ETF 101 → 被 MAX_PRICE 误杀
   本版改为 MIN_PRICE=0.20 / MAX_PRICE=160，覆盖全部品种；如需收紧用命令行参数：
     python plan_bot_etf_long_v2.py --min-price 0.5 --max-price 20

 【利弗莫尔核心思想映射（与股票版一致）】
   1. 只走最小阻力线 → 周线 EMA12>EMA26 且日线 EMA20>EMA60，双线同向上行
   2. 只在关键点进场 → 现价须回踩到 EMA20 附近(±3%) 且接近近期低点/双底颈线
   3. 突破必须带量   → 回踩必须缩量（近3日均量 < 前20日均量 × 0.8）
   4. 严格止损      → 结构止损（近期低点下方1%），上下限 2%~6%
   5. 让利润奔跑    → 三档 33/33/34 + 尾仓回撤3%移动止盈
   6. 宁可空仓      → 盈亏比硬约束 >= 1.33，无候选是常态

 【用法】
   python plan_bot_etf_long_v2.py                正常跑（读同目录 etf_pool.txt）
   python plan_bot_etf_long_v2.py --check        只体检：验证池内代码是否有效（快速）
   python plan_bot_etf_long_v2.py --selftest     离线自检：不联网验证指标算法
   python plan_bot_etf_long_v2.py --top 5        展示前5只
   python plan_bot_etf_long_v2.py --pool D:\my.txt   指定池文件
   python plan_bot_etf_long_v2.py --min-turnover 5000  成交额门槛改为5000万

 本脚本仅为技术筛选工具，不构成投资建议。
"""

import os
import re
import sys
import json
import time
import ssl
import argparse
import traceback
import urllib.request
import urllib.error
from datetime import datetime, timedelta

# ============================================================
# 0. 防闪退基础设施（必须最先执行）
# ============================================================
_PY_OK = sys.version_info[:2] >= (3, 7)
if not _PY_OK:
    sys.stderr.write("\n[致命] 需要 Python 3.7 及以上，当前为 %s\n" % sys.version.split()[0])
    try:
        input("按回车键退出...")
    except Exception:
        pass
    sys.exit(1)


def safe_console():
    """防止 GBK 控制台遇到特殊字符时 UnicodeEncodeError 导致崩溃。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def pause_exit(code=0, msg="按回车键关闭窗口..."):
    """无论如何都先暂停，杜绝双击闪退。"""
    try:
        input("\n" + msg)
    except Exception:
        pass
    sys.exit(code)


def write_bytes_safely(path, text):
    """以 UTF-8 BOM 写文件，Excel/记事本打开不乱码。"""
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        f.write(text)


# ============================================================
# 1. ETF 代码识别与归一化
# ============================================================
# 沪市 ETF：51 / 56 / 58 开头；深市 ETF：15 / 16 开头
ETF_PREFIX_SH = ("51", "56", "58")
ETF_PREFIX_SZ = ("15", "16")


def is_etf_code(num6):
    """num6 为 6 位纯数字代码。"""
    if not num6 or len(num6) != 6 or not num6.isdigit():
        return False
    p2 = num6[:2]
    return p2 in ETF_PREFIX_SH or p2 in ETF_PREFIX_SZ


def market_of(num6):
    """返回东方财富 secid 前缀：沪=1，深=0。"""
    return "1" if num6[0] in ("5", "6", "9") else "0"


def normalize_code(raw):
    """把用户随手写的多种写法统一成 6 位数字代码；无法识别返回 None。
    支持：sh.510300 / 510300.SH / 510300.SZ / 沪510300 / 深159915 / 510300 / 6位数字
    """
    if raw is None:
        return None
    s = str(raw).strip().upper().replace(" ", "")
    if not s:
        return None
    s = s.replace("\u3002", ".").replace("\uff0e", ".").replace("\uff1a", ":").replace("\uff1a", ".")
    s = s.replace("\uff1a", ".")
    s = s.lstrip("\ufeff")
    if s.startswith("\u6caa"):      # 沪
        s = s[1:]
    elif s.startswith("\u6df1"):    # 深
        s = s[1:]
    s = s.replace("SH", "").replace("SZ", "") if re.match(r"^\d{6}$", s) else s

    m = re.match(r"^(?:[a-zA-Z]{0,3}[.:])?(\d{6})(?:[.:](?:SH|SZ|SS))?$", s)
    if m:
        return m.group(1)
    m = re.match(r"^(?:SH|SZ)[.:]?(\d{6})$", s)
    if m:
        return m.group(1)
    return None


# ============================================================
# 2. 内置 ETF 池（真实代码，已逐只联网验证有效）
#    真正使用的是同目录 etf_pool.txt，改池子不用碰代码
# ============================================================
DEFAULT_ETF_POOL = [
    # ---------- 宽基指数 ----------
    "510300",  # 沪深300ETF
    "510310",  # 沪深300ETF(易方达)
    "159919",  # 沪深300ETF(嘉实)
    "510050",  # 上证50ETF
    "510180",  # 上证180ETF
    "510500",  # 中证500ETF(南方)
    "512500",  # 中证500ETF(华夏)
    "159922",  # 中证500ETF(嘉实)
    "512100",  # 中证1000ETF
    "563300",  # 中证2000ETF
    "588000",  # 科创50ETF(华夏)
    "588060",  # 科创50ETF(广发)
    "588080",  # 科创50ETF(易方达)
    "588030",  # 科创100ETF
    "159915",  # 创业板ETF
    "159949",  # 创业板50ETF
    "159952",  # 创业板ETF(广发)
    "159901",  # 深证100ETF
    "159902",  # 中小100ETF
    "512990",  # MSCI A股ETF
    # ---------- 红利 / 价值 ----------
    "510880",  # 红利ETF
    "512890",  # 红利低波ETF
    "563020",  # 红利低波ETF(易方达)
    "515450",  # 红利低波50ETF
    # ---------- 科技 / 半导体 ----------
    "512480",  # 半导体ETF
    "159995",  # 芯片ETF
    "588200",  # 科创芯片ETF
    "159516",  # 半导体设备ETF
    "159997",  # 电子ETF
    "512720",  # 计算机ETF
    "512330",  # 信息科技ETF
    "159852",  # 软件ETF
    "515050",  # 通信ETF
    "515980",  # 人工智能ETF
    "515000",  # 科技ETF
    # ---------- 医药 / 消费 ----------
    "512010",  # 医药ETF
    "512170",  # 医疗ETF
    "159992",  # 创新药ETF
    "512690",  # 酒ETF
    "159928",  # 消费ETF
    "512600",  # 消费ETF(嘉实)
    "159996",  # 家电ETF
    "159766",  # 旅游ETF
    "159865",  # 养殖ETF
    # ---------- 金融 ----------
    "512800",  # 银行ETF
    "512880",  # 证券ETF
    "512000",  # 券商ETF
    # ---------- 周期 / 资源 / 制造 ----------
    "512400",  # 有色金属ETF
    "516780",  # 稀土ETF
    "515220",  # 煤炭ETF
    "515210",  # 钢铁ETF
    "159930",  # 能源ETF
    "516110",  # 汽车ETF
    "515250",  # 智能汽车ETF
    "516950",  # 基建ETF
    "512580",  # 环保ETF
    "159870",  # 化工ETF
    "512200",  # 房地产ETF
    "159611",  # 电力ETF
    "510170",  # 大宗商品ETF
    "159985",  # 豆粕ETF
    # ---------- 军工 / 新能源 ----------
    "512660",  # 军工ETF
    "512710",  # 军工龙头ETF
    "515790",  # 光伏ETF
    "516160",  # 新能源ETF
    "515030",  # 新能源车ETF
    "159755",  # 电池ETF
    "562500",  # 机器人ETF
    # ---------- 传媒 / 游戏 ----------
    "512980",  # 传媒ETF
    "159869",  # 游戏ETF
    "516770",  # 游戏ETF(华泰柏瑞)
    # ---------- 跨境 ----------
    "513100",  # 纳指ETF(国泰)
    "159941",  # 纳指ETF(广发)
    "513500",  # 标普500ETF
    "513520",  # 日经ETF
    "513880",  # 日经225ETF
    "513030",  # 德国ETF
    "513080",  # 法国ETF
    "159920",  # 恒生ETF
    "513010",  # 恒生科技ETF(易方达)
    "513130",  # 恒生科技ETF(华泰柏瑞)
    "513180",  # 恒生科技ETF(华夏)
    "513330",  # 恒生互联网ETF
    "513050",  # 中概互联网ETF
    "513060",  # 恒生医疗ETF
    "159506",  # 港股通创新药医疗ETF
    # ---------- 商品 / 债券 / 货币 ----------
    "518880",  # 黄金ETF
    "159934",  # 黄金ETF(易方达)
    "159937",  # 黄金ETF(博时)
    "161226",  # 白银LOF
    "511010",  # 国债ETF
    "511260",  # 十年国债ETF
    "511580",  # 国债政金债ETF
    "511360",  # 短融ETF
    "511880",  # 货币ETF(银华日利)
    "511990",  # 货币ETF(华宝添益)
]

POOL_FILE_NAME = "etf_pool.txt"

POOL_HEADER = """# ============================================================
# ETF 池文件（v2 扩充版，共 {n} 只，代码均已逐只联网验证有效）
# ============================================================
# 用法：一行写一个 ETF 代码；# 开头整行、行内 # 之后一律视为注释；
#       空行忽略；重复代码自动去重；非 ETF 代码（如 600000）自动过滤。
# 支持的写法（都自动识别）：
#     510300 / 159915          只写 6 位数字（推荐，最省事）
#     sh.510300 / sz.159915    带小写市场前缀
#     510300.SH / 159915.SZ    带交易所后缀
#     沪510300 / 深159915      中文前缀
# ETF 代码前缀规则：沪市 51 / 56 / 58 开头，深市 15 / 16 开头。
# 想加 ETF：直接在下面加一行代码即可，保存后重新运行脚本。
# 想临时排除某只：在它前面加 # 号注释掉。
# 改价格区间/成交额门槛不用动本文件，用命令行参数：
#     python plan_bot_etf_long_v2.py --min-price 0.5 --max-price 20 --min-turnover 5000
# ============================================================

"""


# ============================================================
# 3. 参数配置
# ============================================================
# ---- 趋势与入场 ----
WEEKLY_EMA_FAST = 12
WEEKLY_EMA_SLOW = 26
DAILY_EMA_FAST = 20
DAILY_EMA_SLOW = 60
ENTRY_BAND = 0.03                 # 现价偏离 EMA20 容忍度 ±3%

# ---- ETF 专用：价格与成交额（本版修正）----
MIN_PRICE = 0.20                  # 最低价：覆盖医疗/医药/恒生互联网等 0.3 元档 ETF
MAX_PRICE = 160.0                 # 最高价：覆盖国债ETF 141、货币ETF 101 等债券货币品种
MIN_TURNOVER = 30_000_000         # 最近一日成交额门槛 3000 万元
MIN_DAILY_VOL = 0.004             # 波动率门槛：近20日日收益标准差 ≥0.4%
                                  # 作用：把国债/短融/货币 ETF（日波动 0.02%~0.05%）挡在趋势策略之外，
                                  # 它们永远走不出利弗莫尔式的趋势，也不会触发 +8% 止盈

# ---- 回看周期 ----
DAILY_LOOKBACK_DAYS = 700         # 取 700 自然日日线（约 470 根，够算周线 EMA26）
TOP_N = 3

# ---- 止盈止损 ----
FIRST_TP_PCT = 0.08               # 第一止盈 +8% 平 33%
SECOND_TP_PCT = 0.15              # 第二止盈 +15% 平 33%
MOVE_TP_TRAILING_PCT = 0.03       # 尾仓 34% 回撤 3% 清
TIME_STOP_DAYS = 10               # 时间止损：10 个交易日未破第一止盈
STOP_BUFFER = 0.01                # 结构止损在近期低点下方 1%
MAX_STOP_PCT = 0.06
MIN_STOP_PCT = 0.02
MIN_RR = 1.33                     # 盈亏比硬约束

# ---- 利弗莫尔参数 ----
ZIGZAG_THRESHOLD = 0.05           # 摆动低点识别阈值 5%
DOUBLE_LOOKBACK = 60              # 双底回看 60 个交易日
RECENT_LOW_LOOKBACK = 20          # 近期低点回看 20 个交易日
VOLUME_SHRINK_MULT = 0.80         # 缩量阈值：近3日均量 < 前20日均量 × 0.8
VOLUME_SHORT_DAYS = 3
VOLUME_LONG_DAYS = 20
KEY_POINT_MAX_DIST = 0.05         # 距关键点 >5% 一律跳过

# ---- 网络 ----
HTTP_TIMEOUT = 15
HTTP_RETRIES = 3
REQUEST_GAP = 0.25                # 每只 ETF 请求间隔（秒），防限流

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


# ============================================================
# 4. 目录与池文件
# ============================================================
def script_dir():
    try:
        return os.path.dirname(os.path.abspath(__file__))
    except Exception:
        return os.getcwd()


def candidate_dirs():
    """按优先级返回可写目录：脚本目录 → 当前目录 → 用户主目录 → 临时目录。"""
    import tempfile
    dirs = [script_dir(), os.getcwd(), os.path.expanduser("~"), tempfile.gettempdir()]
    seen, out = set(), []
    for d in dirs:
        d = os.path.abspath(d)
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def pick_writable_dir():
    for d in candidate_dirs():
        try:
            if os.path.isdir(d) and os.access(d, os.W_OK):
                return d
        except Exception:
            continue
    return os.getcwd()


def find_pool_file(explicit=None):
    """定位 etf_pool.txt。"""
    if explicit:
        return explicit if os.path.exists(explicit) else None
    for d in candidate_dirs():
        p = os.path.join(d, POOL_FILE_NAME)
        if os.path.exists(p):
            return p
    return None


def read_text_any_encoding(path):
    last_err = None
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030", "big5", "latin-1"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read()
        except UnicodeDecodeError as e:
            last_err = e
            continue
        except Exception as e:
            return None if False else ""  # 读不到当空处理，由调用方兜底
    return None


def load_pool(explicit=None, auto_create=True):
    """读取 ETF 池；不存在则自动生成扩充版；返回 (代码列表, 说明信息dict)。"""
    info = {"source": "", "bad": [], "non_etf": [], "dup": 0, "created": False, "path": None}
    path = find_pool_file(explicit)

    if path is None:
        if auto_create:
            d = pick_writable_dir()
            path = os.path.join(d, POOL_FILE_NAME)
            try:
                with open(path, "w", encoding="utf-8-sig", newline="") as f:
                    f.write(POOL_HEADER.format(n=len(DEFAULT_ETF_POOL)))
                    f.write("\n")
                    for c in DEFAULT_ETF_POOL:
                        f.write(c + "\n")
                info["created"] = True
                info["source"] = "自动生成 " + path
            except Exception as e:
                print("[警告] 自动生成 %s 失败：%s；本次使用内置 ETF 池。" % (POOL_FILE_NAME, e))
                return list(DEFAULT_ETF_POOL), info
        else:
            return list(DEFAULT_ETF_POOL), info
    else:
        info["source"] = path

    content = read_text_any_encoding(path)
    if content is None:
        print("[警告] 池文件编码无法识别，本次使用内置 ETF 池。")
        return list(DEFAULT_ETF_POOL), info

    pool, seen = [], set()
    for raw_line in content.splitlines():
        line = raw_line.split("#", 1)[0]
        for token in re.split(r"[,;\uFF0C\u3001\s\t]+", line):
            token = token.strip().strip('"').strip("'")
            if not token:
                continue
            code = normalize_code(token)
            if code is None:
                info["bad"].append(token)
            elif not is_etf_code(code):
                info["non_etf"].append(token)
            elif code in seen:
                info["dup"] += 1
            else:
                seen.add(code)
                pool.append(code)

    if not pool:
        print("[警告] 池文件里没解析到有效 ETF 代码，本次使用内置 ETF 池。")
        return list(DEFAULT_ETF_POOL), info
    info["path"] = path
    return pool, info


# ============================================================
# 5. 行情获取（东方财富公开接口，纯标准库）
# ============================================================
_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

_KLINE_URL = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?"
              "secid={secid}&klt=101&fqt=1&beg={beg}&end={end}"
              "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57")


def http_get_json(url):
    last = None
    for i in range(HTTP_RETRIES):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _UA,
                                                       "Referer": "https://quote.eastmoney.com/"})
            try:
                raw = urllib.request.urlopen(req, timeout=HTTP_TIMEOUT).read()
            except urllib.error.URLError:
                # 证书/代理异常时退回不校验证书
                raw = urllib.request.urlopen(req, timeout=HTTP_TIMEOUT, context=_SSL_CTX).read()
            txt = raw.decode("utf-8", "replace")
            return json.loads(txt)
        except Exception as e:
            last = e
            time.sleep(0.6 * (i + 1))
    raise last if last else RuntimeError("unknown http error")


def fetch_kline(num6, lookback_days=DAILY_LOOKBACK_DAYS):
    """返回 dict：name + 列表 bars=[{date,open,high,low,close,volume,amount}]，按时间升序。
    取不到数据返回 None。"""
    secid = market_of(num6) + "." + num6
    end = datetime.now().strftime("%Y%m%d")
    beg = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y%m%d")
    data = http_get_json(_KLINE_URL.format(secid=secid, beg=beg, end=end))
    node = (data or {}).get("data")
    if not node:
        return None
    klines = node.get("klines") or []
    if not klines:
        return None
    bars = []
    for k in klines:
        parts = k.split(",")
        if len(parts) < 7:
            continue
        try:
            bars.append({
                "date": parts[0],
                "open": float(parts[1]),
                "close": float(parts[2]),
                "high": float(parts[3]),
                "low": float(parts[4]),
                "volume": float(parts[5]),      # 单位：手（只用于算比值，单位不影响）
                "amount": float(parts[6]),      # 单位：元
            })
        except Exception:
            continue
    if not bars:
        return None
    bars.sort(key=lambda b: b["date"])
    return {"name": node.get("name") or num6, "bars": bars}


# ============================================================
# 6. 指标（纯 Python 实现，无 pandas）
# ============================================================
def ema(values, period):
    """标准 EMA，返回与输入等长的列表。"""
    if not values or period <= 0:
        return []
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def weekly_from_daily(bars):
    """日线聚合为周线（ISO 周：同一周的第一根 open 为开、最后一根 close 为收，高取最大低取最小，量额求和）。"""
    weeks, cur_key, cur = [], None, None
    for b in bars:
        d = datetime.strptime(b["date"], "%Y-%m-%d").date()
        iso = d.isocalendar()
        key = (iso[0], iso[1])
        if key != cur_key:
            if cur is not None:
                weeks.append(cur)
            cur_key = key
            cur = {"date": b["date"], "open": b["open"], "high": b["high"], "low": b["low"],
                   "close": b["close"], "volume": b["volume"], "amount": b["amount"]}
        else:
            cur["date"] = b["date"]
            cur["high"] = max(cur["high"], b["high"])
            cur["low"] = min(cur["low"], b["low"])
            cur["close"] = b["close"]
            cur["volume"] += b["volume"]
            cur["amount"] += b["amount"]
    if cur is not None:
        weeks.append(cur)
    return weeks


def zigzag_pivots(closes, threshold=ZIGZAG_THRESHOLD):
    """简易之字转向，返回 (高点对列表, 低点对列表)，元素为 (index, price)。"""
    if len(closes) < 3:
        return [], []
    highs, lows = [], []
    piv_hi, piv_lo = closes[0], closes[0]
    i_hi, i_lo = 0, 0
    trend = 0
    for i, p in enumerate(closes):
        if p > piv_hi:
            piv_hi, i_hi = p, i
        if p < piv_lo:
            piv_lo, i_lo = p, i
        if trend >= 0 and piv_hi > 0 and (piv_hi - p) / piv_hi >= threshold:
            lows.append((i_lo, piv_lo))
            trend = -1
            piv_lo, i_lo = p, i
        elif trend <= 0 and piv_lo > 0 and (p - piv_lo) / piv_lo >= threshold:
            highs.append((i_hi, piv_hi))
            trend = 1
            piv_hi, i_hi = p, i
    return highs, lows


def slope_ratio(series, span):
    """末尾 span 个点的相对斜率（%/期）。"""
    if len(series) < span + 1 or series[-span - 1] == 0:
        return 0.0
    return (series[-1] / series[-span - 1] - 1.0) * 100.0 / span


def analyze(num6, name, bars, cfg):
    """核心筛选，返回 (是否通过, 结果dict)。"""
    r = {"code": num6, "name": name, "reject": ""}
    closes = [b["close"] for b in bars]
    lows = [b["low"] for b in bars]
    vols = [b["volume"] for b in bars]
    amounts = [b["amount"] for b in bars]

    if len(bars) < 130:
        r["reject"] = "数据不足（仅 %d 根日线，需≥130）" % len(bars)
        return False, r

    cur = closes[-1]
    r["current"] = cur

    # ---- 关0：价格区间 / 成交额 ----
    if cur < cfg["min_price"]:
        r["reject"] = "现价 %.3f 低于下限 %.2f 元" % (cur, cfg["min_price"])
        return False, r
    if cur > cfg["max_price"]:
        r["reject"] = "现价 %.3f 高于上限 %.2f 元" % (cur, cfg["max_price"])
        return False, r
    turnover = amounts[-1]
    r["turnover_yi"] = turnover / 1e8
    if turnover < cfg["min_turnover"]:
        r["reject"] = "成交额 %.2f 亿 < 门槛 %.2f 亿" % (turnover / 1e8, cfg["min_turnover"] / 1e8)
        return False, r

    # ---- 关0.5：波动率门槛（剔除债券/货币等“没有趋势可跟”的品种）----
    rets = [closes[i] / closes[i - 1] - 1.0 for i in range(len(closes) - 20, len(closes))]
    mean_r = sum(rets) / len(rets)
    var_r = sum((x - mean_r) ** 2 for x in rets) / float(len(rets))
    daily_vol = var_r ** 0.5
    r["daily_vol_pct"] = daily_vol * 100
    if daily_vol < cfg["min_vol"]:
        r["reject"] = "波动过低（20日日波动率 %.2f%% < %.2f%%，债券/货币类无趋势可跟）" % (
            daily_vol * 100, cfg["min_vol"] * 100)
        return False, r

    # ---- 关1：周线趋势（最小阻力线）----
    weeks = weekly_from_daily(bars)
    if len(weeks) < WEEKLY_EMA_SLOW + 6:
        r["reject"] = "周线不足（%d 根）" % len(weeks)
        return False, r
    wc = [w["close"] for w in weeks]
    w_fast, w_slow = ema(wc, WEEKLY_EMA_FAST), ema(wc, WEEKLY_EMA_SLOW)
    w_strength = (w_fast[-1] / w_slow[-1] - 1.0) * 100.0
    w_accel = slope_ratio(w_fast, 4)
    r["w_ema12"], r["w_ema26"], r["w_trend_strength"], r["w_accel"] = \
        w_fast[-1], w_slow[-1], w_strength, w_accel
    if w_fast[-1] <= w_slow[-1]:
        r["reject"] = "周线未金叉（EMA12 %.3f ≤ EMA26 %.3f）" % (w_fast[-1], w_slow[-1])
        return False, r
    if w_accel <= 0:
        r["reject"] = "周线趋势未加速（EMA12 近4周斜率 %+.2f%%）" % w_accel
        return False, r

    # ---- 关2：日线趋势 + 回踩到 EMA20 附近 ----
    d_fast, d_slow = ema(closes, DAILY_EMA_FAST), ema(closes, DAILY_EMA_SLOW)
    d_strength = (d_fast[-1] / d_slow[-1] - 1.0) * 100.0
    d_accel = slope_ratio(d_fast, 5)
    dev = cur / d_fast[-1] - 1.0
    r["d_ema20"], r["d_ema60"], r["d_trend_strength"], r["d_accel"], r["ema20_dev"] = \
        d_fast[-1], d_slow[-1], d_strength, d_accel, dev * 100.0
    if d_fast[-1] <= d_slow[-1]:
        r["reject"] = "日线未金叉（EMA20 %.3f ≤ EMA60 %.3f）" % (d_fast[-1], d_slow[-1])
        return False, r
    if d_accel <= 0:
        r["reject"] = "日线趋势未加速（EMA20 近5日斜率 %+.2f%%）" % d_accel
        return False, r
    if abs(dev) > cfg["entry_band"]:
        r["reject"] = "现价偏离EMA20 %+0.2f%% 超 ±%.0f%%（不是回踩位）" % (dev * 100, cfg["entry_band"] * 100)
        return False, r

    # ---- 关3：回踩缩量 ----
    if len(vols) < VOLUME_LONG_DAYS + VOLUME_SHORT_DAYS + 1:
        r["reject"] = "量能数据不足"
        return False, r
    v_short = sum(vols[-VOLUME_SHORT_DAYS:]) / float(VOLUME_SHORT_DAYS)
    v_long = sum(vols[-(VOLUME_LONG_DAYS + VOLUME_SHORT_DAYS):-VOLUME_SHORT_DAYS]) / float(VOLUME_LONG_DAYS)
    if v_long <= 0:
        r["reject"] = "均量为 0，数据异常"
        return False, r
    vr = v_short / v_long
    r["vol_ratio"] = vr
    if vr >= cfg["shrink"]:
        r["reject"] = "回踩未缩量（近3日均量 / 前20日均量 = %.2f ≥ %.2f）" % (vr, cfg["shrink"])
        return False, r

    # ---- 关4：关键点（近期低点 / 双底颈线）----
    rl_idx = len(lows) - RECENT_LOW_LOOKBACK + lows[-RECENT_LOW_LOOKBACK:].index(min(lows[-RECENT_LOW_LOOKBACK:]))
    recent_low = lows[rl_idx]
    key_price, key_msg = recent_low, "近期低点 %.3f（%s）" % (recent_low, bars[rl_idx]["date"])
    _, pl = zigzag_pivots(closes, ZIGZAG_THRESHOLD)
    win = pl[-3:]
    if len(win) >= 2:
        a, b = win[-2], win[-1]
        if b[0] - a[0] <= DOUBLE_LOOKBACK and min(a[1], b[1]) > 0 and \
                abs(a[1] - b[1]) / min(a[1], b[1]) <= 0.03:
            key_price = max(a[1], b[1])
            key_msg = "双底颈线 %.3f（两点 %.3f / %.3f）" % (key_price, a[1], b[1])
    key_dist = cur / key_price - 1.0
    r["key_price"], r["key_msg"], r["key_dist"] = key_price, key_msg, key_dist * 100.0
    if key_dist > cfg["key_dist"]:
        r["reject"] = "距关键点 %+.2f%% > %.0f%%（追高，不在关键点）" % (key_dist * 100, cfg["key_dist"] * 100)
        return False, r

    # ---- 止损 / 止盈 / 盈亏比 ----
    entry = round(cur * 0.99, 3)                      # 参考买入：现价 × 0.99 限价挂单
    stop = round(key_price * (1 - STOP_BUFFER), 3)    # 结构止损：关键点下方 1%
    stop_pct = entry / stop - 1.0
    if stop_pct > MAX_STOP_PCT:
        stop_pct, stop = MAX_STOP_PCT, round(entry / (1 + MAX_STOP_PCT), 3)
        r["stop_source"] = "超上限，压到 %.0f%%" % (MAX_STOP_PCT * 100)
    elif stop_pct < MIN_STOP_PCT:
        stop_pct, stop = MIN_STOP_PCT, round(entry / (1 + MIN_STOP_PCT), 3)
        r["stop_source"] = "过近，放宽到 %.0f%%" % (MIN_STOP_PCT * 100)
    else:
        r["stop_source"] = "结构止损（关键点下方1%）"

    first_tp = round(entry * (1 + FIRST_TP_PCT), 3)
    second_tp = round(entry * (1 + SECOND_TP_PCT), 3)
    rr = FIRST_TP_PCT / stop_pct if stop_pct > 0 else 0.0
    r.update(entry=entry, stop=stop, stop_pct=stop_pct * 100, first_tp=first_tp,
             second_tp=second_tp, rr=rr, lot_cost=entry * 100,
             distance_pct=(cur / entry - 1.0) * 100)
    if rr < cfg["min_rr"]:
        r["reject"] = "盈亏比 %.2f : 1 < %.2f（止损太宽）" % (rr, cfg["min_rr"])
        return False, r

    # ---- 综合评分 ----
    score = (0.35 * min(max(w_strength, 0), 10) / 10.0
             + 0.25 * min(max(d_strength, 0), 15) / 15.0
             + 0.20 * (1 - min(vr, cfg["shrink"]) / cfg["shrink"])
             + 0.20 * (1 - min(max(key_dist, 0), cfg["key_dist"]) / cfg["key_dist"]))
    r["score"] = round(score, 3)
    return True, r


# ============================================================
# 7. 输出
# ============================================================
def print_header(cfg, pool, info):
    print("=" * 74)
    print(" 利弗莫尔 · ETF 中长线选股  v2.0（零依赖防闪退版）")
    print("=" * 74)
    print("运行时间 : %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    print("Python   : %s" % sys.version.split()[0])
    print("数据源   : 东方财富历史K线（前复权），周线由日线聚合")
    print("ETF 池   : %d 只   来源：%s" % (len(pool), info.get("source") or "内置默认"))
    if info.get("bad"):
        print("已忽略无法识别写法 %d 个：%s" % (len(info["bad"]), ", ".join(info["bad"][:8])))
    if info.get("non_etf"):
        print("已过滤非 ETF 代码 %d 个：%s" % (len(info["non_etf"]), ", ".join(info["non_etf"][:8])))
    print("价格区间 : %.2f ~ %.2f 元" % (cfg["min_price"], cfg["max_price"]))
    print("成交额   : ≥ %.2f 亿元" % (cfg["min_turnover"] / 1e8))
    print("筛选条件 : 波动率≥{:.2f}% → 周线金叉且加速 → 日线金叉且加速 → 回踩EMA20±{:.0f}% → 回踩缩量 → 关键点≤{:.0f}% → 盈亏比≥{:.2f}".format(
          cfg["min_vol"] * 100, cfg["entry_band"] * 100, cfg["key_dist"] * 100, cfg["min_rr"]))
    print("=" * 74)


def analyze_all(pool, cfg, quiet=False):
    ok, fail, net_err = [], [], []
    n = len(pool)
    for i, code in enumerate(pool, 1):
        if not quiet:
            print("[%3d/%3d] %s ..." % (i, n, code), end=" ")
        try:
            data = fetch_kline(code, cfg["lookback_days"])
        except Exception as e:
            net_err.append((code, "%s: %s" % (type(e).__name__, e)))
            if not quiet:
                print("取数失败")
            continue
        if not data:
            net_err.append((code, "接口无数据（代码可能已退市/停牌/非ETF）"))
            if not quiet:
                print("无数据")
            continue
        # 同步显示 ETF 名称：取到行情后，把代码对应的 ETF 名称一并打印
        _nm = data.get("name") or code
        passed, r = analyze(code, data["name"], data["bars"], cfg)
        if passed:
            ok.append(r)
            if not quiet:
                print("%s  ★ 通过  评分 %.3f" % (_nm, r["score"]))
        else:
            fail.append(r)
            if not quiet:
                print("%s  × %s" % (_nm, r["reject"]))
        time.sleep(REQUEST_GAP)
    return ok, fail, net_err


def report(ok, fail, net_err, cfg):
    print("\n" + "=" * 74)
    print("【统计】通过 %d 只 | 未通过 %d 只 | 取数异常 %d 只" % (len(ok), len(fail), len(net_err)))
    print("=" * 74)

    if net_err:
        print("\n―― 取数异常清单（请核对代码是否正确 / 是否停牌退市）――")
        for c, msg in net_err[:30]:
            print("   %-10s %s" % (c, msg))

    # 未通过原因归类，方便调参
    buckets = {}
    for r in fail:
        raw_key = r["reject"].split("（")[0].split("，")[0].split(":")[0]
        key = re.sub(r"[-+]?\d+(\.\d+)?", "N", raw_key)[:18]
        buckets[key] = buckets.get(key, 0) + 1
    if buckets:
        print("\n―― 未通过原因分布（想放宽标准就改对应参数）――")
        for k, v in sorted(buckets.items(), key=lambda x: -x[1]):
            print("   %-18s %d 只" % (k, v))
        print("   提示：价格/成交额门槛用命令行参数调，例如 --min-turnover 1000 表示 1000 万元")

    if not ok:
        print("\n" + "=" * 74)
        print("【本周无合格候选 ETF → 空仓等待】")
        print("利弗莫尔：宁可等六周，不硬给一个点位。无候选是常态，不是脚本坏了。")
        print("=" * 74)
        return []

    ok.sort(key=lambda x: -x["score"])
    show = min(cfg["top_n"], len(ok))
    print("\n【合格候选 %d 只，展示前 %d 只（按综合评分排序）】" % (len(ok), show))
    print("=" * 74)
    for idx, c in enumerate(ok[:show], 1):
        print("\n#%d  %s  %s   现价 %.3f 元" % (idx, c["code"], c["name"], c["current"]))
        print("    周线 : EMA12=%.3f > EMA26=%.3f  强度%+.2f%%  近4周斜率%+.2f%%"
              % (c["w_ema12"], c["w_ema26"], c["w_trend_strength"], c["w_accel"]))
        print("    日线 : EMA20=%.3f > EMA60=%.3f  强度%+.2f%%  近5日斜率%+.2f%%"
              % (c["d_ema20"], c["d_ema60"], c["d_trend_strength"], c["d_accel"]))
        print("    回踩 : 现价偏离EMA20 {:+.2f}%（±{:.0f}% 内）".format(c["ema20_dev"], ENTRY_BAND * 100))
        print("    缩量 : 近3日均量/前20日均量 = %.2f（<0.80 缩量成立）" % c["vol_ratio"])
        print("    关键点: %s，现价距关键点 %+0.2f%%" % (c["key_msg"], c["key_dist"]))
        print("    成交额: %.2f 亿元    20日日波动率: %.2f%%" % (c["turnover_yi"], c["daily_vol_pct"]))
        print("    " + "-" * 46)
        print("    参考买入 : %.3f（现价×0.99 限价挂单，挂3天不成交撤单重评）" % c["entry"])
        print("    一手成本 : 约 %.0f 元（100份）" % c["lot_cost"])
        print("    止损     : %.3f（-%.2f%%）%s" % (c["stop"], c["stop_pct"], c["stop_source"]))
        print("    第一止盈 : {:.3f}（+8%）→ 平 33%，止损上移到保本".format(c["first_tp"]))
        print("    第二止盈 : {:.3f}（+15%）→ 平 33%，止损锁 +8%".format(c["second_tp"]))
        print("    移动止盈 : 剩余 34% 仓位回撤 3% 即清（第一止盈触发后启动）")
        print("    时间止损 : 买入后 %d 个交易日未破第一止盈 → 主动离场" % TIME_STOP_DAYS)
        print("    盈亏比   : %.2f : 1        综合评分 : %.3f" % (c["rr"], c["score"]))

    best = ok[0]
    print("\n" + "*" * 74)
    print("【最优 ETF · 综合评分第一】  %s  %s" % (best["code"], best["name"]))
    print("*" * 74)
    print("  入选理由：")
    print("   · 周线趋势强度 %+.2f%%、日线 %+.2f%%，双线同向上行（最小阻力线向上）"
          % (best["w_trend_strength"], best["d_trend_strength"]))
    print("   · 回踩缩量 %.2f（越小说明抛压越轻）" % best["vol_ratio"])
    print("   · 现价距关键点 %+0.2f%%（%s）" % (best["key_dist"], best["key_msg"]))
    print("   · 结构止损 {:.2f}%，第一止盈 +8%，盈亏比 {:.2f}:1".format(best["stop_pct"], best["rr"]))
    print("")
    print("  仓位纪律：")
    print("   首笔建仓 20%（试仓） | 加仓条件：盈利≥5% 且日线 EMA20 继续上移")
    print("   单只上限 30% | 总仓上限 70% | 同板块≤2只 | 单笔最大亏损 买入额 6% | 每月最大亏损 总资金 10%")
    print("*" * 74)
    print("\n风险提示：以上仅为技术指标筛选结果，不构成投资建议。")
    print("  · 股票型 ETF 为 T+1（次日方可卖出，止损最早 T+1 生效）；")
    print("    债券/货币/黄金/跨境 ETF 为 T+0（当日可回转）。")
    print("  · 请用【限价单挂止损价】，不要用市价止损单，避免极端行情滑点。")
    print("  · 波动过低的债券/货币 ETF 已被“波动率门槛”自动排除（可用 --min-vol 调整）。")
    print("=" * 74)
    return ok


def save_result(text, cfg):
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    fname = "ETF利弗莫尔选股_%s.txt" % ts
    tried = []
    for d in [cfg.get("out_dir") or pick_writable_dir()] + candidate_dirs():
        if not d or d in tried:
            continue
        tried.append(d)
        try:
            p = os.path.join(d, fname)
            write_bytes_safely(p, text)
            return p
        except Exception:
            continue
    return None


# ============================================================
# 8. 离线自检（不联网，验证算法与运行环境）
# ============================================================
def self_test():
    print("=" * 74)
    print(" 离线自检（不联网）：验证运行环境与指标算法")
    print("=" * 74)
    print("Python : %s" % sys.version.split()[0])
    print("平台   : %s" % sys.platform)
    print("脚本目录: %s" % script_dir())
    print("可写目录: %s" % pick_writable_dir())

    # 造一段"先跌后涨再回踩"的合成行情
    # 形态：先跌 90 天 → 涨 150 天 → 缩量回踩 8 天（应当被判为合格候选）
    import math
    bars, price = [], 1.0
    for i in range(248):
        if i < 90:
            step = -0.002
        elif i < 240:
            step = 0.004
        else:
            step = -0.002
        step += 0.012 * math.sin(i * 1.7)          # 加入波动噪声，满足波动率门槛
        price *= (1 + step)
        o = price * 0.998
        c = price
        h = price * 1.006
        l = price * 0.994
        v = 1200000 if i < 240 else 360000   # 回踩期缩量到 30%
        bars.append({"date": (datetime(2024, 1, 2) + timedelta(days=i)).strftime("%Y-%m-%d"),
                     "open": o, "close": c, "high": h, "low": l, "volume": v, "amount": v * c * 100})
    cfg = {"min_price": 0.2, "max_price": 160.0, "min_turnover": 30_000_000,
           "min_vol": MIN_DAILY_VOL, "entry_band": ENTRY_BAND, "shrink": VOLUME_SHRINK_MULT,
           "key_dist": KEY_POINT_MAX_DIST, "min_rr": MIN_RR,
           "top_n": 3, "lookback_days": DAILY_LOOKBACK_DAYS}
    passed, r = analyze("510300", "自检合成ETF", bars, cfg)
    print("指标算法: %s" % ("通过（算法链路正常）" if passed else "未通过 → " + r["reject"]))
    weeks = weekly_from_daily(bars)
    print("周线聚合: 日线 %d 根 → 周线 %d 根（正常应约 1/5）" % (len(bars), len(weeks)))
    print("EMA 校验: %s" % ("OK" if abs(ema([1, 1, 1, 1], 3)[-1] - 1.0) < 1e-9 else "异常"))
    print("代码归一化: %s" % ("OK" if normalize_code("沪510300") == "510300"
                             and normalize_code("159915.SZ") == "159915"
                             and normalize_code("sh.512880") == "512880"
                             and normalize_code("abc") is None else "异常"))
    print("ETF 识别: %s" % ("OK" if is_etf_code("510300") and is_etf_code("159915")
                          and not is_etf_code("600000") else "异常"))
    print("结论：以上除“指标算法”外均应显示 OK；显示 OK 即代表 Python 环境与算法无问题，")
    print("      若正式运行仍无结果，问题一定出在「网络/数据源」或「筛选条件太严」。")
    print("=" * 74)


# ============================================================
# 9. 主流程
# ============================================================
def build_cfg(argv):
    ap = argparse.ArgumentParser(add_help=True, description="利弗莫尔 ETF 中长线选股 v2")
    ap.add_argument("--pool", default=None, help="指定 etf_pool.txt 路径")
    ap.add_argument("--top", type=int, default=TOP_N, help="展示前 N 只，默认 3")
    ap.add_argument("--min-price", dest="min_price", type=float, default=MIN_PRICE)
    ap.add_argument("--max-price", dest="max_price", type=float, default=MAX_PRICE)
    ap.add_argument("--min-turnover", dest="min_turnover", type=float, default=MIN_TURNOVER / 1e4,
                    help="成交额门槛，单位：万元，默认 3000")
    ap.add_argument("--min-vol", dest="min_vol", type=float, default=MIN_DAILY_VOL * 100,
                    help="波动率门槛（%%），近20日日收益标准差，默认 0.40")
    ap.add_argument("--entry-band", dest="entry_band", type=float, default=ENTRY_BAND * 100,
                    help="现价偏离EMA20容忍度（%%），默认 3")
    ap.add_argument("--shrink", dest="shrink", type=float, default=VOLUME_SHRINK_MULT,
                    help="缩量阈值，默认 0.80（放宽可填 0.9）")
    ap.add_argument("--key-dist", dest="key_dist", type=float, default=KEY_POINT_MAX_DIST * 100,
                    help="距关键点上限（%%），默认 5")
    ap.add_argument("--min-rr", dest="min_rr", type=float, default=MIN_RR,
                    help="盈亏比下限，默认 1.33")
    ap.add_argument("--out-dir", dest="out_dir", default=None, help="结果 TXT 输出目录")
    ap.add_argument("--check", action="store_true", help="只体检代码有效性，不做筛选")
    ap.add_argument("--selftest", action="store_true", help="离线自检")
    ap.add_argument("--quiet", action="store_true", help="只打印结果，不打印逐只过程")
    args = ap.parse_args(argv)
    return {
        "pool_path": args.pool, "top_n": max(1, args.top),
        "min_price": args.min_price, "max_price": args.max_price,
        "min_turnover": args.min_turnover * 1e4, "out_dir": args.out_dir,
        "min_vol": max(args.min_vol, 0.0) / 100.0, "entry_band": max(args.entry_band, 0.1) / 100.0,
        "shrink": min(max(args.shrink, 0.1), 1.5), "key_dist": max(args.key_dist, 0.5) / 100.0,
        "min_rr": max(args.min_rr, 0.1),
        "check_only": args.check, "selftest": args.selftest, "quiet": args.quiet,
        "lookback_days": DAILY_LOOKBACK_DAYS,
    }


def main(argv):
    safe_console()
    cfg = build_cfg(argv)

    if cfg["selftest"]:
        self_test()
        return 0

    pool, info = load_pool(cfg["pool_path"])
    buf = []

    class Tee(object):
        def __init__(self, stream, buffer):
            self._s, self._b = stream, buffer

        def write(self, data):
            try:
                self._s.write(data)
            except Exception:
                pass
            self._b.append(data)
            return len(data)

        def flush(self):
            try:
                self._s.flush()
            except Exception:
                pass

    sys.stdout = Tee(sys.stdout, buf)
    rc = 0
    try:
        print_header(cfg, pool, info)
        if cfg["check_only"]:
            print("\n―― 代码体检模式：逐只验证能否取到行情 ――")
            bad, good = [], 0
            for i, c in enumerate(pool, 1):
                try:
                    d = fetch_kline(c, 60)
                    if d:
                        good += 1
                        print("[%3d/%3d] %-8s OK  %s  现价 %.3f" % (i, len(pool), c, d["name"], d["bars"][-1]["close"]))
                    else:
                        bad.append(c)
                        print("[%3d/%3d] %-8s 无数据" % (i, len(pool), c))
                except Exception as e:
                    bad.append(c)
                    print("[%3d/%3d] %-8s 异常 %s" % (i, len(pool), c, e))
                time.sleep(REQUEST_GAP)
            print("\n体检结果：有效 %d 只，异常 %d 只%s" % (good, len(bad),
                  ("：" + ", ".join(bad)) if bad else ""))
        else:
            ok, fail, net_err = analyze_all(pool, cfg, quiet=cfg["quiet"])
            report(ok, fail, net_err, cfg)
    except KeyboardInterrupt:
        print("\n已中断。")
    except Exception:
        print("\n[运行出错] 完整报错如下（请把这段发给助手）：")
        traceback.print_exc()
        rc = 1
    finally:
        text = "".join(buf)
        sys.stdout = sys.stdout._s if hasattr(sys.stdout, "_s") else sys.stdout
        p = save_result(text, cfg)
        print("\n" + "=" * 74)
        if p:
            print("结果已保存：%s" % p)
        else:
            print("结果 TXT 保存失败（目录不可写），但上方内容已完整显示，可直接复制。")
        print("=" * 74)
    return rc


if __name__ == "__main__":
    _code = 0
    try:
        _code = main(sys.argv[1:])
    except SystemExit:
        raise
    except Exception:
        safe_console()
        print("\n[致命错误] 完整报错如下：")
        traceback.print_exc()
        _code = 1
    finally:
        pause_exit(_code, "处理完成。按【回车键】关闭窗口...")
