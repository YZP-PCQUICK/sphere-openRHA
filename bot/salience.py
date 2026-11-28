"""记忆权重：参考 A-Memorix / MemoryBank 的设计。

三条原则（和早期版本不同）：

1. **Episode 本身不衰减** —— "某天聊过什么"是既定事实，不会因为时间久就变得不真。
   衰减的是**关系**（谁最近在做什么、什么状态还成立），不是记忆条目。
2. **被动使用和明确提到要区分** —— AI 自己检索到只加一点点，用户主动提起才大幅加强，
   避免模型反复引用自己导致记忆虚高。
3. **降级而不是删除** —— 低于阈值只降低展示详略，不直接从记忆里抹掉。
"""

import math
import re
from datetime import datetime

# 展示等级：越重要越详细
LEVELS = (
    (0.75, "core"),      # 核心：完整
    (0.5, "solid"),      # 稳固：约 70%
    (0.25, "faint"),     # 模糊：约 35%
    (0.0, "fading"),     # 快忘了：不展示
)

# 加强系数（A-Memorix 的取值）
ALPHA = {
    "passive": 0.05,     # AI 自己检索命中
    "explicit": 0.5,     # 用户明确提到
}


def level_of(importance):
    for threshold, name in LEVELS:
        if importance >= threshold:
            return name
    return "fading"


def reinforce(importance, alpha=ALPHA["explicit"], ceiling=1.0):
    """加强：按剩余空间增长，越接近上限涨得越慢。"""
    importance = max(0.0, min(1.0, float(importance)))
    gap = max(0.0, ceiling - importance)
    return round(min(ceiling, importance + alpha * (0.35 + gap)), 4)


def decay_relation(weight, hours, half_life_hours=24.0):
    """关系权重的衰减。A-Memorix 用 24 小时半衰期。"""
    if hours <= 0:
        return weight
    factor = 0.5 ** (hours / max(1.0, half_life_hours))
    return round(max(0.0, float(weight) * factor), 4)


def reinforce_relation(weight, alpha=ALPHA["passive"], ceiling=1.0):
    return reinforce(weight, alpha, ceiling)


def years_ago_text(days):
    if days < 1:
        return "今天"
    if days < 2:
        return "昨天"
    if days < 30:
        return f"{int(days)}天前"
    if days < 365:
        return f"{int(days / 30)}个月前"
    return f"{days / 365:.1f}年前"


def render(text, importance):
    """按权重决定展示多详细。低权重不删除，只是说得简略。"""
    text = str(text or "").strip()
    if not text:
        return ""
    level = level_of(importance)
    if level == "core":
        return text
    if level == "solid":
        cut = max(40, int(len(text) * 0.7))
        head = text[:cut]
        for sep in ("。", "；", "，", "、"):
            pos = head.rfind(sep)
            if pos >= 30:
                return head[: pos + 1]
        return head
    if level == "faint":
        cut = max(16, int(len(text) * 0.35))
        head = text[:cut]
        for sep in ("。", "；", "，"):
            pos = head.rfind(sep)
            if pos >= 12:
                return head[: pos + 1]
        return head.rstrip() + "…"
    # fading：仍然给一个极简提示，而不是完全消失（降级而非删除）
    return text[:20].rstrip() + "…"


def fresh(importance=0.5, boost=0.0):
    return round(min(1.0, max(0.0, importance + boost)), 4)


def age_days(since):
    if not since:
        return 0.0
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            then = datetime.strptime(str(since)[:16], fmt)
            return max(0.0, (datetime.now() - then).total_seconds() / 86400)
        except ValueError:
            continue
    return 0.0


# ---------- 轻量语义近似（网关不支持 embedding，用二字组重合度代替） ----------

_STOP = {
    "我们", "你们", "他们", "什么", "这个", "那个", "现在", "今天", "明天", "昨天",
    "可以", "就是", "一个", "没有", "知道", "觉得", "还是", "但是", "因为", "所以",
    "自己", "这样", "那样", "时候", "东西", "事情", "有点", "真的", "然后", "已经",
    "不是", "这么", "那么", "怎么", "一些", "不过", "如果", "虽然",
}


def topics_in(text):
    """二字滑动窗口切词，去常见词。"""
    text = str(text or "")
    words = set()
    for run in re.findall(r"[一-龥]+", text):
        for i in range(len(run) - 1):
            w = run[i : i + 2]
            if w not in _STOP:
                words.add(w)
    return words


def overlap_score(a, b):
    """重合度 = 命中数 / 较少一方的词数。短句也能匹配上。"""
    wa, wb = topics_in(a), topics_in(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / max(1, min(len(wa), len(wb)))


def similarity(a, b):
    """对称相似度（Jaccard），用于去重和聚类。"""
    wa, wb = topics_in(a), topics_in(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / max(1, len(wa | wb))
