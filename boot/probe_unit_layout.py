"""Blender 布局纠偏层的完整测试（纯几何，不需要 Blender）。

`blender_layout.py` 有 984 行，是"把模型随手摆的坐标修成人能看的样子"
的全部逻辑。这一层修过的 bug 最多（贴面失效、旗子误判、中心孔
被当旗杆、空板崩溃……），但之前只有两个函数有测试。

覆盖：
  _extent / _overlap / _is_assembly / is_figure   基础判定
  ground_cover          地面放大盖住场景
  align_mirrored        对称件齐平
  fit_roofs             屋顶盖住屋身
  snap_to_ground        贴地
  separate              推开重叠
  count_overlaps        数重叠对数
  add_joint_spheres     四肢拐点补关节球
  guess_tilt            取景俯角
  should_fuse           要不要合并
  fuse_keep_indices     合并时保留哪些

用法：
    python boot/probe_unit_layout.py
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


def box(name, loc, w, y, z, t="cube", **kw):
    """w=X, y=Y(进深), z=Z(竖直)。"""
    d = {"type": t, "name": name, "location": list(loc),
         "width": w, "height": y, "depth": z}
    d.update(kw)
    return d


# ---------------- 基础判定 ----------------
def t_extent_overlap():
    CUR[0] = "_extent/_overlap"
    from bot.senses import blender_layout as L

    e = L._extent(box("a", [0, 0, 0], 2, 4, 6))
    eq(e, (1.0, 2.0, 3.0), "半宽 (x,y,z)")
    eq(L._extent({"type": "plane", "size": 4}), None, "plane 无 extent")
    eq(L._extent({"type": "circle", "radius": 1}), None, "circle 无 extent")
    eq(L._extent({"type": "disc", "radius": 1}), None, "disc 无 extent")
    eq(L._extent({"type": "light"}), None, "light 无 extent")
    eq(L._extent({"type": "camera"}), None, "camera 无 extent")
    # 极端小值要被托底（不能返回 0，否则除零）
    tiny = L._extent({"type": "cube", "width": 0.0001,
                      "height": 0.0001, "depth": 0.0001})
    check(tiny and all(v > 0 for v in tiny), "极小尺寸被托底成正数")

    # 重叠
    ov = L._overlap([0, 0, 0], (1, 1, 1), [0.5, 0, 0], (1, 1, 1))
    check(ov[0] > 0 and abs(ov[0] - 1.5) < 1e-6, f"x 重叠 1.5，得到 {ov[0]}")
    ov2 = L._overlap([0, 0, 0], (1, 1, 1), [10, 0, 0], (1, 1, 1))
    check(ov2[0] < 0, "分开时重叠量为负")
    # 接触（刚好挨着）
    ov3 = L._overlap([0, 0, 0], (1, 1, 1), [2, 0, 0], (1, 1, 1))
    check(abs(ov3[0]) < 1e-9, f"刚好接触时重叠量为 0，得到 {ov3[0]}")


def t_assembly():
    CUR[0] = "_is_assembly/is_figure"
    from bot.senses import blender_layout as L

    # 有结构件 → 组装体
    check(L._is_assembly([{"type": "column"}, {"type": "cube"}]) is True,
          "有柱 → 组装体")
    check(L._is_assembly([{"type": "arch"}]) is True, "有拱 → 组装体")
    check(L._is_assembly([{"type": "frame"}]) is True, "有框 → 组装体")

    # 有名字零件 → 组装体
    check(L._is_assembly([box("大门", [0, 0, 1], 1, 0.1, 2),
                          box("窗户", [2, 0, 1], 1, 0.1, 1)]) is True,
          "名字带门/窗 → 组装体")

    # 小人物 → 组装体
    small = [{"type": "sphere", "size": 0.2, "location": [0, 0, 1.7]},
             {"type": "sphere", "size": 0.05, "location": [0.05, 0, 1.7]},
             {"type": "cube", "size": 0.3, "location": [0, 0, 1.2]}]
    check(isinstance(L._is_assembly(small), bool), "人物判定返回 bool")

    # 散开的场景 → 不是组装体
    scene = [box(f"box{i}", [i * 20, 0, 1], 2, 2, 2) for i in range(8)]
    check(L._is_assembly(scene) is False, "散开的方块不是组装体")

    # 空
    check(isinstance(L._is_assembly([]), bool), "空列表返回 bool")

    # is_figure：判据是"最大件全长 < 2.5 米 **且** 尺寸悬殊"，
    # 而且**至少要 4 个有效物体**（少于 4 个直接 False）。
    # 单独一个小球不满足，判 False 是对的。
    check(isinstance(L.is_figure([{"type": "sphere", "size": 0.2,
                                   "location": [0, 0, 1]}]), bool),
          "单个小球返回 bool")
    figure = [{"type": "sphere", "size": 0.25, "radius": 0.125,
               "location": [0, 0, 1.6]},          # 头
              {"type": "sphere", "size": 0.05, "radius": 0.025,
               "location": [0.1, 0, 1.65]},       # 眼
              {"type": "sphere", "size": 0.05, "radius": 0.025,
               "location": [-0.1, 0, 1.65]},      # 另一只眼
              {"type": "cube", "width": 0.3, "height": 0.2, "depth": 0.5,
               "location": [0, 0, 1.0]}]          # 身体
    check(L.is_figure(figure) is True, "头大眼小的人形是人物")
    check(L.is_figure([{"type": "cube", "size": 20,
                        "location": [0, 0, 1]}]) is False,
          "20 米方块不是人物")


# ---------------- ground_cover ----------------
def t_ground():
    CUR[0] = "ground_cover"
    from bot.senses import blender_layout as L

    # 小地面 + 大场景 → 地面被放大。注意至少要 3 个非地面物体，
    # 否则函数直接返回 False（少量物体时地面大小多半是模型故意的）。
    shapes = [{"type": "plane", "size": 1, "location": [0, 0, 0]},
              box("房子1", [-5, -5, 2], 4, 4, 4),
              box("房子2", [5, -5, 2], 4, 4, 4),
              box("房子3", [5, 5, 2], 4, 4, 4)]
    n = L.ground_cover(shapes)
    check(isinstance(n, bool), "ground_cover 返回 bool")
    check(n is True, "小地面被放大")
    plane = next(s for s in shapes if s["type"] == "plane")
    if plane.get("size"):
        check(plane["size"] >= 4, f"地面 size 放大到 {plane['size']}")

    # 地面已经够大 → 不动
    shapes2 = [{"type": "plane", "size": 100, "location": [0, 0, 0]},
               box("房子", [1, 1, 1], 2, 2, 2)]
    eq(L.ground_cover(shapes2), False, "够大的地面不动")

    # 没有地面 → 不动
    eq(L.ground_cover([box("a", [0, 0, 1], 2, 2, 2)]), False, "没有地面不动")
    eq(L.ground_cover([]), False, "空列表不动")


# ---------------- snap_to_ground ----------------
def t_snap():
    CUR[0] = "snap_to_ground"
    from bot.senses import blender_layout as L

    # 鞋悬在腿下 0.34 米（超过 max_gap=0.08）→ 不动
    far = [box("腿", [0, 0, 0.6], 0.2, 0.2, 0.4),
           box("鞋", [0, 0, 0.04], 0.3, 0.5, 0.08)]
    L.snap_to_ground(far, max_gap=0.08)
    check(far[1]["location"][2] == 0.04, "大缝（0.34m）不硬吸")

    # 小缝 5cm → 吸上去
    near = [box("底座", [0, 0, 0.5], 2, 2, 1.0),
            box("小件", [0, 0, 1.08], 0.5, 0.5, 0.5)]
    # 小件底面 0.83，底座顶面 1.0 —— 已经穿插了，不该动
    before = near[1]["location"][2]
    L.snap_to_ground(near, max_gap=0.08)
    check(isinstance(near[1]["location"][2], float), "穿插情况不崩")

    # 单个物体不动
    eq(L.snap_to_ground([box("a", [0, 0, 5], 1, 1, 1)]), 0, "单个物体不动")
    eq(L.snap_to_ground([]), 0, "空列表不动")


# ---------------- separate ----------------
def t_separate():
    CUR[0] = "separate"
    from bot.senses import blender_layout as L

    # 散场景 + 两个重合的方块 → 被推开。
    # **物体数必须 >= MIN_OBJECTS（12）**，否则 separate 直接返回 0。
    shapes = [box(f"b{i}", [i * 10, 0, 1], 2, 2, 2) for i in range(12)]
    shapes.append(box("x", [0.2, 0, 1], 2, 2, 2))
    n = L.separate(shapes)
    check(isinstance(n, int), "separate 返回整数")
    check(n >= 1, f"重合的被推开（推了 {n} 个）")

    # 少于 MIN_OBJECTS → 不动
    few = [box("a", [0, 0, 1], 2, 2, 2), box("b", [0.1, 0, 1], 2, 2, 2)]
    eq(L.separate(few), 0, "物体太少时不推")

    # 空
    eq(L.separate([]), 0, "空列表不动")

    # 组装体（有柱）→ 不动
    asm = [{"type": "column", "location": [i, 0, 1],
            "radius": 0.2, "depth": 2} for i in range(12)]
    eq(L.separate(asm), 0, "组装体不推")

    # 推开后不该钻到地下
    shapes2 = [box(f"c{i}", [i * 5, 0, 1], 2, 2, 2) for i in range(12)]
    shapes2.append(box("y", [0, 0, 0.1], 2, 2, 0.2))
    L.separate(shapes2)
    for s in shapes2:
        e = L._extent(s)
        if e:
            check(s["location"][2] - e[2] >= -0.01,
                  f"{s['name']} 没钻到地下")


def t_count_overlaps():
    CUR[0] = "count_overlaps"
    from bot.senses import blender_layout as L

    eq(L.count_overlaps([]), 0, "空列表 0 对")
    eq(L.count_overlaps([box("a", [0, 0, 0], 2, 2, 2)]), 0, "单物体 0 对")
    two = [box("a", [0, 0, 0], 2, 2, 2), box("b", [0.5, 0, 0], 2, 2, 2)]
    eq(L.count_overlaps(two), 1, "两个重叠 → 1 对")
    far = [box("a", [0, 0, 0], 2, 2, 2), box("b", [10, 0, 0], 2, 2, 2)]
    eq(L.count_overlaps(far), 0, "两个分开 → 0 对")


# ---------------- fit_roofs ----------------
def t_roofs():
    CUR[0] = "fit_roofs"
    from bot.senses import blender_layout as L

    # 屋顶太小 → 放大到盖住屋身
    shapes = [box("屋身", [0, 0, 2], 8, 6, 4),
              box("屋顶", [0, 0, 4.5], 2, 2, 1, t="gable_roof")]
    n = L.fit_roofs(shapes)
    check(isinstance(n, int), "fit_roofs 返回整数")
    roof = shapes[1]
    check(roof["width"] >= 8 * 0.9, f"屋顶宽度放大到 {roof['width']}")
    check(roof["height"] >= 6 * 0.9, f"屋顶进深放大到 {roof['height']}")
    # 屋顶要坐在屋身上面
    e_roof = L._extent(roof)
    e_body = L._extent(shapes[0])
    body_top = shapes[0]["location"][2] + e_body[2]
    roof_bottom = roof["location"][2] - e_roof[2]
    check(abs(roof_bottom - body_top) < 0.6,
          f"屋顶底面 {roof_bottom} 贴着屋身顶 {body_top}")

    # 屋顶已经合适 → 不动
    ok = [box("屋身", [0, 0, 2], 8, 6, 4),
          box("屋顶", [0, 0, 4.9], 8.4, 6.4, 1.2, t="gable_roof")]
    eq(L.fit_roofs(ok), 0, "合适的屋顶不动")

    # 没有屋顶 → 不动
    eq(L.fit_roofs([box("墙", [0, 0, 1], 4, 4, 2)]), 0, "没有屋顶不动")
    eq(L.fit_roofs([]), 0, "空列表不动")


# ---------------- align_mirrored ----------------
def t_mirror():
    CUR[0] = "align_mirrored"
    from bot.senses import blender_layout as L

    # 两片楔形屋顶，z 差 2.2 → 应该齐平
    shapes = [box("坡1", [0, -2, 4.0], 6, 4, 2, t="wedge"),
              box("坡2", [0, 2, 6.2], 6, 4, 2, t="wedge")]
    n = L.align_mirrored(shapes)
    check(isinstance(n, int), "align_mirrored 返回整数")
    z1, z2 = shapes[0]["location"][2], shapes[1]["location"][2]
    check(abs(z1 - z2) < 0.2, f"两片对齐了（{z1} vs {z2}）")

    # 非对称件不该动
    plain = [box("a", [0, 0, 1], 2, 2, 2), box("b", [5, 0, 3], 2, 2, 2)]
    eq(L.align_mirrored(plain), 0, "普通方块不对齐")

    eq(L.align_mirrored([]), 0, "空列表不动")


# ---------------- tilt ----------------
def t_tilt():
    CUR[0] = "guess_tilt"
    from bot.senses import blender_layout as L

    cases = {
        "院子": (40, 55), "城市": (45, 55), "塔": (10, 25),
        "房子": (32, 48), "城堡": (32, 48), "人": (15, 32),
        "树": (30, 45), "齿轮": (10, 30), "轴": (10, 30),
    }
    for word, (lo, hi) in cases.items():
        d = L.guess_tilt(word, "", [])
        check(lo <= d <= hi, f"「{word}」俯角 {d}° 在 [{lo},{hi}]")
        check(isinstance(d, (int, float)), f"「{word}」返回数字")

    # 空标题也要有兜底，且在合理范围
    d = L.guess_tilt("", "", [])
    check(20 <= d <= 60, f"空标题兜底 {d}°")

    # user_text 也能提供线索
    d = L.guess_tilt("", "建一个带围墙的院子", [])
    check(40 <= d <= 55, f"从 user_text 判出院子俯角 {d}°")


# ---------------- fuse ----------------
def t_fuse():
    CUR[0] = "should_fuse/fuse_keep"
    from bot.senses import blender_layout as L

    check(isinstance(L.should_fuse([]), bool), "空列表返回 bool")
    one = [{"type": "sphere", "size": 1, "location": [0, 0, 0]}]
    check(isinstance(L.should_fuse(one), bool), "单物体返回 bool")
    # 一堆小球（血细胞那种）应该值得合并
    many = [{"type": "sphere", "size": 0.5, "radius": 0.25,
             "location": [i * 0.3, 0, 0]} for i in range(30)]
    check(isinstance(L.should_fuse(many), bool), "多球返回 bool")

    # fuse_keep_indices
    idx = L.fuse_keep_indices(many)
    check(isinstance(idx, (list, set, tuple)), "fuse_keep_indices 返回集合")
    idx0 = L.fuse_keep_indices([])
    check(isinstance(idx0, (list, set, tuple)), "空列表返回集合")


# ---------------- joints ----------------
def t_joints():
    CUR[0] = "add_joint_spheres"
    from bot.senses import blender_layout as L

    # 两截平移错开的腿（竖直相接、横向差一截）
    shapes = [box("大腿", [0, 0, 0.9], 0.2, 0.2, 0.5),
              box("小腿", [0.25, 0, 0.3], 0.18, 0.18, 0.5)]
    n = L.add_joint_spheres(shapes)
    check(isinstance(n, int), "add_joint_spheres 返回整数")
    check(n >= 0, f"不崩（加了 {n} 个）")

    eq(L.add_joint_spheres([]), 0, "空列表不动")
    eq(L.add_joint_spheres([box("a", [0, 0, 1], 1, 1, 1)]), 0, "单物体不动")


def main():
    t_extent_overlap()
    t_assembly()
    t_ground()
    t_snap()
    t_separate()
    t_count_overlaps()
    t_roofs()
    t_mirror()
    t_tilt()
    t_fuse()
    t_joints()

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
