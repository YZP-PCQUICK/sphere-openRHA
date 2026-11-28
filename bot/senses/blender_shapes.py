# -*- coding: utf-8 -*-
"""Blender 里可用的形状，一大张表。

## 为什么单独拆一个文件
原来 add_shape() 是一条二十多个 elif 的长链，加一个形状要看几十行才能
找到落点，还容易漏掉参数校验。这里改成「一个形状一个函数 + 一张注册表」，
新增形状只要写一个函数再挂进 SHAPES 就行。

## 约定
每个函数签名都是 fn(bpy, math, item, helper) -> object
- item   已经过参数校验的 dict（尺寸、位置、旋转、颜色都在里面）
- helper 提供 helpers 里的公用小工具（材质、布尔、应用变换…）
返回 None 表示这个形状没建出来，调用方会跳过它而不是整个失败。
"""

# 注意：**不要在这里 import mathutils**。本文件有两处用法——
#   1) 被 blender.py 整段内联进 Blender 解释器（那边有 mathutils）
#   2) 被 Python 侧直接 import 拿 SHAPES/别名表（那边没有 mathutils）
# 顶层 import 会让第 2 种直接 ModuleNotFoundError。需要 Vector 的
# 函数在**函数体内部**再 import。

# 分类（给提示词用，也方便人看）
SHAPE_GROUPS = {
    "基本体": ["cube", "sphere", "cylinder", "cone", "torus", "plane",
               "monkey", "circle", "tube", "wedge", "gable_roof", "text"],
    "曲面": ["ico_sphere", "capsule", "pill", "disc", "ring", "arc_tube",
             "helix", "spring"],
    "棱柱": ["prism3", "prism4", "prism5", "prism6", "prism8", "prism12",
             "pyramid", "frustum"],
    "平面图形": ["ngon", "star", "cross", "arrow", "polygon_ring"],
    "自然物": ["trunk", "branch", "leaf", "rock", "boulder", "mountain",
               "cloud", "grass_tuft", "bush"],
    "构件": ["beam", "column", "arch", "staircase", "ladder", "fence",
             "brick_wall", "railing", "panel", "frame"],
    "机械": ["gear", "bolt", "nut", "washer", "shaft", "bearing",
             "pulley", "bracket"],
    "灯光相机": ["light", "camera"],
}


def _mat(helper, item, idx, rgb=None):
    """给物体挂材质。rgb 不给就用 item 里校验过的颜色。"""
    return helper["material"](item.get("name"), idx, rgb or item["color"])


# ---------------- 基本体 ----------------

def _cube(bpy, math, it, h):
    """立方体。**size=2 让边长是 2**，再 scale 一半正好得到目标尺寸。

    原来的写法是 size=1 + scale(w/2)，出来只有 w/2 —— 所有方块都
    缩水一半（砖墙的砖看着比格子小一大截就是这原因）。
    用 size=2 配 scale/2，语义和 Blender 的 radius/diameter 一致。
    """
    bpy.ops.mesh.primitive_cube_add(size=2, location=it["location"])
    o = bpy.context.active_object
    o.scale = (it["width"] / 2, it["height"] / 2, it["depth"] / 2)
    bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
    return o


def _sphere(bpy, math, it, h):
    # 默认段数给足。32x16 在特写里（头像、卡通人物）能看出明显棱面，
    # 用户要的是"可爱圆润"，不是低模。64x32 顶点数也就几千，代价可忽略。
    bpy.ops.mesh.primitive_uv_sphere_add(
        radius=it["radius"], segments=it.get("segments", 64),
        ring_count=it.get("rings", 32), location=it["location"])
    return bpy.context.active_object


def _ico_sphere(bpy, math, it, h):
    bpy.ops.mesh.primitive_ico_sphere_add(
        radius=it["radius"], subdivisions=it.get("subdivisions", 3),
        location=it["location"])
    return bpy.context.active_object


def _cylinder(bpy, math, it, h):
    bpy.ops.mesh.primitive_cylinder_add(
        radius=it["radius"], depth=it["depth"],
        vertices=it.get("vertices", 48), location=it["location"])
    return bpy.context.active_object


def _cone(bpy, math, it, h):
    r2 = it.get("radius2", 0.0)
    bpy.ops.mesh.primitive_cone_add(
        radius1=it["radius"], radius2=r2, depth=it["depth"],
        vertices=it.get("vertices", 32), location=it["location"])
    return bpy.context.active_object


def _frustum(bpy, math, it, h):
    """截头圆锥/棱台：上下半径都指定。"""
    bpy.ops.mesh.primitive_cone_add(
        radius1=it["radius"], radius2=it.get("radius2", it["radius"] * 0.5),
        depth=it["depth"], vertices=it.get("vertices", 32),
        location=it["location"])
    return bpy.context.active_object


def _pyramid(bpy, math, it, h):
    bpy.ops.mesh.primitive_cone_add(
        radius1=it["radius"], radius2=0.0, depth=it["depth"],
        vertices=it.get("sides", 4), location=it["location"])
    o = bpy.context.active_object
    o.rotation_euler[2] = math.radians(45)
    return o


def _torus(bpy, math, it, h):
    # radius 是**环半径**（圆心到管心），不是外径。
    # 形状层之前把 radius 兜底成 size（=2），于是没写半径的圆环
    # 半径 2 米、**直径 4.67 米**——实测机器人做轮子用的两个圆环
    # 比 1.6 米高的人还大 3 倍，把整个模型压成地上一圈跑道。
    # 按外径折算：major + minor = 外半径。
    minor = it.get("minor_radius") or max(0.01, it["radius"] / 6)
    major = max(0.01, it["radius"] - minor)
    bpy.ops.mesh.primitive_torus_add(
        major_radius=major, minor_radius=minor,
        major_segments=it.get("segments", 48),
        minor_segments=it.get("minor_segments", 12),
        location=it["location"])
    return bpy.context.active_object


def _plane(bpy, math, it, h):
    bpy.ops.mesh.primitive_plane_add(size=it["size"], location=it["location"])
    return bpy.context.active_object


def _monkey(bpy, math, it, h):
    bpy.ops.mesh.primitive_monkey_add(size=it["size"], location=it["location"])
    return bpy.context.active_object


def _circle(bpy, math, it, h):
    bpy.ops.mesh.primitive_circle_add(
        radius=it["radius"], fill_type="NGON", location=it["location"])
    return bpy.context.active_object


def _tube(bpy, math, it, h):
    return h["boolean_hollow"](it, it.get("inner_radius", it["radius"] * 0.7))


def _wedge(bpy, math, it, h):
    o = _cube(bpy, math, it, h)
    bpy.context.view_layer.objects.active = o
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.mesh.bisect(plane_co=(0, 0, it["depth"] / 2),
                        plane_no=(0, 1, -1), clear_outer=True)
    bpy.ops.object.mode_set(mode="OBJECT")
    return o


def _gable_roof(bpy, math, it, h):
    """人字（双坡）屋顶：**一整片**，不是拼两片。

    ## 为什么要单独做这个形状
    用户投诉"这个房子的屋顶怎么是歪的"，追下去发现主控根本搭不出来：
    它试过两种写法，两种都是错的（实测 model_151 / model_172）：
      - 两片 wedge 上下摞：z 差 2.2 米，渲出来是一高一低的断屋顶
      - 两片 wedge 原地重叠：中心完全重合，只剩一块平顶
    原因很直白——`wedge` 只是"切掉一角的方块"，要拼成人字得让两片
    各自朝相反方向倾斜再严丝合缝地对齐，这已经超出"填几个数字"的
    能力了。与其指望它算对，不如给一个**一次就成型**的形状。

    ## 参数语义（和 cube 一致）
      width  = 屋脊方向的长（房子宽）
      height = 进深（从屋檐到屋檐）
      depth  = 屋顶有多高（从底到屋脊）
    底面贴在 location.z - depth/2，屋脊在 location.z + depth/2。
    """
    w = float(it.get("width") or it.get("size") or 1.0)
    d = float(it.get("height") or it.get("size") or 1.0)
    roof_h = float(it.get("depth") or it.get("size") or 1.0)
    hw, hd, hh = w / 2.0, d / 2.0, roof_h / 2.0
    cx, cy, cz = (float(v) for v in it["location"])

    # 直接按顶点建：三棱柱躺下来就是人字屋顶。
    # 三角形截面在 **Y-Z 平面**，沿 **X** 拉出宽度 w：
    #   两个屋檐 (-hd, -hh)、(+hd, -hh)，一个屋脊 (0, +hh)
    # 手工给顶点比旋转一个 primitive 可靠得多——旋转轴最容易搞错，
    # 实测转错过两次（屋顶立成一面墙 / 屋顶横躺）。
    from mathutils import Vector

    tri = [(-hd, -hh), (hd, -hh), (0.0, hh)]
    verts = []
    for x in (-hw, hw):
        for (y, z) in tri:
            verts.append((cx + x, cy + y, cz + z))
    # 顶点顺序：0..2 是 -X 端，3..5 是 +X 端
    faces = [
        (0, 2, 1),          # -X 端盖
        (3, 4, 5),          # +X 端盖
        (0, 1, 4, 3),       # 底面（两个屋檐之间）
        (1, 2, 5, 4),       # 一坡
        (2, 0, 3, 5),       # 另一坡
    ]
    me = bpy.data.meshes.new("gable_roof")
    me.from_pydata([tuple(v) for v in verts], [], faces)
    me.update()
    o = bpy.data.objects.new("gable_roof", me)
    bpy.context.collection.objects.link(o)
    return o


# ---------------- 曲面 ----------------

def _capsule(bpy, math, it, h):
    """胶囊：圆柱 + 两端半球。"""
    r, d = it["radius"], it["depth"]
    if d > 2 * r:
        cyl_h = d - 2 * r
    else:
        cyl_h = 0.01
        r = d / 2
    bpy.ops.mesh.primitive_cylinder_add(
        radius=r, depth=cyl_h, location=it["location"])
    body = bpy.context.active_object
    curves = [body]
    for sign in (1, -1):
        loc = (it["location"][0], it["location"][1],
               it["location"][2] + sign * cyl_h / 2)
        bpy.ops.mesh.primitive_uv_sphere_add(radius=r, location=loc)
        curves.append(bpy.context.active_object)
    return h["join"](curves, "capsule")


def _pill(bpy, math, it, h):
    return _capsule(bpy, math, it, h)


def _text(bpy, math, it, h):
    """立体文字。参数：text=内容、depth=挤出厚度、size=字号。

    **为什么要补这个形状**：提示词里一直告诉模型可以用 `text`
    （SHAPE_PARAMS 里有它的参数说明），但 SHAPES 表里没有实现——
    模型给了 `{"type":"text","text":"Hello"}` 会被
    `normalize_kind` 兜底成 cube，用户拿到一个方块，
    完全不知道字去哪了。
    """
    body = str(it.get("text") or it.get("name") or "A")[:40]
    size = float(it.get("size") or it.get("radius") or 1.0)
    thick = float(it.get("depth") or max(0.02, size * 0.1))
    cu = bpy.data.curves.new(name="text", type="FONT")
    cu.body = body
    cu.size = size
    cu.extrude = max(0.001, thick / 2.0)   # extrude 是单边，总量是 2 倍
    o = bpy.data.objects.new("text", cu)
    o.location = tuple(it["location"])
    bpy.context.collection.objects.link(o)
    return o


def _disc(bpy, math, it, h):
    bpy.ops.mesh.primitive_cylinder_add(
        radius=it["radius"], depth=max(0.005, it.get("depth", 0.02)),
        vertices=it.get("vertices", 48), location=it["location"])
    return bpy.context.active_object


def _ring(bpy, math, it, h):
    """平放的圆环（像垫圈），用空心圆柱但很薄。"""
    inner = it.get("inner_radius") or it["radius"] * 0.6
    return h["boolean_hollow"](it, inner, depth=max(0.01, it.get("depth", 0.2)))


def _helix(bpy, math, it, h):
    """螺旋线（细管）。turns 圈，radius 半径，depth 总高。"""
    turns = max(1, int(it.get("turns", 3)))
    radius = it["radius"]
    height = it["depth"]
    thick = max(0.002, it.get("minor_radius", radius * 0.08))
    steps = max(24, turns * 24)

    bpy.ops.curve.primitive_bezier_circle_add(
        radius=thick, location=(0, 0, 0))
    prof = bpy.context.active_object
    prof.name = "helix_prof"

    pts = []
    for i in range(steps + 1):
        t = i / steps
        ang = 2 * math.pi * turns * t
        pts.append((radius * math.cos(ang), radius * math.sin(ang),
                    height * t))

    cu = bpy.data.curves.new("helix", type="CURVE")
    cu.dimensions = "3D"
    cu.bevel_depth = thick
    cu.bevel_resolution = 4
    sp = cu.splines.new("POLY")
    sp.points.add(len(pts) - 1)
    for p, co in zip(sp.points, pts):
        p.co = (co[0], co[1], co[2], 1)
    obj = bpy.data.objects.new("helix", cu)
    bpy.context.collection.objects.link(obj)
    obj.location = it["location"]
    bpy.data.objects.remove(prof, do_unlink=True)
    return h["curve_to_mesh"](obj)


def _spring(bpy, math, it, h):
    return _helix(bpy, math, it, h)


def _arc_tube(bpy, math, it, h):
    """圆弧管：angle 度数的弧，**立在 XY 竖直面内**。

    原来在 XY 平面里画（z=0），也就是**平躺在地上**的弧。建"拱桥"
    渲出来是一根贴地的圆环，桥面两块板悬在空中——用户看到的
    "拱桥"完全没有拱。拱必须立起来才叫拱。

    立在 XZ 面：x = r*cos(a)，z = r*sin(a)，沿 y 方向给厚度。
    """
    ang = math.radians(it.get("angle", 180))
    radius = it["radius"]
    # **管径只认 minor_radius，绝不拿 depth 当管径。**
    # 原来写 `bevel_depth = it.get("depth", thick) / 2`，而 depth 在
    # 本项目是**竖直高度**（拱门 2.48 米）——于是管径成了 1.24 米，
    # 一个 4.8 米宽的拱门变成一根趴在地上的粗胖 U 形管，完全看不出
    # 是门洞（实测 render_186/187 门口那坨棕色）。thick 算出来就没用上。
    thick = max(0.002, it.get("minor_radius", radius * 0.1))

    steps = max(12, int(abs(ang) / (math.pi / 24)))

    cu = bpy.data.curves.new("arc", type="CURVE")
    cu.dimensions = "3D"
    cu.bevel_depth = max(0.002, thick / 2)
    cu.bevel_resolution = 4
    sp = cu.splines.new("POLY")
    sp.points.add(steps)
    for i in range(steps + 1):
        t = i / steps
        a = ang * t
        sp.points[i].co = (radius * math.cos(a), 0, radius * math.sin(a), 1)
    obj = bpy.data.objects.new("arc", cu)
    bpy.context.collection.objects.link(obj)
    obj.location = it["location"]
    return h["curve_to_mesh"](obj)


# ---------------- 棱柱（正多边形拉伸） ----------------

def _prism(bpy, math, it, h, sides):
    bpy.ops.mesh.primitive_cylinder_add(
        radius=it["radius"], depth=it["depth"], vertices=sides,
        location=it["location"])
    return bpy.context.active_object


def _prism3(bpy, math, it, h):
    return _prism(bpy, math, it, h, 3)


def _prism4(bpy, math, it, h):
    return _prism(bpy, math, it, h, 4)


def _prism5(bpy, math, it, h):
    return _prism(bpy, math, it, h, 5)


def _prism6(bpy, math, it, h):
    return _prism(bpy, math, it, h, 6)


def _prism8(bpy, math, it, h):
    return _prism(bpy, math, it, h, 8)


def _prism12(bpy, math, it, h):
    return _prism(bpy, math, it, h, 12)


# ---------------- 平面图形 ----------------

def _ngon(bpy, math, it, h):
    sides = max(3, int(it.get("sides", 6)))
    bpy.ops.mesh.primitive_circle_add(
        radius=it["radius"], vertices=sides, fill_type="NGON",
        location=it["location"])
    o = bpy.context.active_object
    solid = it.get("depth", 0)
    if solid > 0:
        mod = o.modifiers.new("sol", "SOLIDIFY")
        mod.thickness = solid
        bpy.context.view_layer.objects.active = o
        bpy.ops.object.modifier_apply(modifier=mod.name)
    return o


def _star(bpy, math, it, h):
    """星形：points 个角。"""
    n = max(3, int(it.get("points", 5)))
    ro, ri = it["radius"], it.get("inner_radius") or it["radius"] * 0.45
    verts, faces = [], []
    for i in range(n * 2):
        a = math.pi * i / n
        r = ro if i % 2 == 0 else ri
        verts.append((r * math.cos(a), r * math.sin(a), 0))
    faces.append(list(range(n * 2)))
    me = bpy.data.meshes.new("star")
    me.from_pydata(verts, [], faces)
    me.update()
    o = bpy.data.objects.new("star", me)
    bpy.context.collection.objects.link(o)
    o.location = it["location"]
    solid = it.get("depth", 0)
    if solid > 0:
        bpy.context.view_layer.objects.active = o
        mod = o.modifiers.new("sol", "SOLIDIFY")
        mod.thickness = solid
        bpy.ops.object.modifier_apply(modifier=mod.name)
    return o


def _cross(bpy, math, it, h):
    """十字/加号。"""
    r = it["radius"]
    arm = max(0.01, it.get("arm", r * 0.35))
    d = max(0.01, it.get("depth", 0.2))
    parts = []
    for sx, sy in ((1, 0), (0, 1)):
        sub = dict(it)
        sub["width"] = r * 2 if sx else arm * 2
        sub["height"] = arm * 2 if sx else r * 2
        sub["depth"] = d
        parts.append(_cube(bpy, math, sub, h))
    return h["join"](parts, "cross")


def _arrow(bpy, math, it, h):
    """箭头：杆 + 三角头。"""
    r = it["radius"]
    d = max(0.01, it.get("depth", 0.2))
    shaft = dict(it)
    shaft["width"] = r * 2
    shaft["height"] = r * 0.5
    shaft["depth"] = d
    body = _cube(bpy, math, shaft, h)
    head = dict(it)
    head["radius"] = r * 0.7
    head["depth"] = d
    head["sides"] = 3
    head["location"] = (it["location"][0] + r * 1.2, it["location"][1],
                        it["location"][2])
    tip = _prism3(bpy, math, head, h)
    return h["join"]([body, tip], "arrow")


def _polygon_ring(bpy, math, it, h):
    n = max(3, int(it.get("sides", 6)))
    outer = it["radius"]
    inner = it.get("inner_radius") or outer * 0.7
    verts, faces = [], []
    for i in range(n):
        a = 2 * math.pi * i / n
        verts.append((outer * math.cos(a), outer * math.sin(a), 0))
    for i in range(n):
        a = 2 * math.pi * i / n
        verts.append((inner * math.cos(a), inner * math.sin(a), 0))
    for i in range(n):
        j = (i + 1) % n
        faces.append([i, j, n + j, n + i])
    me = bpy.data.meshes.new("pring")
    me.from_pydata(verts, [], faces)
    me.update()
    o = bpy.data.objects.new("pring", me)
    bpy.context.collection.objects.link(o)
    o.location = it["location"]
    return o


# ---------------- 自然物 ----------------

def _trunk(bpy, math, it, h):
    """树干：带点锥度的圆柱，底粗顶细，比单纯 cylinder 自然。"""
    r = it["radius"]
    top = it.get("radius2") or r * 0.7
    bpy.ops.mesh.primitive_cone_add(
        radius1=r, radius2=top, depth=it["depth"],
        vertices=it.get("vertices", 12), location=it["location"])
    return bpy.context.active_object


def _branch(bpy, math, it, h):
    """树枝：细长锥体，默认斜向上长，rotation 可调。"""
    return _trunk(bpy, math, it, h)


def _leaf(bpy, math, it, h):
    """叶片：压扁的球。"""
    o = _sphere(bpy, math, it, h)
    o.scale = (1.0, 0.35, 1.6)
    bpy.context.view_layer.objects.active = o
    bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
    return o


def _rock(bpy, math, it, h):
    """石头：低面数球 + 置换，做出不规则感。"""
    o = _ico_sphere(bpy, math, dict(it, subdivisions=it.get("subdivisions", 1)), h)
    o.scale = (1.0, it.get("width_ratio", 0.85), it.get("height_ratio", 0.6))
    bpy.context.view_layer.objects.active = o
    bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
    return o


def _boulder(bpy, math, it, h):
    return _rock(bpy, math, it, h)


def _mountain(bpy, math, it, h):
    o = _cone(bpy, math, dict(it, vertices=it.get("vertices", 7)), h)
    return o


def _cloud(bpy, math, it, h):
    """云：几个球拼一起。"""
    r = it["radius"]
    loc = it["location"]
    parts = []
    offsets = [(0, 0, 0, 1.0), (r * 0.9, r * 0.2, 0, 0.75),
               (-r * 0.85, r * 0.1, 0, 0.8), (r * 0.35, -r * 0.5, r * 0.2, 0.65),
               (-r * 0.25, r * 0.45, r * 0.1, 0.7)]
    for dx, dy, dz, sc in offsets:
        sub = dict(it)
        sub["radius"] = r * sc
        sub["location"] = (loc[0] + dx, loc[1] + dy, loc[2] + dz)
        parts.append(_sphere(bpy, math, sub, h))
    return h["join"](parts, "cloud")


def _grass_tuft(bpy, math, it, h):
    """草丛：几片细长锥体向外张。"""
    r = it["radius"]
    n = max(3, int(it.get("blades", 6)))
    parts = []
    for i in range(n):
        a = 2 * math.pi * i / n
        sub = dict(it)
        sub["radius"] = r * 0.12
        sub["depth"] = it["depth"] * (0.75 + 0.5 * ((i * 7) % 5) / 5)
        sub["location"] = (it["location"][0] + r * 0.4 * math.cos(a),
                           it["location"][1] + r * 0.4 * math.sin(a),
                           it["location"][2] + sub["depth"] / 2)
        blade = _cone(bpy, math, dict(sub, radius=sub["radius"]), h)
        blade.rotation_euler[0] = math.radians(12 * (1 if i % 2 else -1))
        parts.append(blade)
    return h["join"](parts, "grass")


def _bush(bpy, math, it, h):
    """灌木：底部一个扁球 + 上面几个小球。"""
    r = it["radius"]
    loc = it["location"]
    parts = []
    for i in range(3):
        a = 2 * math.pi * i / 3
        sub = dict(it)
        sub["radius"] = r * (0.75 if i else 1.0)
        sub["location"] = (loc[0] + r * 0.5 * math.cos(a),
                           loc[1] + r * 0.5 * math.sin(a),
                           loc[2] + (0 if i else r * 0.4))
        parts.append(_sphere(bpy, math, sub, h))
    return h["join"](parts, "bush")


# ---------------- 构件 ----------------

def _beam(bpy, math, it, h):
    return _cube(bpy, math, it, h)


def _column(bpy, math, it, h):
    return _cylinder(bpy, math, it, h)


def _arch(bpy, math, it, h):
    """拱：半圆环。"""
    sub = dict(it)
    sub["angle"] = it.get("angle", 180)
    sub["minor_radius"] = it.get("minor_radius") or it["radius"] * 0.12
    return _arc_tube(bpy, math, sub, h)


def _staircase(bpy, math, it, h):
    """楼梯：steps 级，每级抬高 rise、进深 run。"""
    n = max(1, int(it.get("steps", 5)))
    rise = it.get("rise", it["depth"] / n)
    run = it.get("run", it["width"] / n)
    loc = it["location"]
    parts = []
    for i in range(n):
        sub = dict(it)
        sub["width"] = it["width"]
        sub["height"] = run
        sub["depth"] = rise * (i + 1)
        sub["location"] = (loc[0], loc[1] + i * run, loc[2] + rise * (i + 1) / 2)
        parts.append(_cube(bpy, math, sub, h))
    return h["join"](parts, "stairs")


def _ladder(bpy, math, it, h):
    """梯子：两根立柱 + rungs 根横档。"""
    n = max(1, int(it.get("rungs", 5)))
    w = it["width"]
    d = it["depth"]
    loc = it["location"]
    t = max(0.02, w * 0.06)
    parts = []
    for sx in (-1, 1):
        sub = dict(it)
        sub["width"] = t
        sub["height"] = t
        sub["depth"] = d
        sub["location"] = (loc[0] + sx * w / 2, loc[1], loc[2] + d / 2)
        parts.append(_cube(bpy, math, sub, h))
    for i in range(n):
        sub = dict(it)
        sub["width"] = w
        sub["height"] = t
        sub["depth"] = t
        sub["location"] = (loc[0], loc[1], loc[2] + d * (i + 0.5) / n)
        parts.append(_cube(bpy, math, sub, h))
    return h["join"](parts, "ladder")


def _fence(bpy, math, it, h):
    """栅栏：posts 根柱子 + 两道横杆。"""
    n = max(2, int(it.get("posts", 4)))
    w = it["width"]
    loc = it["location"]
    t = max(0.02, w * 0.05)
    parts = []
    for i in range(n):
        sub = dict(it)
        sub["width"] = t
        sub["height"] = t
        sub["depth"] = it["depth"]
        sub["location"] = (loc[0] + w * (i / (n - 1) - 0.5), loc[1],
                           loc[2] + it["depth"] / 2)
        parts.append(_cube(bpy, math, sub, h))
    for k in (0.3, 0.7):
        sub = dict(it)
        sub["width"] = w
        sub["height"] = t
        sub["depth"] = t
        sub["location"] = (loc[0], loc[1], loc[2] + it["depth"] * k)
        parts.append(_cube(bpy, math, sub, h))
    return h["join"](parts, "fence")


def _brick_wall(bpy, math, it, h):
    """砖墙：交错排列的砖块。

    尺寸语义（和 cube 一致）：width 是横向长度(X)，height 是墙高(Z)，
    depth 是墙厚(Y)。之前把 depth 当墙高、height 当砖厚，建出来
    是一块实心大方块，完全看不出砖缝。
    """
    # **注意坐标约定**：本项目的 cube 是 X=width, Y=height, Z=depth，
    # 也就是"height"是进深、"depth"才是竖直高度，跟直觉相反。
    # 砖墙要竖着立在 Z 上，所以墙高读 depth、墙厚读 height。
    w = it["width"]
    wall_h = it["depth"]
    thick = max(0.02, it.get("height", 0.2))
    rows = max(1, int(it.get("rows", max(3, int(wall_h / 0.3)))))
    cols = max(1, int(it.get("cols", max(3, int(w / 0.5)))))
    # 缝隙要小：按砖宽的 4% 算。之前取 min(0.02, ...)，砖一多就
    # 相对缝太大，看着像一堆散落的积木而不是墙。
    bw = w / cols          # 单砖宽（含缝的格宽）
    bh = wall_h / rows     # 单砖高（含缝的格高）
    gap = max(0.002, it.get("gap", min(bw, bh) * 0.03))
    loc = it["location"]
    z0 = loc[2] - wall_h / 2   # location 是中心，砖从底部往上码

    parts = []
    for r in range(rows):
        # 隔行错开半块，就是"砖缝交错"的样子
        shift = (bw / 2) if r % 2 else 0.0
        for c in range(cols):
            x = loc[0] - w / 2 + c * bw + bw / 2 + shift
            if x + bw / 2 > loc[0] + w / 2 + 0.001:
                continue   # 错位后超出墙宽的半砖丢掉，别伸出去
            sub = dict(it)
            sub["width"] = bw - gap
            sub["height"] = thick
            sub["depth"] = bh - gap
            sub["location"] = (x, loc[1], z0 + r * bh + bh / 2)
            parts.append(_cube(bpy, math, sub, h))
    return h["join"](parts, "wall")


def _railing(bpy, math, it, h):
    """栏杆：和 fence 一样，但高度取 height 而不是 depth。

    主控按 cube 的语义传参（width 长 / height 高 / depth 厚），
    而 fence 的老语义是 depth = 高度。直接复用 _fence 会让栏杆
    变成"贴着桥面的一条 20 厘米高的小栅栏"。
    """
    sub = dict(it)
    if sub.get("height") and not sub.get("depth"):
        sub["depth"] = sub["height"]
    else:
        sub["depth"] = max(sub.get("height") or 0.9, 0.3)
    return _fence(bpy, math, sub, h)


def _panel(bpy, math, it, h):
    sub = dict(it)
    sub["depth"] = max(0.01, it.get("depth", 0.05))
    return _cube(bpy, math, sub, h)


def _frame(bpy, math, it, h):
    """画框/窗框：外框减内框。"""
    outer = dict(it)
    outer["depth"] = max(0.01, it.get("depth", 0.1))
    o = _cube(bpy, math, outer, h)
    inner = dict(it)
    inner["width"] = it["width"] * 0.82
    inner["height"] = it["height"] * 0.82
    inner["depth"] = outer["depth"] * 1.5
    cut = _cube(bpy, math, inner, h)
    return h["boolean_op"](o, cut, "DIFFERENCE")


# ---------------- 机械 ----------------

def _gear(bpy, math, it, h):
    """齿轮：圆盘 + teeth 个齿。"""
    r = it["radius"]
    teeth = max(6, int(it.get("teeth", 12)))
    d = max(0.02, it.get("depth", 0.1))
    loc = it["location"]
    parts = []
    base = dict(it)
    base["radius"] = r
    base["depth"] = d
    parts.append(_cylinder(bpy, math, dict(base, vertices=teeth * 2), h))
    tw = r * 0.22
    for i in range(teeth):
        a = 2 * math.pi * i / teeth
        sub = dict(it)
        sub["width"] = tw
        sub["height"] = tw
        sub["depth"] = d
        sub["location"] = (loc[0] + (r + tw * 0.4) * math.cos(a),
                           loc[1] + (r + tw * 0.4) * math.sin(a), loc[2])
        tooth = _cube(bpy, math, sub, h)
        tooth.rotation_euler[2] = a
        parts.append(tooth)
    return h["join"](parts, "gear")


def _bolt(bpy, math, it, h):
    """螺栓：六角头 + 杆。"""
    r = it["radius"]
    loc = it["location"]
    head_h = r * 0.6
    head = dict(it)
    head["radius"] = r
    head["depth"] = head_h
    head["vertices"] = 6
    head["location"] = (loc[0], loc[1], loc[2] + it["depth"] / 2 - head_h / 2)
    o1 = _cylinder(bpy, math, head, h)
    shaft = dict(it)
    shaft["radius"] = r * 0.45
    shaft["depth"] = it["depth"] - head_h
    shaft["location"] = (loc[0], loc[1], loc[2] - head_h / 2)
    o2 = _cylinder(bpy, math, shaft, h)
    return h["join"]([o1, o2], "bolt")


def _nut(bpy, math, it, h):
    inner = it.get("inner_radius") or it["radius"] * 0.55
    sub = dict(it)
    sub["vertices"] = 6
    sub["depth"] = max(0.01, it.get("depth", it["radius"] * 0.6))
    return h["boolean_hollow"](sub, inner)


def _washer(bpy, math, it, h):
    sub = dict(it)
    sub["depth"] = max(0.005, it.get("depth", it["radius"] * 0.15))
    return h["boolean_hollow"](sub, it.get("inner_radius") or it["radius"] * 0.55)


def _shaft(bpy, math, it, h):
    return _cylinder(bpy, math, it, h)


def _bearing(bpy, math, it, h):
    """轴承：外圈 + 内圈 + 几个滚珠。"""
    r = it["radius"]
    d = max(0.02, it.get("depth", r * 0.4))
    loc = it["location"]
    parts = []
    outer = dict(it)
    outer["depth"] = d
    parts.append(h["boolean_hollow"](outer, r * 0.75, depth=d))
    inner = dict(it)
    inner["radius"] = r * 0.45
    inner["depth"] = d
    parts.append(h["boolean_hollow"](inner, r * 0.25, depth=d))
    n = max(4, int(it.get("balls", 8)))
    for i in range(n):
        a = 2 * math.pi * i / n
        sub = dict(it)
        sub["radius"] = r * 0.13
        sub["location"] = (loc[0] + r * 0.6 * math.cos(a),
                           loc[1] + r * 0.6 * math.sin(a), loc[2])
        parts.append(_sphere(bpy, math, sub, h))
    return h["join"](parts, "bearing")


def _pulley(bpy, math, it, h):
    sub = dict(it)
    sub["depth"] = max(0.02, it.get("depth", it["radius"] * 0.5))
    return h["boolean_hollow"](sub, it.get("inner_radius") or it["radius"] * 0.3)


def _bracket(bpy, math, it, h):
    """L 形支架。"""
    w, d = it["width"], it["depth"]
    t = max(0.02, it.get("thickness", w * 0.15))
    loc = it["location"]
    a = dict(it)
    a["width"] = w
    a["height"] = t
    a["depth"] = d
    a["location"] = (loc[0], loc[1], loc[2] + d / 2)
    b = dict(it)
    b["depth"] = t
    b["height"] = d
    b["location"] = (loc[0], loc[1], loc[2] + d / 2)
    return h["join"]([_cube(bpy, math, a, h), _cube(bpy, math, b, h)], "bracket")


# ---------------- 灯光相机 ----------------

def _light(bpy, math, it, h):
    kind = str(it.get("light_type") or "POINT").upper()
    if kind not in ("POINT", "SUN", "SPOT", "AREA"):
        kind = "POINT"
    bpy.ops.object.light_add(type=kind, location=it["location"])
    o = bpy.context.active_object
    energy = it.get("energy", 100)
    try:
        o.data.energy = energy
    except AttributeError:
        pass
    if kind == "AREA":
        try:
            o.data.size = it.get("size", 1.0)
        except AttributeError:
            pass
    return o


def _camera(bpy, math, it, h):
    bpy.ops.object.camera_add(location=it["location"])
    return bpy.context.active_object


# 主控会自己发明形状名（实测写过 flower / rail / plant / floor）。
# 这些不是语法错，只是叫法不同——映射到库里最接近的那个，
# 总比整个物体被丢掉好。
SHAPE_ALIASES = {
    "flower": "sphere", "花": "sphere", "花朵": "sphere",
    "plant": "bush", "植物": "bush", "盆栽": "bush",
    "rail": "railing", "扶手": "railing",
    "railing": "railing",
    "floor": "plane", "地板": "plane", "ground": "plane", "地面": "plane",
    "wall": "brick_wall", "墙": "brick_wall",
    # **"屋顶"必须映射到人字屋顶，不是四棱柱。**
    # 原来写 `"roof": "prism4"`，而 prism4 是**竖着的四棱柱**——拿来
    # 当屋顶就是一个杵在房顶上的方块。实测用户投诉"这个房子的屋顶
    # 怎么是歪的"，根子上就是这条别名：主控想建屋顶，库里给它的
    # 是根柱子，它只好自己拿 wedge 去拼，拼出来的自然是歪的。
    "roof": "gable_roof", "屋顶": "gable_roof",
    "房顶": "gable_roof", "双坡屋顶": "gable_roof",
    "人字屋顶": "gable_roof", "gable": "gable_roof",
    "slanted_roof": "gable_roof", "pitched_roof": "gable_roof",
    "table": "cube", "桌": "cube", "桌子": "cube",
    "chair": "cube", "椅": "cube", "椅子": "cube",
    "sofa": "cube", "沙发": "cube",
    "bed": "cube", "床": "cube",
    "cabinet": "cube", "柜": "cube", "橱柜": "cube",
    "door": "panel", "门": "panel",
    "window": "frame", "窗": "frame", "窗户": "frame",
    "lamp": "sphere", "灯": "sphere", "台灯": "sphere",
    "pillar": "column", "柱": "column", "柱子": "column",
    "stair": "staircase", "stairs": "staircase", "楼梯": "staircase",
    "stick": "cylinder", "杆": "cylinder", "棍": "cylinder",
    "ball": "sphere", "圆球": "sphere",
    "box": "cube", "方块": "cube",
    "bar": "beam", "梁": "beam",
    "pot": "frustum", "花盆": "frustum",
    "tree": "trunk", "树": "trunk",
    "hill": "mountain", "山丘": "mountain",
    "stone": "rock", "石块": "rock",
    "grass": "grass_tuft", "草": "grass_tuft",
    "fence_post": "fence", "栅栏": "fence",
    "arc": "arch", "拱门": "arch",
}


# 认不出名字时按关键词猜基本体。顺序有讲究：先匹配长词，
# 否则 "sun" 会先撞上 "s" 之类的短规则。
_FALLBACK_RULES = [
    (("sun", "star", "light", "lamp", "灯", "太阳", "星"), "sphere"),
    (("wall", "墙", "board", "panel", "板"), "panel"),
    (("path", "road", "road", "地面", "路", "walk"), "plane"),
    (("roof", "tent", "顶"), "gable_roof"),
    (("rrect", "rbox", "rounded", "圆角"), "cube"),
    (("tree", "trunk", "树"), "trunk"),
    (("leaf", "foliage", "叶"), "leaf"),
    (("rock", "stone", "石"), "rock"),
    (("grass", "草"), "grass_tuft"),
    (("cloud", "云"), "cloud"),
    (("table", "desk", "桌"), "cube"),
    (("chair", "sofa", "seat", "椅", "沙发"), "cube"),
    (("bed", "床"), "cube"),
    (("cabinet", "shelf", "柜", "架"), "cube"),
    (("door", "gate", "门"), "panel"),
    (("window", "窗"), "frame"),
    (("column", "pillar", "柱"), "column"),
    (("stair", "step", "楼梯"), "staircase"),
    (("fence", "栅栏"), "fence"),
    (("gear", "齿轮"), "gear"),
    (("bolt", "screw", "螺"), "bolt"),
    (("ring", "环"), "torus"),
    (("tube", "pipe", "管"), "tube"),
    (("cone", "锥"), "cone"),
    (("cylinder", "柱体"), "cylinder"),
    (("sphere", "ball", "球"), "sphere"),
]


def normalize_kind(kind):
    """把各种叫法归一到库里的名字。

    ## 为什么要有兜底猜
    主控**每次都会发明新名字**。压测 15 个场景，先后出现过
    flower / rail / rrect / path / sun —— 每次补别名，下次又冒出新的。
    与其穷举，不如认不出时按关键词猜个最接近的基本体：
    物体还在（位置、颜色、尺寸都对），只是形状从"圆角矩形"变成"方块"。
    这比整个物体消失好得多——用户根本不知道少了什么。
    """
    k = str(kind or "").strip().lower()
    if k in SHAPES:
        return k
    if k in SHAPE_ALIASES:
        return SHAPE_ALIASES[k]
    for words, target in _FALLBACK_RULES:
        if any(w in k for w in words):
            return target
    # **空 kind 原样返回空串**（调用方据此跳过并记日志）。
    # 不给它兜底成 cube：`{"type": ""}` 通常意味着模型输出损坏，
    # 拿一个 2 米大方块顶上，比少一个物体更难发现问题。
    # 非空的未知名才兜底成 cube——那是"名字没认出来"，物体本身是有效的。
    return "cube" if k else k


SHAPES = {
    # 基本体
    "cube": _cube, "sphere": _sphere, "cylinder": _cylinder, "cone": _cone,
    "torus": _torus, "plane": _plane, "monkey": _monkey, "circle": _circle,
    "tube": _tube, "wedge": _wedge, "gable_roof": _gable_roof,
    "text": _text,
    # 曲面
    "ico_sphere": _ico_sphere, "capsule": _capsule, "pill": _pill,
    "disc": _disc, "ring": _ring, "arc_tube": _arc_tube,
    "helix": _helix, "spring": _spring,
    # 棱柱
    "prism3": _prism3, "prism4": _prism4, "prism5": _prism5,
    "prism6": _prism6, "prism8": _prism8, "prism12": _prism12,
    "pyramid": _pyramid, "frustum": _frustum,
    # 平面图形
    "ngon": _ngon, "star": _star, "cross": _cross, "arrow": _arrow,
    "polygon_ring": _polygon_ring,
    # 自然物
    "trunk": _trunk, "branch": _branch, "leaf": _leaf, "rock": _rock,
    "boulder": _boulder, "mountain": _mountain, "cloud": _cloud,
    "grass_tuft": _grass_tuft, "bush": _bush,
    # 构件
    "beam": _beam, "column": _column, "arch": _arch,
    "staircase": _staircase, "ladder": _ladder, "fence": _fence,
    "brick_wall": _brick_wall, "railing": _railing, "panel": _panel,
    "frame": _frame,
    # 机械
    "gear": _gear, "bolt": _bolt, "nut": _nut, "washer": _washer,
    "shaft": _shaft, "bearing": _bearing, "pulley": _pulley,
    "bracket": _bracket,
    # 灯光相机
    "light": _light, "camera": _camera,
}

SHAPES_CN = {
    "cube": "立方体", "sphere": "球", "cylinder": "圆柱", "cone": "圆锥",
    "torus": "圆环", "plane": "平面", "monkey": "猴子头", "circle": "圆盘",
    "tube": "空心圆柱", "wedge": "楔形块", "gable_roof": "人字屋顶",
    "text": "立体文字",
    "ico_sphere": "低面球", "capsule": "胶囊", "pill": "药丸",
    "disc": "薄圆盘", "ring": "垫圈", "arc_tube": "圆弧管",
    "helix": "螺旋线", "spring": "弹簧",
    "prism3": "三棱柱", "prism4": "四棱柱", "prism5": "五棱柱",
    "prism6": "六棱柱", "prism8": "八棱柱", "prism12": "十二棱柱",
    "pyramid": "金字塔", "frustum": "棱台/圆台",
    "ngon": "正多边形", "star": "星形", "cross": "十字", "arrow": "箭头",
    "polygon_ring": "多边形环",
    "trunk": "树干", "branch": "树枝", "leaf": "叶片", "rock": "石头",
    "boulder": "大石", "mountain": "山", "cloud": "云",
    "grass_tuft": "草丛", "bush": "灌木",
    "beam": "横梁", "column": "立柱", "arch": "拱",
    "staircase": "楼梯", "ladder": "梯子", "fence": "栅栏",
    "brick_wall": "砖墙", "railing": "栏杆", "panel": "板",
    "frame": "框",
    "gear": "齿轮", "bolt": "螺栓", "nut": "螺母", "washer": "垫片",
    "shaft": "轴", "bearing": "轴承", "pulley": "滑轮", "bracket": "支架",
    "light": "灯光", "camera": "相机",
}

# 每个形状自己额外的参数，写进提示词让模型知道能填什么
SHAPE_PARAMS = {
    "sphere": "segments=分段, rings=环数",
    "ico_sphere": "subdivisions=细分级别",
    "cylinder": "vertices=边数",
    "cone": "radius2=顶半径, vertices=边数",
    "frustum": "radius2=顶半径",
    "pyramid": "sides=边数",
    "torus": "minor_radius=管半径, segments, minor_segments",
    "ngon": "sides=边数, depth=厚度",
    "star": "points=角数, inner_radius=内半径, depth=厚度",
    "cross": "arm=臂宽, depth=厚度",
    "arrow": "depth=厚度",
    "helix": "turns=圈数, minor_radius=线粗",
    "spring": "turns=圈数, minor_radius=线粗",
    "arc_tube": "angle=角度, minor_radius=管半径",
    "staircase": "steps=级数, rise=每级高, run=每级深",
    "ladder": "rungs=横档数",
    "fence": "posts=柱子数",
    "brick_wall": "rows=行, cols=列, gap=缝宽, thickness=砖厚",
    "gear": "teeth=齿数",
    "bearing": "balls=滚珠数",
    "nut": "inner_radius",
    "washer": "inner_radius",
    "pulley": "inner_radius",
    "bracket": "thickness",
    "grass_tuft": "blades=草叶数",
    "rock": "subdivisions, width_ratio, height_ratio",
    "cloud": "radius 决定整体大小",
    "tube": "inner_radius=内径",
    "leaf": "radius",
    "text": "text=文字, extrude=挤出",
    "light": "light_type=POINT/SUN/SPOT/AREA, energy=功率, size=面积灯尺寸",
}


def hint_text(max_shapes_per_group=0):
    """拼一段给人/模型看的形状清单。"""
    lines = []
    for group, names in SHAPE_GROUPS.items():
        shown = names if not max_shapes_per_group else names[:max_shapes_per_group]
        parts = []
        for n in shown:
            cn = SHAPES_CN.get(n, "")
            parts.append(f"{n}（{cn}）" if cn else n)
        lines.append(f"{group}：" + " / ".join(parts))
    return "\n".join(lines)
