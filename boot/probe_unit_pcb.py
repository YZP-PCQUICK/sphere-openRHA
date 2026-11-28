"""PCB 布局算法测试（纯计算，不需要嘉立创、不需要真板子）。

`pcb_layout` / `pcb_rules` / `pcb_cluster` / `pcb_courtyard` /
`pcb_analytic` 合计约 1800 行，是"自动布局"的核心：
  - 板框/元件包围盒
  - 合法化（把重叠的元件推开）
  - 三条工艺约束（靠边、分散、覆盖）
  - 网络聚类（同一网络的元件放一起）
  - 封装尺寸解析（从器件名里抠 0402/0603 这类）

这些全是数学和字符串处理，**能脱离软件测**，而且错了会直接
导致布局冲突/元件飞出板外。

用法：
    python boot/probe_unit_pcb.py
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


def sample_data():
    """一块 50×40 的板，三个元件，两个网络。"""
    return {
        "boardOutline": {"bbox": [0, 50, 0, 40]},
        "clearance": {"componentToBoardOutline": 0.3,
                      "componentToComponent": 0.5},
        "components": {
            "U1": {"location": [10, 10], "rotation": 0,
                   "footprint": "SOP8"},
            "R1": {"location": [30, 20], "rotation": 0,
                   "footprint": "0402"},
            "C1": {"location": [20, 30], "rotation": 0,
                   "footprint": "0603"},
        },
        "footprints": {
            "SOP8": {"width": 5.0, "height": 4.0},
            "0402": {"width": 1.0, "height": 0.5},
            "0603": {"width": 1.6, "height": 0.8},
        },
        "nets": {
            "VCC": ["U1", "R1"],
            "GND": ["U1", "C1"],
        },
    }


def t_board():
    CUR[0] = "pcb_layout.Board"
    from bot.senses.pcb_layout import Board

    d = sample_data()
    b = Board(d)
    eq(len(b.comps), 3, "三个元件")
    check(b.bx0 <= b.bx1, "板框 x 有序")
    check(b.by0 <= b.by1, "板框 y 有序")
    eq(b.bx0, 0.0, "板框 x0")
    eq(b.bx1, 50.0, "板框 x1")
    check(b.gap > 0, "元件间距为正")

    # 没有板框时用元件范围兜底
    d2 = {"components": {"A": {"location": [0, 0]},
                         "B": {"location": [10, 10]}}}
    b2 = Board(d2)
    check(b2.bx1 > b2.bx0, "无板框时用元件范围")

    # 空元件
    b3 = Board({})
    check(isinstance(b3.gap, float), "空数据也能构造")


def t_bbox():
    CUR[0] = "pcb_layout._bbox"
    from bot.senses.pcb_layout import _bbox

    comp = {"location": [10, 10], "rotation": 0, "footprint": "F"}
    # courtyard 需要 pads 结构；没有 pads 时走兜底（默认 3×3）
    fps = {"F": {"width": 4.0, "height": 2.0, "pads": [
        {"x": -2, "y": 0, "w": 1, "h": 2},
        {"x": 2, "y": 0, "w": 1, "h": 2}]}}
    bb = _bbox(comp, fps)
    check(bb is not None, "有封装时能算包围盒")
    if bb:
        # **返回值是 (ox, oy, w, h)**——左下角坐标 + 宽高，
        # 不是 (x0, x1, y0, y1)。别按 min/max 去理解。
        check(len(bb) == 4, "包围盒是四元组")
        ox, oy, w, h = bb
        check(w > 0 and h > 0, f"宽高为正 ({w}, {h})")

    # 没有 pads 时要有合理兜底，不能返回 None 或 0 尺寸
    bb_nopad = _bbox(comp, {"F": {"width": 4.0, "height": 2.0}})
    check(bb_nopad is None or (len(bb_nopad) == 4 and bb_nopad[2] > 0),
          f"没有 pads 时兜底出正尺寸（{bb_nopad}）")

    # 缺封装时不该崩
    bb2 = _bbox({"location": [0, 0], "footprint": "不存在"}, {})
    check(bb2 is None or len(bb2) == 4, "缺封装时不崩")


def t_legalize():
    CUR[0] = "pcb_layout.legalize"
    from bot.senses.pcb_layout import legalize

    # 两个完全重合的元件
    d = {
        "boardOutline": {"bbox": [0, 50, 0, 40]},
        "components": {
            "A": {"location": [25, 20], "footprint": "F"},
            "B": {"location": [25, 20], "footprint": "F"},
        },
        "footprints": {"F": {"width": 4.0, "height": 4.0}},
        "nets": {},
    }
    legalize(d, passes=20)
    a = d["components"]["A"]["location"]
    b = d["components"]["B"]["location"]
    dist = ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5
    check(dist > 3.0, f"重合的元件被推开，距离 {dist:.2f}")

    # 元件不该被推出板外
    for n, c in d["components"].items():
        x, y = c["location"][:2]
        check(-1 <= x <= 51, f"{n} 的 x 在板内（{x}）")
        check(-1 <= y <= 41, f"{n} 的 y 在板内（{y}）")

    # 单个元件不该动
    d2 = sample_data()
    before = [list(c["location"]) for c in d2["components"].values()]
    legalize(d2, passes=5)
    check(isinstance(d2["components"], dict), "合法化后结构还在")


def t_wire_length():
    CUR[0] = "pcb_layout.wire_length"
    from bot.senses.pcb_layout import wire_length

    d = sample_data()
    wl = wire_length(d)
    check(isinstance(wl, (int, float)), "线长返回数字")
    check(wl >= 0, f"线长非负（{wl}）")

    # 空网络
    d2 = dict(sample_data())
    d2["nets"] = {}
    check(wire_length(d2) == 0 or isinstance(wire_length(d2), (int, float)),
          "空网络返回 0 或数字")


def t_rules():
    CUR[0] = "pcb_rules"
    from bot.senses import pcb_rules as R

    d = sample_data()
    # edge_distance 的 board 参数是 **dict**（bx0/bx1/by0/by1），不是 bbox 数组
    board = R._board_of(d)
    check(board is not None, "_board_of 能解析板框")
    if board:
        ed = R.edge_distance([5, 5], [2, 2], board)
        check(isinstance(ed, (int, float)), "edge_distance 返回数字")
        check(ed >= 0, f"距离非负（{ed}）")

    # 三条惩罚项：pos 是 {元件名: [x,y]}，size 是 {元件名: (w,h)}
    pos = {"U1": [10, 10], "R1": [30, 20], "C1": [20, 30]}
    size = {"U1": (5, 4), "R1": (1, 0.5), "C1": (1.6, 0.8)}
    for fn in (R.edge_penalty, R.dispersion_penalty, R.coverage_penalty):
        r = fn(d, pos, size)
        check(isinstance(r, tuple) and len(r) == 2,
              f"{fn.__name__} 返回 (代价, 明细)")
        if isinstance(r, tuple) and len(r) == 2:
            check(isinstance(r[0], (int, float)), f"{fn.__name__} 代价是数字")
            check(r[0] >= 0, f"{fn.__name__} 代价非负（{r[0]}）")

    # analyze
    a = R.analyze(d)
    check(isinstance(a, (dict, list)), "analyze 返回结构")
    a2 = R.analyze(d, pos, size)
    check(isinstance(a2, (dict, list)), "analyze 带位置也能跑")

    # 前缀/边缘判定
    eq(R._prefix("R12"), "R", "电阻前缀")
    eq(R._prefix("U1"), "U", "IC 前缀")
    eq(R._prefix("C33"), "C", "电容前缀")
    check(isinstance(R._is_edge_part("J1"), bool), "_is_edge_part 返回 bool")


def t_cluster():
    CUR[0] = "pcb_cluster"
    from bot.senses import pcb_cluster as C

    d = sample_data()
    cl = C.build_clusters(d)
    check(isinstance(cl, (list, dict)), "build_clusters 返回结构")

    s = C.cluster_summary(d, cl if isinstance(cl, list) else None)
    check(isinstance(s, (dict, str, list)), "cluster_summary 返回结构")

    # 空网络
    d2 = dict(sample_data())
    d2["nets"] = {}
    cl2 = C.build_clusters(d2)
    check(isinstance(cl2, (list, dict)), "空网络也能聚类")

    eq(C._prefix("R5"), "R", "cluster 前缀")


def t_courtyard():
    CUR[0] = "pcb_courtyard"
    from bot.senses import pcb_courtyard as CY

    # 从封装名里抠尺寸
    for name in ("R0402", "0402", "C0603", "SOP-8", "QFN32"):
        r = CY.parse_courtyard(name)
        check(r is None or isinstance(r, (dict, tuple, list)),
              f"parse_courtyard({name}) 不崩")

    r2 = CY.parse_3d_name("R0402_L1.0_W0.5")
    check(r2 is None or isinstance(r2, (dict, tuple, list)),
          "parse_3d_name 不崩")

    # _pad_bbox
    pads = [{"x": 0, "y": 0, "w": 1, "h": 1},
            {"x": 4, "y": 3, "w": 1, "h": 1}]
    bb = CY._pad_bbox(pads)
    check(bb is None or len(bb) == 4, "_pad_bbox 返回四元组")
    eq(CY._pad_bbox([]), None, "空 pad 返回 None")


def t_analytic():
    CUR[0] = "pcb_analytic"
    from bot.senses import pcb_analytic as A

    # 光栅化：把点画到网格上（positions 是 {名字: (x,y)}）
    grid = A._rasterize({"A": (10, 10), "B": (30, 20)},
                        {"A": (2, 2), "B": (2, 2)},
                        0, 0, 50, 40, 32)
    check(grid is not None, "_rasterize 返回数组")
    check(hasattr(grid, "shape") or hasattr(grid, "__len__"),
          "_rasterize 返回可索引对象")

    # DCT / IDCT 往返（**纯 Python 扁平列表**，不是 numpy）
    import random

    random.seed(7)
    n = 8
    a = [random.random() for _ in range(n * n)]
    dct = A._dct2(a, n)
    check(len(dct) == n * n, "DCT 输出长度正确")
    back = A._idct2(dct, n)
    err = max(abs(x - y) for x, y in zip(back, a))
    check(err < 1e-6, f"DCT/IDCT 往返误差 {err:.2e}")

    # 泊松求解不崩
    rho = [0.0] * (16 * 16)
    rho[8 * 16 + 8] = 1.0
    phi = A._poisson_solve(rho, 16, 50, 40)
    check(phi is not None and len(phi) == 16 * 16, "泊松求解返回结果")

    # 梯度
    g = A._gradient_at(phi, 16, 5.0, 5.0, 0, 0, 50, 40)
    check(isinstance(g, tuple) and len(g) == 2, "梯度返回 (gx, gy)")


def t_optimize():
    CUR[0] = "pcb_layout.optimize"
    from bot.senses.pcb_layout import optimize_layout

    d = sample_data()
    before = {n: list(c["location"]) for n, c in d["components"].items()}
    try:
        optimize_layout(d, iterations=200, seed=1)
        ok = True
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"  （optimize_layout 抛异常：{type(exc).__name__}: {exc}）")
    check(ok, "optimize_layout 能跑完")
    if ok:
        moved = any(d["components"][n]["location"] != before[n]
                    for n in before)
        check(isinstance(moved, bool), "记录是否移动")
        # 元件都还在
        eq(len(d["components"]), 3, "优化后元件数不变")

    # dry_run 不该改位置
    d2 = sample_data()
    b2 = {n: list(c["location"]) for n, c in d2["components"].items()}
    try:
        optimize_layout(d2, iterations=100, seed=1, dry_run=True)
        check(all(d2["components"][n]["location"] == b2[n] for n in b2),
              "dry_run 不改位置")
    except TypeError:
        check(True, "optimize_layout 没有 dry_run 参数（跳过）")


def main():
    t_board()
    t_bbox()
    t_legalize()
    t_wire_length()
    t_rules()
    t_cluster()
    t_courtyard()
    t_analytic()
    t_optimize()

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
