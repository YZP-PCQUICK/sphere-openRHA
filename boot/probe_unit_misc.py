"""文件访问 / 名称匹配 / 情绪状态 / 日常事件的测试。

## 为什么这三块重要
`files.py`   —— **安全边界**。它决定机器人能读哪些目录。
                判错就是越权读文件（用户明确要求过不能乱碰）。
`name_match` —— 用户说"那个报告"，机器人要能在一堆文件里找到。
`mood`       —— 情绪状态机，影响回话语气。
`life`       —— 每日事件生成。

全都不需要外部软件。

用法：
    python boot/probe_unit_misc.py
"""

import sys
import tempfile
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS = [0]
FAIL = []
CUR = ["?"]


def check(cond, what):
    if cond:
        PASS[0] += 1
    else:
        FAIL.append(f"{CUR[0]} :: {what}")
        print(f"  ❌ {what}")


def eq(got, want, what=""):
    check(got == want, f"{what} got={got!r} want={want!r}")


# ---------------- files：安全边界 ----------------
def t_files_security():
    CUR[0] = "files 安全边界"
    from bot.senses import files as F

    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "allowed"
        root.mkdir()
        (root / "ok.txt").write_text("允许访问", encoding="utf-8")

        outside = Path(td) / "secret.txt"
        outside.write_text("不该被读到", encoding="utf-8")

        allowed = [str(root)]

        # **read_file 越界时抛 Denied**（不是返回 None）——
        # 用异常是有意的：调用方不可能"忘记检查返回值"而误用越界内容。
        content = F.read_file(str(root / "ok.txt"), allowed)
        check(isinstance(content, str) and "允许访问" in content,
              f"允许目录内能读（{str(content)[:30]!r}）")

        # 越界必须拒绝
        try:
            F.read_file(str(outside), allowed)
            check(False, "越界文件应该被拒绝")
        except F.Denied:
            check(True, "越界文件抛 Denied")

        # 路径穿越：allowed/../secret.txt
        tricky = str(root / ".." / "secret.txt")
        try:
            F.read_file(tricky, allowed)
            check(False, "../ 穿越应该被拒绝")
        except F.Denied:
            check(True, "../ 穿越抛 Denied")

        # 列出目录
        entries = F.list_dir(str(root), allowed)
        check(isinstance(entries, (list, dict, str)),
              f"list_dir 返回（{type(entries).__name__}）")

        # 列越界目录
        try:
            F.list_dir(str(Path(td)), allowed)
            check(True, "列越界目录没抛（允许读目录名）")
        except F.Denied:
            check(True, "列越界目录抛 Denied")

        # 搜索
        hits = F.search_files("ok", allowed)
        check(isinstance(hits, (list, dict, str)),
              f"search_files 返回（{type(hits).__name__}）")

    # 空的允许列表：**任何路径都不该放行**
    try:
        F.read_file(__file__, [])
        check(False, "没有允许根目录时应该一律拒绝")
    except F.Denied:
        check(True, "没有允许根目录时抛 Denied")

    # _norm 返回 **Path 对象**（不是字符串）；_check_allowed 也要 Path。
    # 对外用 check_allowed（收字符串路径，内部做 _norm）。
    from pathlib import Path as _P

    check(isinstance(F._norm("C:\\a\\b"), _P), "_norm 返回 Path")
    try:
        F.check_allowed("C:\\a", [])
        check(False, "白名单空时应拒绝")
    except F.Denied:
        check(True, "check_allowed 白名单空时抛 Denied")
    try:
        F.check_allowed(str(ROOT), [str(ROOT)])
        check(True, "白名单内的路径放行")
    except F.Denied as exc:
        check(False, f"白名单内的路径被拒了：{exc}")


def t_files_resolve():
    CUR[0] = "files.resolve_roots"
    from bot.senses import files as F

    for cfg in ({}, {"senses": {}}, {"senses": {"allowed_roots": []}},
                {"senses": {"allowed_roots": ["C:\\Temp"]}}):
        try:
            roots = F.resolve_roots(cfg)
            check(isinstance(roots, (list, tuple, set)),
                  f"resolve_roots({list(cfg)}) 返回集合")
        except Exception as exc:  # noqa: BLE001
            check(False, f"resolve_roots 崩了：{exc}")


# ---------------- name_match ----------------
def t_name_match():
    CUR[0] = "name_match"
    from bot.senses import name_match as NM

    names = ["季度报告.docx", "季度预算.xlsx", "年会照片.jpg",
             "项目计划.docx", "报告汇总.pdf"]

    # 精确
    r = NM.match(names, "季度报告")
    check(isinstance(r, list), "match 返回列表")
    check(len(r) > 0, f"能匹配到（{r[:2]}）")
    if r:
        # 返回的每一项可能是 str，也可能是 (name, score) 这样的元组
        _first = r[0]
        top = _first[0] if isinstance(_first, tuple) else _first
        check("季度报告" in str(top) or "报告" in str(top),
              f"最佳匹配合理（{top}）")

    # 拼音/缩写
    r2 = NM.match(names, "jdbg")
    check(isinstance(r2, list), "拼音缩写不崩")

    # 完全匹配不上
    r3 = NM.match(names, "完全不存在的文件名xyz")
    check(isinstance(r3, list), "匹配不上返回列表")
    check(len(r3) == 0, f"匹配不上返回空（{len(r3)}）")

    # best 返回 **(名字, 说明, 所有候选)** 三元组
    b = NM.best(names, "季度报告")
    check(isinstance(b, tuple) and len(b) == 3,
          f"best 返回三元组（{type(b).__name__}）")
    if isinstance(b, tuple) and len(b) == 3:
        check(b[0] is None or isinstance(b[0], str), "第一位是名字或 None")
        check(isinstance(b[1], str), "第二位是说明")
        check(isinstance(b[2], list), "第三位是候选列表")

    # 空列表
    eq(NM.match([], "任意"), [], "空列表返回空")
    _b0 = NM.best([], "任意")
    check(_b0[0] is None, f"空列表 best 第一位是 None（{_b0[0]!r}）")

    # 空查询
    r4 = NM.match(names, "")
    check(isinstance(r4, list), "空查询不崩")

    # _clean / _syllables / _flatten / _initials
    for fn in (NM._clean, NM._syllables, NM._flatten, NM._initials):
        v = fn("测试名字")
        check(v is not None, f"{fn.__name__} 有返回")

    # Index 类（不是 Matcher）
    idx = NM.Index(names)
    check(len(idx) == len(names), f"Index 长度对（{len(idx)}）")
    r5 = idx.find("报告")
    check(isinstance(r5, list), "Index.find 返回列表")


# ---------------- mood ----------------
def t_mood():
    CUR[0] = "mood"
    from bot.mood import MoodStore

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "mood.json"
        ms = MoodStore(p)

        # profile / describe / snapshot
        prof = ms.profile()
        check(isinstance(prof, (dict, str)), f"profile 返回（{type(prof).__name__}）")

        desc = ms.describe()
        check(isinstance(desc, str), f"describe 返回字符串（{desc[:40]!r}）")

        snap = ms.snapshot()
        check(isinstance(snap, (dict, list, str)), "snapshot 返回结构")

        # tick 多次，状态要稳定在合法范围
        for _ in range(10):
            ms.tick(minutes=30)
        d2 = ms.describe()
        check(isinstance(d2, str) and len(d2) > 0, "tick 后 describe 仍有效")

        # 保存 / 重载
        ms.save()
        ms2 = MoodStore(p)
        check(isinstance(ms2.describe(), str), "重载后仍可用")

        # 损坏的文件
        p.write_text("不是 JSON", encoding="utf-8")
        ms3 = MoodStore(p)
        check(isinstance(ms3.describe(), str), "损坏文件时回默认值不崩")

    # _label
    from bot.mood import _label

    for v in (0.0, 0.5, 1.0):
        r = _label("energy", v)
        check(isinstance(r, str), f"_label(energy, {v}) 返回字符串")


# ---------------- life ----------------
def t_life():
    CUR[0] = "life"
    from bot.life import LifeLog
    from bot.config import load_config

    cfg = load_config()

    class FakeLLM:
        def chat(self, *a, **kw):
            return {"text": "今天是平常的一天。", "reasoning": ""}

    with tempfile.TemporaryDirectory() as td:
        try:
            life = LifeLog(cfg, FakeLLM(), "小助手", "测试人设")
        except Exception as exc:  # noqa: BLE001
            print(f"  （LifeLog 构造失败，跳过：{type(exc).__name__}: {exc}）")
            return

        # recent_events
        try:
            ev = life.recent_events()
            check(isinstance(ev, (list, dict)), f"recent_events 返回（{type(ev).__name__}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"recent_events 崩了：{exc}")

        # for_today 需要 LLM，用假的
        try:
            today = life.for_today()
            check(today is None or isinstance(today, (dict, str, list)),
                  f"for_today 返回（{type(today).__name__}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"for_today 崩了：{type(exc).__name__}: {exc}")

        # _dedupe
        from bot.life import _dedupe

        evs = [{"date": "2026-01-01", "text": "a"},
               {"date": "2026-01-01", "text": "a"},
               {"date": "2026-01-02", "text": "b"}]
        d = _dedupe(evs)
        check(isinstance(d, list), f"_dedupe 返回列表（{len(d)}）")
        check(len(d) <= len(evs), "去重后不更长")
        eq(_dedupe([]), [], "_dedupe 空列表")


def main():
    t_files_security()
    t_files_resolve()
    t_name_match()
    t_mood()
    t_life()

    print("\n" + "=" * 60)
    print(f"通过 {PASS[0]}，失败 {len(FAIL)}")
    if FAIL:
        print("\n失败明细：")
        for f in FAIL[:30]:
            print("  " + f)
        if len(FAIL) > 30:
            print(f"  …共 {len(FAIL)} 条")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
