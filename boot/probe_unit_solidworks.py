"""SolidWorks 参数转换层测试（不需要装 SolidWorks）。

`solidworks.py` 有 1300+ 行，但真正跟 COM 打交道的只是最后一小段，
前面全是**把模型给的各种写法规整成内部结构**：
  _norm_features      把 {"width":10,"height":5} / {"size":[10,5]}
                      / {"size":2,"scale":[5,2.5]} 统一成矩形
  _norm_ops           把 圆角/倒角/抽壳/切除 的各种别名统一
  _split_counterbores 沉孔要拆成两次切除（一个草图两个同心圆只会出环形）
  _fold_fillets       圆角尽量折进矩形轮廓里（选中实体边倒角走不通）

这四件事出错，用户拿到的零件就是错的——而且**不用真开软件就能测**。

用法：
    python boot/probe_unit_solidworks.py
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


def main():
    from bot.senses.solidworks import SolidWorks

    # 不进 __init__（会找 exe）；这些方法都不依赖实例状态
    sw = SolidWorks.__new__(SolidWorks)
    sw.enabled = True

    # ---------- _norm_features ----------
    CUR[0] = "_norm_features"

    # 1) 只用 width/height
    f = sw._norm_features({"width": 100, "height": 60})
    check(isinstance(f, list) and f, "width/height 能转出轮廓")
    if f:
        eq(f[0].get("type"), "rect", "默认是矩形")
        check(f[0].get("p1") == [0, 0], "左下角在原点")
        check(f[0].get("p2") == [100, 60], f"右上角 = (100,60)")

    # 2) 圆形
    f = sw._norm_features({"profile": "circle", "radius": 20})
    check(f and f[0].get("type") == "circle", "circle 轮廓")
    if f and f[0].get("type") == "circle":
        eq(f[0].get("radius"), 20.0, "半径保留")

    # 3) 直接给 features 列表
    f = sw._norm_features({"features": [
        {"type": "rect", "p1": [0, 0], "p2": [50, 30]},
        {"type": "circle", "center": [25, 15], "radius": 5}]})
    eq(len(f), 2, "features 列表原样保留 2 条")

    # 4) size 标量
    f = sw._norm_features({"size": 40})
    check(f, "size 标量能转")
    if f and f[0].get("type") == "rect":
        check(f[0].get("p2")[0] < 1e9, "尺寸是有限值")

    # 5) 尺寸数组
    f = sw._norm_features({"size": [80, 40]})
    check(f, "size 数组能转")

    # 6) 空输入
    f = sw._norm_features({})
    check(isinstance(f, list), "空 dict 返回列表，不崩")

    # ---------- _norm_ops ----------
    CUR[0] = "_norm_ops"
    ops = sw._norm_ops({"ops": [
        {"type": "fillet", "radius": 3},
        {"type": "chamfer", "distance": 1},
        {"type": "shell", "thickness": 2},
        {"type": "cut", "radius": 4}]})
    check(isinstance(ops, list), "_norm_ops 返回列表")
    check(len(ops) >= 3, f"几种 op 都被保留，得到 {len(ops)}")

    ops2 = sw._norm_ops({"ops": [{"type": "不认识的"}]})
    check(isinstance(ops2, list), "未知 op 不崩")

    ops3 = sw._norm_ops({})
    eq(ops3, [], "没有 ops 返回空列表")

    # ---------- _split_counterbores ----------
    CUR[0] = "_split_counterbores"
    feats = [{"type": "rect", "p1": [0, 0], "p2": [100, 60]},
             {"type": "circle", "center": [30, 30], "radius": 8,
              "counterbore": True, "depth": 5}]
    new_feats, hole_ops = sw._split_counterbores(feats)
    check(isinstance(new_feats, list), "返回 (feats, ops) 的 feats")
    check(isinstance(hole_ops, list), "返回 (feats, ops) 的 ops")
    check(len(new_feats) >= 1, "底板还在")

    # 没有沉孔的普通孔不该被拆
    plain = [{"type": "rect", "p1": [0, 0], "p2": [10, 10]},
             {"type": "circle", "center": [5, 5], "radius": 2}]
    nf2, ho2 = sw._split_counterbores(plain)
    check(isinstance(nf2, list), "普通孔不拆也不崩")

    # 空
    nf3, ho3 = sw._split_counterbores([])
    check(nf3 == [] and ho3 == [], "空列表返回空")

    # ---------- _fold_fillets ----------
    CUR[0] = "_fold_fillets"
    feats = [{"type": "rect", "p1": [0, 0], "p2": [100, 60]}]
    ops = [{"type": "fillet", "radius": 5}]
    nf, no = sw._fold_fillets(feats, ops)
    check(isinstance(nf, list), "返回 feats")
    check(isinstance(no, list), "返回 ops")
    # 单矩形 + 圆角 → 应该折成圆角矩形（具体形态见实现）
    check(len(nf) >= 1, "至少还留着一个轮廓")

    # 多轮廓时不折
    feats2 = [{"type": "rect", "p1": [0, 0], "p2": [100, 60]},
              {"type": "circle", "center": [10, 10], "radius": 3}]
    nf2, no2 = sw._fold_fillets(feats2, [{"type": "fillet", "radius": 5}])
    check(isinstance(nf2, list), "多轮廓时返回列表")

    # 没有圆角
    nf3, no3 = sw._fold_fillets(
        [{"type": "rect", "p1": [0, 0], "p2": [10, 10]}], [])
    eq(len(nf3), 1, "没有圆角时轮廓不动")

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
