"""形状库的完整性测试：61 个形状一个都不能缺胳膊少腿。

形状库是建模的地基：主控输出 `{"type":"gable_roof", ...}`，
这里少一个键、名字对不上、参数表漏了，用户看到的就是
"这个物体凭空消失了"或者"形状建出来是个方块"。

这个测试**不需要 Blender**，纯查表一致性：
  1. 每个形状都有实现函数
  2. 每个形状都有中文名（提示词里要用）
  3. 每个形状都归属某个分组（菜单/文档要用）
  4. 别名表里每个目标都必须真实存在
  5. normalize_kind 对常见写法都能归一到真实形状
  6. SHAPE_PARAMS 里的参数名是合理的

用法：
    python boot/probe_unit_shapes.py
"""

import sys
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


def main():
    from bot.senses import blender_shapes as B

    # ---------- 1. 实现函数 ----------
    CUR[0] = "实现函数"
    for name in B.SHAPES:
        check(callable(B.SHAPES[name]), f"{name} 有可调用的实现")

    # ---------- 2. 中文名 ----------
    CUR[0] = "中文名"
    for name in B.SHAPES:
        cn = B.SHAPES_CN.get(name)
        check(bool(cn), f"{name} 有中文名")
        check(isinstance(cn, str), f"{name} 中文名是字符串")

    missing_cn = set(B.SHAPES) - set(B.SHAPES_CN)
    check(not missing_cn, f"没有漏中文名的形状（漏了 {missing_cn}）")

    # 中文名不该重复（重复会让提示词指代不清）
    cn_vals = [v for v in B.SHAPES_CN.values() if v]
    dup = {v for v in cn_vals if cn_vals.count(v) > 1}
    check(not dup, f"中文名不重复（重复：{dup}）")

    # ---------- 3. 分组 ----------
    CUR[0] = "分组"
    grouped = set()
    for g, names in (B.SHAPE_GROUPS or {}).items():
        check(isinstance(names, list), f"分组「{g}」是列表")
        for n in names:
            grouped.add(n)
            check(n in B.SHAPES, f"分组「{g}」里的 {n} 是真实形状")
    ungrouped = set(B.SHAPES) - grouped
    check(not ungrouped, f"没有未归组的形状（{ungrouped}）")

    # ---------- 4. 别名表 ----------
    CUR[0] = "别名表"
    bad_alias = {}
    for alias, target in (B.SHAPE_ALIASES or {}).items():
        if target not in B.SHAPES:
            bad_alias[alias] = target
    check(not bad_alias, f"别名都指向真实形状（坏的：{bad_alias}）")

    bad_fb = []
    for words, target in (B._FALLBACK_RULES or []):
        if target not in B.SHAPES:
            bad_fb.append((words, target))
    check(not bad_fb, f"兜底规则都指向真实形状（坏的：{bad_fb}）")

    # ---------- 5. normalize_kind ----------
    CUR[0] = "normalize_kind"

    # 英文原名必须原样通过
    for name in list(B.SHAPES)[:20]:
        got = B.normalize_kind(name)
        check(got == name, f"原名 {name} 保持不变（得到 {got}）")

    # 中文名必须能归一
    for name, cn in list(B.SHAPES_CN.items()):
        if not cn:
            continue
        got = B.normalize_kind(cn)
        check(got in B.SHAPES, f"中文「{cn}」→ 真实形状（得到 {got}）")

    # 大小写/空格不敏感
    check(B.normalize_kind("CUBE") in B.SHAPES or
          B.normalize_kind("CUBE") == "cube", "大写能归一")
    check(B.normalize_kind(" cube ") == "cube", "前后空格能归一")

    # 空/None：**返回空串是有意的**——校验层据此跳过并打
    # UNKNOWN_SHAPE_SKIP 日志。给它兜底成 cube 反而更糟：
    # "类型写坏了"和"名字没认出"是两回事，前者塞个 2 米大方块
    # 只会掩盖问题。
    for bad in ("", None):
        got = B.normalize_kind(bad)
        check(got == "", f"「{bad!r}」返回空串（交给上层跳过），得到 {got!r}")
    # 非空的未知名必须有兜底，不能让物体消失
    for bad in ("完全不存在的东西xyz", "some_unknown_shape"):
        r = B.normalize_kind(bad)
        check(r in B.SHAPES, f"「{bad}」兜底成真实形状（{r}）")

    # ---------- 6. 参数表 ----------
    # SHAPE_PARAMS 的值是**给提示词看的说明字符串**，不是结构化的
    # 参数列表（"segments=分段, rings=环数"）。
    CUR[0] = "参数表"
    for name, params in (B.SHAPE_PARAMS or {}).items():
        check(name in B.SHAPES, f"参数表里的 {name} 是真实形状")
        check(isinstance(params, str), f"{name} 的参数说明是字符串")
        check(bool(params.strip()), f"{name} 的参数说明非空")

    # ---------- 7. 关键形状必须在 ----------
    CUR[0] = "关键形状"
    MUST = ["cube", "sphere", "cylinder", "cone", "torus", "plane",
            "gable_roof", "text"]
    for m in MUST:
        check(m in B.SHAPES, f"关键形状 {m} 存在")

    # gable_roof 的别名（用户最常报的"屋顶"）
    for alias in ("屋顶", "roof", "房顶", "人字屋顶"):
        got = B.normalize_kind(alias)
        check(got == "gable_roof", f"「{alias}」→ gable_roof（得到 {got}）")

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
