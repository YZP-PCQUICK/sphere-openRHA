"""PCB 布局器 Board 类的深度测试（纯计算，不需要嘉立创）。

`probe_unit_pcb` 覆盖了 `Board.__init__` 和 `legalize`，
这里补 **Board 的代价函数**：hpwl / crossings / overlap_penalty /
out_of_board / density_penalty / cost。这些是自动布局的核心评分，
算错了元件会被摆到奇怪的位置或者飞出板外。

用法：
    python boot/probe_pcb_board.py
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


def make_data():
    """一块 60×40 的板，4 个元件，2 个网络。"""
    return {
        "boardOutline": {"bbox": [0, 60, 0, 40]},
        "clearance": {"componentToBoardOutline": 0.5,
                      "componentToComponent": 1.0},
        "components": {
            "U1": {"location": [15.0, 20.0], "rotation": 0.0,
                   "footprint": "SOP8"},
            "R1": {"location": [40.0, 12.0], "rotation": 0.0,
                   "footprint": "0402"},
            "C1": {"location": [40.0, 28.0], "rotation": 0.0,
                   "footprint": "0603"},
            "J1": {"location": [55.0, 20.0], "rotation": 0.0,
                   "footprint": "HDR2"},
        },
        "footprints": {
            "SOP8": {"width": 6.0, "height": 5.0, "pads": [
                {"x": -3, "y": -1.5, "w": 1, "h": 1},
                {"x": 3, "y": -1.5, "w": 1, "h": 1}]},
            "0402": {"width": 1.2, "height": 0.6, "pads": [
                {"x": -0.6, "y": 0, "w": 0.6, "h": 0.6},
                {"x": 0.6, "y": 0, "w": 0.6, "h": 0.6}]},
            "0603": {"width": 1.8, "height": 0.9, "pads": [
                {"x": -0.9, "y": 0, "w": 0.8, "h": 0.8},
                {"x": 0.9, "y": 0, "w": 0.8, "h": 0.8}]},
            "HDR2": {"width": 5.0, "height": 2.5, "pads": [
                {"x": -1.27, "y": 0, "w": 1.7, "h": 1.7},
                {"x": 1.27, "y": 0, "w": 1.7, "h": 1.7}]},
        },
        "nets": {
            "VCC": ["U1", "R1", "J1"],
            "GND": ["U1", "C1", "J1"],
        },
    }


def t_board_costs():
    CUR[0] = "Board 代价函数"
    from bot.senses.pcb_layout import Board

    d = make_data()
    b = Board(d)
    names = list(b.names)
    pos = {n: list(d["components"][n]["location"]) for n in names}
    rot = {n: 0.0 for n in names}

    # hpwl
    try:
        h = b.hpwl(pos, rot)
        check(isinstance(h, (int, float)), f"hpwl 返回数字（{h}）")
        check(h >= 0, f"hpwl 非负（{h}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"hpwl 崩了：{type(exc).__name__}: {exc}")
        h = 0

    # 元件摆到一起，hpwl 应该更小
    close = {n: [30.0, 20.0] for n in names}
    try:
        h2 = b.hpwl(close, rot)
        check(h2 <= h + 1e-6, f"聚拢后 hpwl 更小（{h2} <= {h}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （hpwl 聚拢测试抛 {type(exc).__name__}）")

    # crossings
    try:
        c = b.crossings(pos, rot)
        check(isinstance(c, (int, float)), f"crossings 返回数字（{c}）")
        check(c >= 0, f"crossings 非负（{c}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"crossings 崩了：{type(exc).__name__}: {exc}")

    # overlap_penalty：不重叠应该 ~0
    try:
        o = b.overlap_penalty(pos, rot)
        check(isinstance(o, (int, float)), f"overlap_penalty 返回数字（{o}）")
        check(o >= 0, f"overlap_penalty 非负（{o}）")
        # 全放一个点必然重叠
        all_same = {n: [30.0, 20.0] for n in names}
        o2 = b.overlap_penalty(all_same, rot)
        check(o2 > o, f"全重叠时代价更高（{o2} > {o}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"overlap_penalty 崩了：{type(exc).__name__}: {exc}")

    # out_of_board
    try:
        ob = b.out_of_board(pos, rot)
        check(isinstance(ob, (int, float)), f"out_of_board 返回数字（{ob}）")
        # 全放板外
        outside = {n: [9999.0, 9999.0] for n in names}
        ob2 = b.out_of_board(outside, rot)
        check(ob2 > ob, f"板外代价更高（{ob2} > {ob}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"out_of_board 崩了：{type(exc).__name__}: {exc}")

    # density_penalty
    try:
        dp = b.density_penalty(pos, rot)
        check(isinstance(dp, (int, float)), f"density_penalty 返回数字（{dp}）")
        check(dp >= 0, "density_penalty 非负")
    except Exception as exc:  # noqa: BLE001
        check(False, f"density_penalty 崩了：{type(exc).__name__}: {exc}")

    # cost 汇总
    try:
        total = b.cost(pos, rot)
        check(isinstance(total, (int, float)), f"cost 返回数字（{total}）")
        check(total >= 0, "cost 非负")
        total2 = b.cost(pos, rot, use_crossings=False)
        check(isinstance(total2, (int, float)),
              "cost(use_crossings=False) 也能算")
    except Exception as exc:  # noqa: BLE001
        check(False, f"cost 崩了：{type(exc).__name__}: {exc}")

    # _net_mst_edges
    try:
        members = b.nets.get("VCC") if hasattr(b, "nets") else ["U1", "R1"]
        e = b._net_mst_edges(members, pos, rot)
        check(isinstance(e, list), f"_net_mst_edges 返回列表（{len(e)}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （_net_mst_edges 抛 {type(exc).__name__}）")


def t_board_edge():
    CUR[0] = "Board 边界"
    from bot.senses.pcb_layout import Board

    # 空元件
    b = Board({})
    check(isinstance(b.names, list), "空板也能构造")
    pos, rot = {}, {}
    for fn in ("hpwl", "crossings", "overlap_penalty",
               "out_of_board", "density_penalty"):
        f = getattr(b, fn, None)
        if not f:
            continue
        try:
            v = f(pos, rot)
            check(isinstance(v, (int, float)), f"空板 {fn} 返回数字（{v}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"空板 {fn} 崩了：{type(exc).__name__}: {exc}")

    # 单元件
    d = make_data()
    d["components"] = {"U1": d["components"]["U1"]}
    b2 = Board(d)
    p2 = {"U1": [15.0, 20.0]}
    r2 = {"U1": 0.0}
    try:
        check(isinstance(b2.hpwl(p2, r2), (int, float)), "单元件 hpwl")
        check(isinstance(b2.cost(p2, r2), (int, float)), "单元件 cost")
    except Exception as exc:  # noqa: BLE001
        check(False, f"单元件崩了：{exc}")

    # 旋转 90°
    try:
        r90 = {n: 90.0 for n in b2.names}
        v = b2.hpwl(p2, r90)
        check(isinstance(v, (int, float)), "旋转 90° 也能算")
    except Exception as exc:  # noqa: BLE001
        check(False, f"旋转崩了：{exc}")


def t_legalize_deep():
    CUR[0] = "legalize 深度"
    from bot.senses.pcb_layout import legalize

    # 三个元件叠在一点
    d = {
        "boardOutline": {"bbox": [0, 50, 0, 50]},
        "clearance": {"componentToBoardOutline": 0.5,
                      "componentToComponent": 1.0},
        "components": {
            "A": {"location": [25, 25], "footprint": "F"},
            "B": {"location": [25, 25], "footprint": "F"},
            "C": {"location": [25, 25], "footprint": "F"},
        },
        "footprints": {"F": {"width": 4, "height": 4, "pads": [
            {"x": 0, "y": 0, "w": 1, "h": 1}]}},
        "nets": {},
    }
    legalize(d, passes=40)
    locs = [tuple(c["location"]) for c in d["components"].values()]
    check(len(set(locs)) == 3, f"三个元件被分开了（{len(set(locs))}/3 个不同位置）")

    # 都在板内
    for n, c in d["components"].items():
        x, y = c["location"][:2]
        check(0 <= x <= 50 and 0 <= y <= 50,
              f"{n} 在板内（{x},{y}）")

    # keep_gap=False 也跑得通
    d2 = {
        "boardOutline": {"bbox": [0, 20, 0, 20]},
        "components": {f"X{i}": {"location": [10, 10], "footprint": "F"}
                       for i in range(3)},
        "footprints": {"F": {"width": 3, "height": 3, "pads": []}},
        "nets": {},
    }
    try:
        legalize(d2, passes=10, keep_gap=False)
        check(True, "keep_gap=False 不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"keep_gap=False 崩了：{exc}")


def main():
    t_board_costs()
    t_board_edge()
    t_legalize_deep()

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
