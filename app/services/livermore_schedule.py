"""周期/补跑时刻计算（plan §5.3、§7.4）：严格基于已确认交易日历证据，不把请求末端冒充已确认末端，不靠工作日猜测。"""

from __future__ import annotations

import calendar as _pycal
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

BJ_TZ = ZoneInfo("Asia/Shanghai")

# 沪深市场连续休市上限（含春节/国庆长假与前后周末）：正常不超过 12 天，18 天用于识别内部缺洞
MAX_CALENDAR_GAP_DAYS = 18


def _iso_week_sunday(d: date) -> date:
    return d + timedelta(days=6 - d.weekday())


def _month_last_day(year: int, month: int) -> date:
    return date(year, month, _pycal.monthrange(year, month)[1])


def _only_weekends_after(d: date, end_inclusive: date) -> bool:
    """判断 (d, end_inclusive] 内是否全为周六/周日（沪深市场周六日绝不开市，剩余 0 个工作日即无需下月/下周日历亦可证明周期末）。"""
    cur = d + timedelta(days=1)
    while cur <= end_inclusive:
        if cur.weekday() < 5:
            return False
        cur += timedelta(days=1)
    return True


def calendar_is_internally_continuous(days: list[str] | None, *, max_gap_days: int = MAX_CALENDAR_GAP_DAYS) -> bool:
    """核验已排序交易日序列自身无内部断洞（不宣称序列首尾之外已被覆盖）。"""
    if not days:
        return False
    try:
        sdays = sorted(set(days))
        prev = date.fromisoformat(sdays[0])
        for ds in sdays[1:]:
            cur = date.fromisoformat(ds)
            if (cur - prev).days > max_gap_days:
                return False
            prev = cur
        return True
    except Exception:
        return False


def cycle_target_days(cycle: str, calendar: list[str]) -> list[str]:
    """从已确认且内部连续的交易日序列中提取已被证明的周期目标日（R2-04）。

    - daily: 序列内每个已确认交易日；
    - weekly: 仅当 (last_d, 周日] 内已无工作日（即周五已出现），或序列内存在严格晚于该周周日的后续已确认交易日时，该周最后交易日才被证明；
    - monthly: 仅当 (last_d, 自然月末] 内已无工作日（如月末交易日即为自然月末或周五后仅剩周末），
               或序列内存在严格晚于该自然月末的下月已确认交易日时，该月最后交易日才被证明。
    """
    if not calendar or not calendar_is_internally_continuous(calendar):
        return []
    days = sorted(set(calendar))
    max_confirmed = days[-1]
    if cycle == "daily":
        return days
    if cycle == "weekly":
        weeks: dict[tuple[int, int], str] = {}
        for d in days:
            iso = date.fromisoformat(d).isocalendar()
            key = (iso[0], iso[1])
            weeks[key] = max(weeks.get(key, d), d)
        valid_weeks = []
        for last_d in weeks.values():
            last_dt = date.fromisoformat(last_d)
            w_end = _iso_week_sunday(last_dt)
            if _only_weekends_after(last_dt, w_end) or max_confirmed > w_end.isoformat():
                valid_weeks.append(last_d)
        return sorted(valid_weeks)
    if cycle == "monthly":
        months: dict[tuple[int, int], str] = {}
        for d in days:
            dd = date.fromisoformat(d)
            key = (dd.year, dd.month)
            months[key] = max(months.get(key, d), d)
        valid_months = []
        for (y, m), last_d in months.items():
            last_dt = date.fromisoformat(last_d)
            m_end = _month_last_day(y, m)
            if _only_weekends_after(last_dt, m_end) or max_confirmed > m_end.isoformat():
                valid_months.append(last_d)
        return sorted(valid_months)
    return []


def next_due(
    cycle: str,
    run_time: str,
    after: datetime,
    calendar: list[str],
) -> datetime | None:
    """after 之后的第一个已被日历证据证明的有效周期时刻（北京时间，含时区）。"""
    if not calendar or not calendar_is_internally_continuous(calendar):
        return None
    sdays = sorted(set(calendar))
    after_bj = after.astimezone(BJ_TZ)
    after_d = after_bj.date()
    after_s = after_d.isoformat()

    # after 所在日期必须落在该连续日历区间内（after_s 在日历中，或被前后不超过 18 天的交易日夹逼）
    before = [d for d in sdays if d <= after_s]
    after_or_eq = [d for d in sdays if d >= after_s]
    if not before or not after_or_eq:
        return None
    if (after_d - date.fromisoformat(before[-1])).days > MAX_CALENDAR_GAP_DAYS:
        return None
    if (date.fromisoformat(after_or_eq[0]) - after_d).days > MAX_CALENDAR_GAP_DAYS:
        return None

    hh, mm = run_time.split(":")
    t = time(int(hh), int(mm))
    for d in cycle_target_days(cycle, sdays):
        slot = datetime.combine(date.fromisoformat(d), t, tzinfo=BJ_TZ)
        if slot > after_bj:
            return slot
    return None


def slot_key(pool_id: int, d_date: str, cycle: str) -> str:
    return f"task:{pool_id}:{d_date}:{cycle}"


def retry_deadline(slot_first_at: datetime, attempt_no: int) -> datetime | None:
    """第 attempt_no 轮（2/3）的计划开始时刻；晚于 21:30 则不再补跑。"""
    from app.services import livermore_limits as L

    if attempt_no < 2 or attempt_no > L.RETRY_MAX_ATTEMPTS:
        return None
    offset = L.RETRY_OFFSET_MINUTES[attempt_no - 2]
    base = slot_first_at.astimezone(BJ_TZ)
    planned = base + timedelta(minutes=offset)
    cutoff = datetime.combine(base.date(), time(21, 30), tzinfo=BJ_TZ)
    if planned > cutoff:
        return None
    return planned
