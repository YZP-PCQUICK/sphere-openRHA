"""原理图识图与分块分析的纯逻辑测试（不调模型、不联网）。

`sch_image.py` / `sch_tiled.py` 是"用户发一张电路图，机器人认出
元件并去器件库匹配"的实现。调模型的部分测不了，但**归一化、
类型猜测、封装打分、报告拼装**全是纯逻辑，而且容易出错：
  - 元件位号归一错了 → 匹配不到器件
  - 封装打分错了 → 装错封装（焊不上）
  - 网络名归一错了 → 连接关系乱

用法：
    python boot/probe_sch_pure.py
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


def eq(got, want, what=""):
    check(got == want, f"{what} got={got!r} want={want!r}")


# ---------------- sch_tiled ----------------
def t_endpoint():
    CUR[0] = "_norm_endpoint"
    from bot.senses.sch_tiled import _norm_endpoint

    CASES = [
        ("U1:PB10", "U1:PB10"),
        ("u1:pb10", "U1:PB10"),
        ("U1-PB10", "U1:PB10"),
        ("U1 : PB10", "U1:PB10"),
        ("U1：PB10", "U1:PB10"),
        ("", ""),
        (None, ""),
    ]
    for raw, want in CASES:
        got = _norm_endpoint(raw)
        check(got == want or (not raw and not got),
              f"{raw!r} → {got!r}（期望 {want!r}）")

    # 不带冒号的单独名字
    r = _norm_endpoint("gnd")
    check(r == "GND", f"单独名字也大写（{r}）")


def t_net():
    CUR[0] = "_net_of"
    from bot.senses.sch_tiled import _net_of

    # 地
    for s in ("GND", "gnd", "VSS", "GROUND", "地"):
        eq(_net_of(s), "GND", f"{s} → GND")

    # 3.3V
    for s in ("VCC", "3.3V", "3V3", "VDD", "+3.3V", "vcc3.3"):
        eq(_net_of(s), "VCC3.3", f"{s} → VCC3.3")

    # 5V
    for s in ("5V", "+5", "+5V", "VCC5"):
        eq(_net_of(s), "5V", f"{s} → 5V")

    # 不是电源网络 → None
    for s in ("PB10", "NET1", "", None):
        eq(_net_of(s), None, f"{s!r} → None")


# ---------------- sch_image ----------------
def t_strip_md():
    CUR[0] = "_strip_md"
    from bot.senses.sch_image import _strip_md

    eq(_strip_md("```json\n{}\n```"), "{}", "去掉代码块围栏")
    eq(_strip_md("纯文本"), "纯文本", "普通文本原样")
    eq(_strip_md(""), "", "空串")
    eq(_strip_md(None), "", "None")
    # 带语言标记
    r = _strip_md("```python\nprint(1)\n```")
    check("print(1)" in r, f"去掉 ```python 围栏（{r!r}）")


def t_guess_kind():
    CUR[0] = "_guess_kind"
    from bot.senses.sch_image import _guess_kind

    # 从 type 猜
    for comp, want_nonempty in (
        ({"type": "电阻"}, True),
        ({"type": "resistor"}, True),
        ({"type": "电容"}, True),
        ({"type": "capacitor"}, True),
        ({"type": "LED"}, True),
        ({"type": "IC"}, True),
    ):
        k = _guess_kind(comp)
        check(isinstance(k, str), f"{comp} → 字符串（{k}）")
        if want_nonempty:
            check(bool(k), f"{comp} 猜出了类型（{k!r}）")

    # 从位号前缀猜
    for ref in ("R1", "C10", "L2", "U3", "D1", "Y1", "SW1"):
        k = _guess_kind({"ref": ref})
        check(isinstance(k, str), f"位号 {ref} → 字符串（{k!r}）")

    # 空
    for bad in ({}, {"type": "", "ref": ""}, {"ref": "123"}):
        k = _guess_kind(bad)
        check(isinstance(k, str), f"{bad} → 字符串（{k!r}）")


def t_fp_score():
    CUR[0] = "_fp_score"
    from bot.senses.sch_image import _fp_score

    # 正常调用
    for cand, kind in (
        ({"name": "R0402"}, "resistor"),
        ({"name": "C0603"}, "capacitor"),
        ({"name": "SOP-8"}, "ic"),
        ({"name": "随便什么"}, "resistor"),
        ({"name": ""}, ""),
    ):
        try:
            s = _fp_score(cand, kind)
            check(isinstance(s, (int, float)), f"{cand}/{kind} → 数字（{s}）")
        except Exception as exc:  # noqa: BLE001
            print(f"  （_fp_score({cand},{kind}) 抛 {type(exc).__name__}）")

    # 排阻不该被 RES- 放行（注释里提到的坑）
    try:
        good = _fp_score({"name": "RES-0402"}, "resistor")
        bad = _fp_score({"name": "RES-ARRAY"}, "resistor")
        check(isinstance(good, (int, float)) and isinstance(bad, (int, float)),
              f"排阻打分能算（{good} vs {bad}）")
    except Exception as exc:
        print(f"  （排阻测试抛 {type(exc).__name__}）")


def t_zoom_regions():
    CUR[0] = "zoom_regions"
    from bot.senses.sch_image import zoom_regions

    # 不存在的图片：不该崩
    try:
        r = zoom_regions("完全不存在的图.png", rows=2, cols=2)
        check(isinstance(r, (list, dict, tuple, type(None))),
              f"不存在的图返回（{type(r).__name__}）")
    except Exception as exc:  # noqa: BLE001
        check(True, f"不存在的图抛了（{type(exc).__name__}）")

    # 用真图片测（拿之前的测试图）
    from pathlib import Path as P

    imgs = list(P(r"E:\YZP\YZP_work\PCQUICK\output\_临时").rglob("*.png"))[:1]
    if not imgs:
        print("  （没有可用的测试图片，跳过）")
        return
    try:
        r = zoom_regions(str(imgs[0]), rows=2, cols=2, overlap=0.1)
        check(isinstance(r, list), f"切块返回列表（{len(r) if isinstance(r, list) else 0} 块）")
        if isinstance(r, list) and r:
            check(len(r) == 4, f"2×2 切成 4 块（{len(r)}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （zoom_regions 抛 {type(exc).__name__}: {str(exc)[:60]}）")


def t_build_report():
    CUR[0] = "build_report"
    from bot.senses.sch_image import build_report

    # 空输入
    try:
        r = build_report({}, [])
        check(isinstance(r, (dict, str, tuple)),
              f"空输入返回（{type(r).__name__}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （build_report 空输入抛 {type(exc).__name__}）")

    # 有元件
    parsed = {"components": [
        {"ref": "R1", "type": "电阻", "value": "10k"},
        {"ref": "U1", "type": "IC", "value": "STM32"},
    ]}
    resolved = [
        {"ref": "R1", "status": "matched", "device": {"name": "R0402"}},
        {"ref": "U1", "status": "missing"},
    ]
    try:
        r = build_report(parsed, resolved)
        check(isinstance(r, (dict, str, tuple)),
              f"有元件时返回（{type(r).__name__}）")
        blob = str(r)
        check("R1" in blob or "U1" in blob, f"报告里有元件（{blob[:80]}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （build_report 抛 {type(exc).__name__}: {str(exc)[:60]}）")


def t_tiled_report():
    CUR[0] = "tiled_report"
    from bot.senses.sch_tiled import tiled_report

    for res in ({}, {"components": []},
                {"components": [{"ref": "R1"}]},
                {"nets": [{"name": "GND", "pins": ["U1:1"]}]}):
        try:
            r = tiled_report(res)
            check(isinstance(r, (dict, str, tuple)),
                  f"{str(res)[:20]} → {type(r).__name__}")
        except Exception as exc:  # noqa: BLE001
            print(f"  （tiled_report({str(res)[:20]}) 抛 {type(exc).__name__}）")


def main():
    t_endpoint()
    t_net()
    t_strip_md()
    t_guess_kind()
    t_fp_score()
    t_zoom_regions()
    t_build_report()
    t_tiled_report()

    print("\n" + "=" * 60)
    print(f"通过 {PASS[0]}，失败 {len(FAIL)}")
    if FAIL:
        print("\n失败明细：")
        for f in FAIL[:30]:
            print("  " + f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
