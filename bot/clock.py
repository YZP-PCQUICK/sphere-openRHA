"""Temporal context: what time of day it is, what season, what festival.

Kept separate from the engine so both replies and proactive messages share one
source of truth, and so the wording cannot drift between the two.
"""

from datetime import date, datetime

# 公历节日：(月, 日) -> 名称
SOLAR_FESTIVALS = {
    (1, 1): "元旦",
    (2, 14): "情人节",
    (3, 8): "妇女节",
    (3, 12): "植树节",
    (4, 1): "愚人节",
    (5, 1): "劳动节",
    (5, 4): "青年节",
    (6, 1): "儿童节",
    (7, 1): "建党节",
    (8, 1): "建军节",
    (9, 10): "教师节",
    (10, 1): "国庆节",
    (12, 24): "平安夜",
    (12, 25): "圣诞节",
}

# 农历节日（2026-2030），(年, 月, 日) -> 名称
LUNAR_FESTIVALS = {
    (2026, 1, 1): "春节",
    (2026, 1, 15): "元宵节",
    (2026, 5, 5): "端午节",
    (2026, 8, 15): "中秋节",
    (2027, 1, 1): "春节",
    (2027, 1, 15): "元宵节",
    (2027, 5, 5): "端午节",
    (2027, 8, 15): "中秋节",
    (2028, 1, 1): "春节",
    (2028, 1, 15): "元宵节",
    (2028, 5, 5): "端午节",
    (2028, 8, 15): "中秋节",
    (2029, 1, 1): "春节",
    (2029, 1, 15): "元宵节",
    (2029, 5, 5): "端午节",
    (2029, 8, 15): "中秋节",
    (2030, 1, 1): "春节",
    (2030, 1, 15): "元宵节",
    (2030, 5, 5): "端午节",
    (2030, 8, 15): "中秋节",
}

# 这些节日按公历日期匹配（春节/中秋等农历节日在上面按年份精确列出）
LUNAR_SOLAR_DATES = {
    (2026, 2, 17): "春节",
    (2026, 3, 3): "元宵节",
    (2026, 6, 19): "端午节",
    (2026, 9, 25): "中秋节",
    (2027, 2, 6): "春节",
    (2027, 2, 20): "元宵节",
    (2027, 6, 9): "端午节",
    (2027, 9, 15): "中秋节",
    (2028, 1, 26): "春节",
    (2028, 2, 9): "元宵节",
    (2028, 5, 28): "端午节",
    (2028, 10, 3): "中秋节",
    (2029, 2, 13): "春节",
    (2029, 2, 27): "元宵节",
    (2029, 6, 16): "端午节",
    (2029, 9, 22): "中秋节",
    (2030, 2, 3): "春节",
    (2030, 2, 17): "元宵节",
    (2030, 6, 5): "端午节",
    (2030, 9, 12): "中秋节",
}

# 可移动的节日
MOVEABLE = {
    "母亲节": [(2026, 5, 10), (2027, 5, 9), (2028, 5, 14), (2029, 5, 13), (2030, 5, 12)],
    "父亲节": [(2026, 6, 21), (2027, 6, 20), (2028, 6, 18), (2029, 6, 17), (2030, 6, 16)],
    "情人节": [(2026, 2, 14)],
}

WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def season_of(day: date) -> str:
    m = day.month
    if m in (3, 4, 5):
        return "春天"
    if m in (6, 7, 8):
        return "夏天"
    if m in (9, 10, 11):
        return "秋天"
    return "冬天"


def part_of_day(hour: int) -> str:
    if hour < 5:
        return "凌晨"
    if hour < 8:
        return "清晨"
    if hour < 11:
        return "早上"
    if hour < 13:
        return "中午"
    if hour < 17:
        return "下午"
    if hour < 19:
        return "傍晚"
    if hour < 23:
        return "晚上"
    return "深夜"


def festivals_on(day: date) -> list:
    names = []
    key = (day.month, day.day)
    if key in SOLAR_FESTIVALS:
        names.append(SOLAR_FESTIVALS[key])
    year_key = (day.year, day.month, day.day)
    if year_key in LUNAR_SOLAR_DATES:
        names.append(LUNAR_SOLAR_DATES[year_key])
    for name, dates in MOVEABLE.items():
        if year_key in dates and name not in names:
            names.append(name)
    return names


def is_school_term(day: date) -> bool:
    m, d = day.month, day.day
    if m in (7, 8):
        return False
    if m == 1:
        # 寒假大致从 1 月中旬开始
        return d < 15
    if m == 2:
        return d > 20
    return True


def describe(now: datetime = None) -> dict:
    now = now or datetime.now()
    part = part_of_day(now.hour)
    festivals = festivals_on(now.date())
    return {
        "part": part,
        "season": season_of(now.date()),
        "weekday": WEEKDAYS[now.weekday()],
        "festivals": festivals,
        "school": is_school_term(now.date()),
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M"),
        "month": now.month,
        "day": now.day,
        "hour": now.hour,
    }


def prompt_line(now: datetime = None) -> str:
    """给模型看的自然语言描述，含常识约束，避免她说出不合时宜的话。"""
    info = describe(now)
    bits = [f"现在是{info['date']} {info['weekday']} {info['time']}，{info['part']}，{info['season']}"]
    if info["festivals"]:
        bits.append("今天是" + "、".join(info["festivals"]))
    lines = ["【现在】" + "，".join(bits)]

    hints = []
    if info["part"] == "凌晨":
        hints.append("正常人这会儿都在睡觉，除非对方先找你说睡不着，否则别主动聊天")
    elif info["part"] == "深夜":
        hints.append("已经很晚了，说话要轻一点，别拉着人聊太久")
    elif info["part"] == "清晨":
        hints.append("刚起床，别说太多")
    elif info["part"] == "早上" and info["school"]:
        hints.append("上学时间，可能在上课或赶路")
    elif info["part"] == "中午":
        hints.append("可能是吃饭或午休的时间")
    elif info["part"] == "晚上" and info["school"]:
        hints.append("晚上可能是写作业或休息的时间")

    if info["season"] == "冬天":
        hints.append("天冷，可以顺口提醒穿暖和点")
    elif info["season"] == "夏天":
        hints.append("天热，可以提一句热或空调")

    if not info["school"]:
        hints.append("现在是假期")
    if info["festivals"]:
        hints.append("可以自然地带一句节日相关的话，但别硬凑")

    if hints:
        lines.append("；".join(hints))
    return "\n".join(lines)
