"""把「tyf」这种缩写对到「唐义峰」上。

用户记不住备注名，或者只是懒得打全，常见的叫法有：
- 拼音首字母  tyf       -> 唐义峰
- 全拼        tangyifeng -> 唐义峰
- 同音字      唐一峰 / 唐亦峰 -> 唐义峰（拼音一样）
- 子串        义峰       -> 唐义峰
- 带后缀      唐义峰老师  -> 唐义峰

有意不做的事：**不做编辑距离近似**。「张三」和「张山」只差一个字，
但那是两个人；猜错会把私聊发给别人，代价太大。
同音是安全的（拼音完全一致），编辑距离不是。
"""
import re

try:
    from pypinyin import Style, lazy_pinyin

    _HAS_PINYIN = True
except ImportError:  # pragma: no cover
    _HAS_PINYIN = False

# 名字里这些字符不参与匹配（emoji、括号、状态后缀等）
_NOISE = re.compile(r"[\s　()（）\[\]【】<>《》\-_.·,，、|/\\*#@!！?？~～]+")


def _clean(name):
    return _NOISE.sub("", str(name or "")).strip().lower()


def _syllables(name):
    """逐字拼音，保留对应关系，用来判同音。"""
    if not _HAS_PINYIN:
        return []
    try:
        # heteronym=False 取最常用读音，稳定
        return lazy_pinyin(str(name or ""), style=Style.NORMAL, errors="default")
    except Exception:  # noqa: BLE001
        return []


def _flatten(name):
    return "".join(_syllables(name)).lower()


def _initials(name):
    if not _HAS_PINYIN:
        return ""
    try:
        return "".join(
            lazy_pinyin(str(name or ""), style=Style.FIRST_LETTER, errors="default")
        ).lower()
    except Exception:  # noqa: BLE001
        return ""


class Index:
    """把一批名字建成可模糊查询的表。"""

    def __init__(self, names):
        self.rows = []
        for n in names:
            c = _clean(n)
            if not c:
                continue
            syl = _syllables(n)
            self.rows.append(
                {
                    "name": str(n),
                    "clean": c,
                    "flat": _flatten(n),
                    "initials": _initials(n),
                    "syl": syl,
                }
            )

    def __len__(self):
        return len(self.rows)

    def find(self, query, limit=5):
        """返回 [(名字, 分数, 说明)]，最好在前。空列表表示没找到。"""
        q_raw = str(query or "").strip()
        if not q_raw:
            return []
        q = _clean(q_raw)
        if not q:
            return []
        q_flat = _flatten(q_raw)
        q_ini = _initials(q_raw)

        scored = []
        for r in self.rows:
            score, why = self._score(q, q_flat, q_ini, r)
            if score > 0:
                scored.append((r["name"], score, why))

        scored.sort(key=lambda x: -x[1])
        return scored[:limit]

    @staticmethod
    def _score(q, q_flat, q_ini, r):
        # 完全一样
        if q == r["clean"]:
            return 100, "完全一致"
        # 全拼完全一致（含同音字：唐一峰/唐义峰 都是 tangyifeng）
        if q_flat and q_flat == r["flat"]:
            return 95, "同音"
        # 首字母完全一致（tyf -> 唐义峰）
        if q_ini and len(q_ini) >= 2 and q_ini == r["initials"]:
            return 90, "首字母"
        # 首字母是对方的前缀
        if q_ini and len(q_ini) >= 2 and r["initials"].startswith(q_ini):
            return 80, "首字母前缀"
        # 子串（义峰 -> 唐义峰）
        if len(q) >= 2 and q in r["clean"]:
            # 越靠近开头越可信
            return 70 - r["clean"].index(q), "包含"
        # 拼音子串（tangyi -> 唐义峰）
        if len(q_flat) >= 3 and q_flat in r["flat"]:
            return 60, "拼音包含"
        # 首字母子串（yf -> 唐义峰）
        if len(q_ini) >= 2 and q_ini in r["initials"]:
            return 50, "首字母包含"
        return 0, ""


def match(names, query, limit=5):
    """一次性查询（不缓存索引时用）。"""
    return Index(names).find(query, limit)


def best(names, query):
    """取最匹配的一个。返回 (名字, 说明, 所有候选) 或 (None, 原因, 候选)。"""
    hits = match(names, query, limit=5)
    if not hits:
        return None, "没找到", []
    top = hits[0]
    # 同分且不止一个 -> 有歧义，让用户说清楚
    same = [h for h in hits if h[1] == top[1]]
    if len(same) > 1:
        return None, "有歧义", [h[0] for h in same]
    return top[0], top[2], [h[0] for h in hits]
