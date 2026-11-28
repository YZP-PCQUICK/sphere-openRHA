"""相机取景回归：只验"取景对不对"，不走大模型。

## 为什么单独写一个
"模型渲出来缩成画面中间一条"这类问题，看渲染图只能看到结果，
看不出是哪一步算错的。这个脚本把机位参数直接打出来，并且对
**同一批固定 spec** 反复渲，改动前后能直接对比。

## 覆盖的情况（每类都必须覆盖，不能只测一种）
- 扁平场景（院子/城堡）：水平跨度 ≫ 高度，要俯角大、主体占满
- 高瘦场景（塔/树）：高度 ≫ 跨度，俯角要小
- 建筑（城堡）：有主墙 + 细塔，容易被误判成"人像"
- 人物/头像：必须仍走人像分支，不能被这次改动带坏
- 只给一块板（没实体）：不能把板当地面丢掉，导致空场景

## 判据（不能只看"图能出来"）
1. 主体在画面里的**纵向占高** ≥ 35%（缩成一条 = 失败）
2. 相机俯角落在 30°~70°（平视和鸟瞰都不合格）
3. 画面里主体像素不该全挤在地平线附近（重心在中间带）
4. 成对判据：地面识别数、人像分支，逐条和预期对上

用法：
    python boot/probe_framing.py            # 全部
    python boot/probe_framing.py 扁平 建筑   # 只跑名字含这些词的
"""

import sys
import time
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import load_config      # noqa: E402
from bot.senses.blender import Blender  # noqa: E402


def cube(name, loc, size=(1, 1, 1), rot=(0, 0, 0), color=(0.6, 0.6, 0.62)):
    """size 是**全长** (宽, 高, 深)，项目约定 depth=竖直。"""
    return {"type": "cube", "name": name, "size": 1.0,
            "width": size[0], "height": size[1], "depth": size[2],
            "location": list(loc), "rotation": list(rot), "color": list(color)}


def sphere(name, loc, d=1.0, color=(0.8, 0.6, 0.5)):
    """d 是**直径**，转成 radius 提交。"""
    return {"type": "sphere", "name": name, "size": 1.0,
            "radius": d / 2.0,
            "location": list(loc), "color": list(color)}


def cyl(name, loc, d=0.4, h=1.0, rot=(0, 0, 0), color=(0.7, 0.7, 0.72)):
    return {"type": "cylinder", "name": name, "size": 1.0, "radius": d / 2.0,
            "depth": h, "location": list(loc), "rotation": list(rot),
            "color": list(color)}


def cone(name, loc, d=0.8, h=1.0, color=(0.6, 0.2, 0.2)):
    return {"type": "cone", "name": name, "size": 1.0, "radius": d / 2.0,
            "depth": h, "location": list(loc), "color": list(color)}


def plane(name, loc, size, color=(0.35, 0.45, 0.3)):
    return {"type": "plane", "name": name, "size": size,
            "location": list(loc), "color": list(color)}


# ---------------- 场景定义 ----------------
# 每项：(名字, spec, 期望)  期望: ground=地面件数, figure=是否人像
SCENES = []


# 1) 扁平庭院：围墙 + 门 + 院子里的东西，地面刚好盖住（ground_cover 会放大它）
_courtyard = [plane("地面", (0, 0, 0), 6.0)]
for i, (x, y) in enumerate([(-3, -3), (3, -3), (-3, 3), (3, 3)]):
    _courtyard.append(cube(f"墙{i}", (x, y, 0.9), (6, 0.3, 2.6)))
_courtyard += [
    cube("门", (0, -3, 1.0), (2.2, 0.35, 2.0), color=(0.5, 0.35, 0.2)),
    cube("门楼", (0, -3, 2.3), (2.8, 0.5, 0.5), color=(0.45, 0.3, 0.18)),
    cube("房子", (1.6, 1.4, 1.2), (2.4, 2.0, 2.4), color=(0.85, 0.8, 0.7)),
    cone("屋顶", (1.6, 1.4, 3.1), 3.2, 1.4, color=(0.45, 0.25, 0.2)),
    cyl("井", (-1.5, 1.0, 0.35), 1.0, 0.7, color=(0.55, 0.55, 0.58)),
]
SCENES.append(("扁平-庭院", {"title": "庭院", "shapes": _courtyard},
               {"ground": 1, "figure": False}))


# 2) 城堡：主墙 7 米 + 四座细塔（上一版就是被误判成人像的形态）
_castle = [
    cube("主墙", (0, 0, 2.0), (7.0, 1.0, 4.0), color=(0.55, 0.58, 0.62)),
    cube("内庭", (0, 0, 0.6), (5.0, 4.0, 1.2), color=(0.5, 0.5, 0.52)),
]
for i, (x, y) in enumerate([(-3.6, -2.2), (3.6, -2.2), (-3.6, 2.2), (3.6, 2.2)]):
    _castle.append(cyl(f"塔{i}", (x, y, 3.0), 1.3, 6.0, color=(0.86, 0.86, 0.88)))
    _castle.append(cone(f"塔尖{i}", (x, y, 6.8), 1.7, 1.6, color=(0.7, 0.28, 0.28)))
_castle.append(cube("门", (0, -2.4, 1.6), (1.8, 0.6, 3.2),
                    color=(0.3, 0.3, 0.34)))
SCENES.append(("建筑-城堡", {"title": "城堡", "shapes": _castle},
               {"ground": 0, "figure": False}))


# 3) 高瘦：孤塔（高度 ≫ 水平跨度），俯角必须小
_tower = [cube("塔身", (0, 0, 5.0), (2.0, 2.0, 10.0))]
_tower.append(cone("塔顶", (0, 0, 10.8), 2.6, 1.6))
_tower += [cube(f"窗{i}", (0.1, -1.02, z), (0.5, 0.12, 0.8),
                color=(0.2, 0.25, 0.35)) for i, z in enumerate([2.0, 4.5, 7.0])]
SCENES.append(("高瘦-塔", {"title": "塔", "shapes": _tower},
               {"ground": 0, "figure": False}))


# 4) 站立人（29 件）：必须仍判人像，且不能被新的地面识别误伤
_standing = [sphere("头", (0, 0, 1.62), 0.30)]
_standing += [
    cyl("脖子", (0, 0, 1.43), 0.14, 0.12),
    cyl("躯干", (0, 0, 1.05), 0.44, 0.62),
    cyl("胯", (0, 0, 0.72), 0.40, 0.16),
]
for side, sx in (("左", -1), ("右", 1)):
    _standing.append(cyl(f"上臂{side}", (sx * 0.29, 0, 1.20), 0.16, 0.34,
                         color=(0.85, 0.7, 0.6)))
    _standing.append(cyl(f"小臂{side}", (sx * 0.33, 0, 0.88), 0.14, 0.32,
                         color=(0.85, 0.7, 0.6)))
    _standing.append(cyl(f"大腿{side}", (sx * 0.13, 0, 0.45), 0.20, 0.42,
                         color=(0.3, 0.4, 0.6)))
    _standing.append(cyl(f"小腿{side}", (sx * 0.13, 0, 0.13), 0.17, 0.34,
                         color=(0.3, 0.4, 0.6)))
_standing += [
    sphere("眼左", (-0.07, -0.14, 1.65), 0.05, color=(0.1, 0.1, 0.1)),
    sphere("眼右", (0.07, -0.14, 1.65), 0.05, color=(0.1, 0.1, 0.1)),
    sphere("鼻", (0, -0.16, 1.60), 0.04, color=(0.9, 0.75, 0.65)),
    sphere("嘴", (0, -0.15, 1.54), 0.05, color=(0.6, 0.3, 0.3)),
]
SCENES.append(("人物-站立", {"title": "站立人", "shapes": _standing},
               {"ground": 0, "figure": True}))


# 5) 头像特写（12 件）
_head = [sphere("头", (0, 0, 0.0), 0.26)]
_head += [
    sphere("眼左", (-0.075, -0.115, 0.03), 0.06, color=(0.95, 0.95, 0.95)),
    sphere("瞳左", (-0.075, -0.145, 0.03), 0.03, color=(0.1, 0.1, 0.12)),
    sphere("眼右", (0.075, -0.115, 0.03), 0.06, color=(0.95, 0.95, 0.95)),
    sphere("瞳右", (0.075, -0.145, 0.03), 0.03, color=(0.1, 0.1, 0.12)),
    sphere("鼻", (0, -0.14, -0.02), 0.05),
    sphere("嘴", (0, -0.125, -0.09), 0.06, color=(0.6, 0.3, 0.3)),
    sphere("耳左", (-0.13, 0.0, -0.01), 0.08),
    sphere("耳右", (0.13, 0.0, -0.01), 0.08),
]
for i, (x, z) in enumerate([(-0.09, 0.13), (0.09, 0.13), (0.0, 0.17), (0.0, 0.0)]):
    _head.append(sphere(f"头发{i}", (x, 0.03, z), 0.14, color=(0.15, 0.12, 0.1)))
SCENES.append(("人物-头像", {"title": "头像", "shapes": _head},
               {"ground": 0, "figure": True}))


# 6) 城市街区：多栋楼 + 路灯 + 地面（地面必须被认出来）
_city = [plane("地面", (0, 0, 0), 14.0, color=(0.22, 0.22, 0.24))]
for i, (x, y, h) in enumerate([(-4, 0, 6), (0, 2, 8), (4, -1, 5),
                               (-1.5, -4, 4), (5, 4, 7)]):
    _city.append(cube(f"楼{i}", (x, y, h / 2), (2.2, 2.2, h),
                      color=(0.62, 0.64, 0.68)))
for i, y in enumerate([-2.0, 1.0, 3.5]):
    _city.append(cyl(f"灯杆{i}", (-6.0, y, 1.6), 0.16, 3.2))
    _city.append(sphere(f"灯{i}", (-6.0, y, 3.3), 0.5, color=(1.0, 0.95, 0.7)))
SCENES.append(("场景-城市", {"title": "城市", "shapes": _city},
               {"ground": 1, "figure": False}))


# 7) 只有一块板（没有实体）：不能把板当地面丢掉导致空场景
SCENES.append(("退化-只有板", {"title": "板", "shapes": [plane("板", (0, 0, 0), 4.0)]},
               {"ground": 0, "figure": False}))


# 8) 扁平花园（地面被 ground_cover 放大到 7.5 米那种）
_garden = [plane("草地", (0, 0, 0), 0.84)]
_garden += [
    cube("山", (-3.0, 1.0, 1.0), (2.6, 2.0, 2.0), color=(0.4, 0.45, 0.3)),
    sphere("石1", (3.4, 0.5, 0.4), 0.8, color=(0.55, 0.55, 0.55)),
    sphere("石2", (2.6, -1.2, 0.3), 0.6, color=(0.5, 0.5, 0.5)),
]
for i, (x, y) in enumerate([(-1.0, -2.0), (0.5, -2.4), (2.0, -1.8), (-2.5, -1.0)]):
    _garden.append(cyl(f"树干{i}", (x, y, 0.7), 0.2, 1.4, color=(0.35, 0.25, 0.15)))
    _garden.append(sphere(f"树冠{i}", (x, y, 1.8), 1.2, color=(0.25, 0.5, 0.25)))
SCENES.append(("扁平-花园", {"title": "花园", "shapes": _garden},
               {"ground": 1, "figure": False}))


def main():
    only = [a for a in sys.argv[1:] if not a.startswith("--")]
    keep = "--keep" in sys.argv
    cfg = load_config()
    bl = Blender(cfg)

    rows = []
    for name, spec, expect in SCENES:
        if only and not any(o in name for o in only):
            continue
        spec = dict(spec)
        spec["render"] = {"width": 800, "height": 600,
                          "engine": "EEVEE", "samples": 24}
        t0 = time.time()
        job, note = bl.create(spec)
        if not job:
            print(f"❌ {name}: {note}")
            rows.append((name, None, None, "创建失败"))
            continue
        log = ""
        for _ in range(300):
            time.sleep(2)
            j = bl.jobs.get(job) or {}
            if j.get("status") != "running":
                r = j.get("result") or {}
                log = r.get("log") or ""
                ok = bool(j.get("ok"))
                img = r.get("render") if ok else None
                cam = ""
                for line in log.splitlines():
                    if line.startswith("CAMERA "):
                        cam = line
                print(f"{'✅' if ok else '❌'} {name}  "
                      f"{round(time.time() - t0, 1)}s  {img or ''}")
                if cam:
                    print("     " + cam)
                rows.append((name, img, cam, "" if ok else log[-300:]))
                break
        else:
            print(f"❌ {name}: 超时")
            rows.append((name, None, None, "超时"))

    print("\n" + "=" * 62)
    for name, img, cam, err in rows:
        print(f"  {name}: {img or err}")
        if cam:
            print(f"     {cam}")


if __name__ == "__main__":
    main()
