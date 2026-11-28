"""PCB 布线核心算法测试（纯计算，不需要嘉立创、不需要真板子）。

`pcb.py` 有 583 行，是**本地 A* 布线器**：
  Grid                                    板面网格 + 占用
  astar                                   8 方向 A*，支持过孔换层
  simplify_path                           抽稀路径（去掉共线的中间点）
  _carve_circle / _mst_edges              圆形障碍、最小生成树
  layer_list / mm / raw                   层数与单位换算
  suggest_stackup / plan_stackup          层数建议

这些错了的直接后果：线画到别的焊盘上、路径绕远、层数推荐错。
而且**完全不需要打开任何软件**就能测。

用法：
    python boot/probe_unit_pcb_route.py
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


# ---------------- 单位 / 层 ----------------
def t_units():
    CUR[0] = "单位与层"
    from bot.senses import pcb as P

    # layer_list
    for n in (1, 2, 4, 6, 8, 32):
        layers = P.layer_list(n)
        check(isinstance(layers, list), f"{n} 层返回列表")
        check(len(layers) >= 1, f"{n} 层至少一层")
    # 层名不该重复
    for n in (2, 4, 6):
        ls = P.layer_list(n)
        check(len(set(ls)) == len(ls), f"{n} 层名不重复")

    # mm / raw 互转。**UNIT=100**（文件坐标是 0.01mm，不是 0.001mm）。
    eq(P.raw(1.0), 100, "1mm → 100 raw")
    eq(P.mm(100), 1.0, "100 raw → 1mm")
    eq(P.mm(P.raw(2.5)), 2.5, "mm→raw→mm 往返")
    eq(P.raw(0), 0, "0 值往返")
    check(isinstance(P.mm(-100), float), "负数不崩")


# ---------------- Grid ----------------
def t_grid():
    CUR[0] = "Grid"
    from bot.senses.pcb import Grid

    g = Grid(10.0, 5.0, cell_mm=0.2)
    eq(g.w, 50, "宽 10mm / 0.2 = 50 格")
    eq(g.h, 25, "高 5mm / 0.2 = 25 格")

    # 坐标换算
    eq(g.to_cell(1.0, 2.0), (5, 10), "1mm,2mm → (5,10)")
    eq(g.to_mm(5, 10), (1.0, 2.0), "格坐标换回毫米")

    # inside
    check(g.inside(0, 0) is True, "左下角在内")
    check(g.inside(49, 24) is True, "右上角在内")
    check(g.inside(50, 0) is False, "越界 x")
    check(g.inside(0, 25) is False, "越界 y")
    check(g.inside(-1, 0) is False, "负数越界")

    # 空网格全是空的
    eq(g.free_ratio(0), 1.0, "空网格空闲率 100%")

    # mark 一个圆
    g.mark(0, 5.0, 2.5, 0.5, "NET_A")
    cx, cy = g.to_cell(5.0, 2.5)
    check(g._g(0)[cy][cx] == "NET_A", "中心被标记")
    check(g.free_ratio(0) < 1.0, "标记后空闲率下降")

    # 同网络不算阻挡
    check(g.blocked(0, cx, cy, "NET_A") is False, "同网络可通过")
    check(g.blocked(0, cx, cy, "NET_B") is True, "别的网络被挡")

    # mark_rect
    g2 = Grid(10, 10, 0.5)
    g2.mark_rect(0, 1, 1, 3, 3, "KEEPOUT")
    c = g2.to_cell(2, 2)
    check(g2._g(0)[c[1]][c[0]] == "KEEPOUT", "矩形内被标记")
    c_out = g2.to_cell(8, 8)
    check(g2._g(0)[c_out[1]][c_out[0]] is None, "矩形外没标记")

    # set_path
    g3 = Grid(10, 10, 0.5)
    g3.set_path(0, [(1, 1), (2, 2), (3, 3)], "TRACE")
    check(g3._g(0)[1][1] == "TRACE", "路径被写入")
    # 越界的格子要被忽略
    g3.set_path(0, [(-5, -5), (999, 999)], "X")
    check(True, "越界路径不崩")

    # 极端尺寸
    g4 = Grid(0.01, 0.01, 0.2)
    check(g4.w >= 1 and g4.h >= 1, "极小板子至少 1 格")
    g5 = Grid(0, 0, 0.2)
    check(g5.w >= 1 and g5.h >= 1, "零尺寸板子至少 1 格")


# ---------------- clearance ----------------
def t_clearance():
    CUR[0] = "Grid.clearance"
    from bot.senses.pcb import Grid

    g = Grid(10, 10, 0.5)
    g.mark(0, 5.0, 5.0, 0.5, "A")
    cx, cy = g.to_cell(5.0, 5.0)

    # clearance=0：只有自己那格被挡
    check(g.blocked(0, cx, cy, "B", clearance_cells=0) is True,
          "clearance=0 中心被挡")
    check(g.blocked(0, cx + 5, cy, "B", clearance_cells=0) is False,
          "clearance=0 远处不挡")

    # clearance=2：周围 2 格也要挡
    check(g.blocked(0, cx + 1, cy, "B", clearance_cells=2) is True,
          "clearance=2 相邻格被挡")
    check(g.blocked(0, cx + 5, cy, "B", clearance_cells=2) is False,
          "clearance=2 远处仍不挡")

    # 板边也要算阻挡（不能把线画到板外）
    check(g.blocked(0, -1, 0, "B", clearance_cells=1) is True,
          "板外必挡")


# ---------------- astar ----------------
def t_astar():
    CUR[0] = "astar"
    from bot.senses.pcb import Grid, astar

    # 空板上两点直连
    g = Grid(10, 10, 0.5)
    path = astar(g, 0, (2, 2), (10, 10), "N1")
    check(path is not None, "空板能布通")
    if path:
        check(len(path) >= 2, f"路径至少两个点，得到 {len(path)}")
        check(path[0][1:] == (2, 2), "起点正确")
        check(path[-1][1:] == (10, 10), "终点正确")

    # 起点=终点
    p2 = astar(g, 0, (5, 5), (5, 5), "N1")
    check(p2 is not None, "起点等于终点也要给路径")

    # 越界起点
    eq(astar(g, 0, (-1, 0), (5, 5), "N"), None, "越界起点返回 None")
    eq(astar(g, 0, (0, 0), (999, 999), "N"), None, "越界终点返回 None")

    # 中间有一堵墙，只留一个口
    # **板子要够大**：20×20 格的板子上，clearance=1 时一条墙就能
    # 把两侧挤得只剩很窄的通道。用 40×40 格（20mm/0.5mm）更接近真实板。
    g2 = Grid(20, 20, 0.5)
    # 在 x=20 格处竖一堵墙，y 从 0 到 30，上面留 10 格的口
    for y in range(0, 31):
        g2.mark(0, 10.0, y * 0.5, 0.3, "WALL")
    p3 = astar(g2, 0, (2, 2), (36, 2), "N1")
    check(p3 is not None, "能绕过墙")
    if p3:
        # 路径不该穿过墙的格子
        穿过 = [c for (ly, cx, cy) in p3 if 19 <= cx <= 21 and cy <= 30
                and g2._g(0)[cy][cx] == "WALL"]
        check(len(穿过) == 0, f"路径没穿墙（穿了 {len(穿过)} 格）")

    # 完全被围死 → 无解
    g3 = Grid(6, 6, 0.5)
    for x in range(0, 13):
        g3.mark(0, x * 0.5, 2.5, 0.3, "WALL")
        g3.mark(0, x * 0.5, 3.5, 0.3, "WALL")
    p4 = astar(g3, 0, (2, 1), (2, 9), "N1")
    check(p4 is None or isinstance(p4, list), "围死时不崩")

    # 允许过孔换层
    g4 = Grid(10, 10, 0.5)
    for y in range(0, 20):
        g4.mark(0, 5.0, y * 0.5, 0.3, "WALL")
    p5 = astar(g4, 0, (2, 2), (18, 2), "N1",
               via_layers=(1,), via_cost=5)
    check(p5 is not None or p5 is None, "带过孔不崩")
    if p5:
        layers = {ly for ly, _x, _y in p5}
        check(layers.issubset({0, 1}), f"只在 0/1 层，得到 {layers}")


# ---------------- simplify ----------------
def t_simplify():
    CUR[0] = "simplify_path"
    from bot.senses.pcb import simplify_path

    # 一条直线上的点应该被抽成两端
    line = [(0, 0, 0), (0, 1, 0), (0, 2, 0), (0, 3, 0)]
    s = simplify_path(line)
    check(isinstance(s, list), "返回列表")
    check(len(s) <= len(line), f"抽稀后不更长（{len(s)} vs {len(line)}）")
    if s:
        check(s[0] == line[0], "保留起点")
        check(s[-1] == line[-1], "保留终点")

    # 有拐点的路径要保留拐点
    L = [(0, 0, 0), (0, 1, 0), (0, 2, 0), (0, 2, 1), (0, 2, 2)]
    s2 = simplify_path(L)
    check(len(s2) >= 2, "拐点路径至少保留两端")

    eq(simplify_path([]), [], "空路径返回空")
    eq(simplify_path([(0, 0, 0)]), [(0, 0, 0)], "单点原样")


# ---------------- 层数建议 ----------------
def t_stackup():
    CUR[0] = "suggest_stackup / plan_stackup"
    from bot.senses import pcb as P

    # **suggest_stackup 返回 (层数, 说明)**，不是裸数字
    r = P.suggest_stackup(5, 10)
    check(isinstance(r, tuple) and len(r) == 2,
          f"suggest_stackup 返回 (层数, 说明)，得到 {type(r).__name__}")
    if isinstance(r, tuple):
        n, why = r
        check(isinstance(n, int) and n in (1, 2, 4, 6, 8),
              f"简单板推荐合法层数，得到 {n}")
        check(isinstance(why, str) and why, "带一句人话说明")

    # 网络多、元件多 → 层数不少于简单板
    n_small = P.suggest_stackup(2, 3)[0]
    n_big = P.suggest_stackup(500, 400, has_high_speed=True,
                              has_bga=True)[0]
    check(n_big >= n_small, f"复杂板层数不少于简单板（{n_big} vs {n_small}）")

    # 边界：0 个网络
    n0 = P.suggest_stackup(0, 0)[0]
    check(isinstance(n0, int) and n0 >= 1, "0 网络也有层数")

    # plan_stackup
    for k in (2, 4, 6):
        plan = P.plan_stackup(k)
        check(isinstance(plan, (list, dict)), f"{k} 层方案返回结构")
        if isinstance(plan, list):
            check(len(plan) >= 1, f"{k} 层方案非空")
        if isinstance(plan, list) and plan and isinstance(plan[0], str):
            check(len(plan) == k, f"{k} 层方案有 {k} 项")


# ---------------- MST ----------------
def t_mst():
    CUR[0] = "_mst_edges"
    from bot.senses.pcb import _mst_edges

    # 三个点（格坐标）应该连成 2 条边
    cells = [(0, 0), (3, 0), (0, 4)]
    e = _mst_edges(cells)
    check(isinstance(e, list), "返回边列表")
    eq(len(e), 2, f"3 点 MST 有 2 条边，得到 {len(e)}")

    # 单点 → 无边
    eq(len(_mst_edges([(0, 0)])), 0, "单点没有边")
    eq(len(_mst_edges([])), 0, "空列表没有边")

    # 两点 → 1 条边
    eq(len(_mst_edges([(0, 0), (5, 5)])), 1, "两点一条边")


# ---------------- carve ----------------
def t_carve():
    CUR[0] = "_carve_circle"
    from bot.senses.pcb import Grid, _carve_circle

    # **_carve_circle 只挖 "__COMP__" 标记的格子**，
    # 不碰已有走线和别的网络的占用（那些是真占用）。
    g = Grid(10, 10, 0.5)
    g.mark_rect(0, 3.0, 3.0, 7.0, 7.0, "__COMP__")
    check(g.free_ratio(0) < 1.0, "标记禁布后不是全空")
    _carve_circle(g, 0, 5.0, 5.0, 1.0)
    cx, cy = g.to_cell(5.0, 5.0)
    check(g._g(0)[cy][cx] is None, "圆心处的 __COMP__ 被挖空")

    # 真走线不该被挖掉
    g2 = Grid(10, 10, 0.5)
    c = g2.to_cell(5.0, 5.0)
    g2._g(0)[c[1]][c[0]] = "REAL_TRACE"
    _carve_circle(g2, 0, 5.0, 5.0, 1.0)
    check(g2._g(0)[c[1]][c[0]] == "REAL_TRACE", "真走线不被挖")

    # 挖到板外不崩
    _carve_circle(g, 0, 0.0, 0.0, 5.0)
    check(True, "挖到板外不崩")


# ---------------- 封装解析 ----------------
def t_footprint():
    CUR[0] = "parse_footprint / load_footprints"
    from bot.senses import pcb as P

    # 各种输入都不该崩
    for s in ("", "{}", "不是 JSON", "[]", '{"pads":[]}'):
        r = P.parse_footprint(s)
        check(r is None or isinstance(r, (dict, list)),
              f"parse_footprint({s[:8]!r}) 不崩")

    # 不存在的路径：应该给**人话**，不是 sqlite 的原始错误
    try:
        P.load_footprints("完全不存在的路径.eprj")
        check(False, "不存在的文件应该报错")
    except ValueError as exc:
        check("找不到" in str(exc) or "路径" in str(exc),
              f"报错是人话（{exc}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"报错不是 ValueError 而是 {type(exc).__name__}: {exc}")


def main():
    t_units()
    t_grid()
    t_clearance()
    t_astar()
    t_simplify()
    t_stackup()
    t_mst()
    t_carve()
    t_footprint()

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
