"""Blender 能力探底：逐个功能真跑一遍。

和 SolidWorks 那套一样的原则：
**"建出东西"不等于"功能正确"**。每个用例都要确认真实产物（PNG）存在，
而且不能只看进程退出码。

跑法：
    .venv\\Scripts\\python.exe boot/probe_blender.py
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.config import load_config  # noqa: E402
from bot.senses.blender import Blender  # noqa: E402

OK, BAD = [], []


def run(b, spec, label, timeout=180):
    jid, note = b.create(spec)
    if not jid:
        print(f"  [FAIL] {label:<26} 提交失败：{str(note)[:80]}")
        BAD.append(label)
        return False
    t0 = time.time()
    while time.time() - t0 < timeout:
        job = b.jobs.get(jid) or {}
        if job.get("status") != "running":
            res = job.get("result") or {}
            # 结果字段叫 render，不是 png；确认文件真的存在，别只看字段
            png = res.get("render") or res.get("png") or ""
            ok = bool(png) and Path(str(png)).is_file()
            mark = "OK  " if ok else "FAIL"
            detail = "" if ok else str(res.get("error") or "没有 render.png")[:70]
            print(f"  [{mark}] {label:<26} {detail}")
            (OK if ok else BAD).append(label)
            return ok
        time.sleep(2)
    print(f"  [FAIL] {label:<26} 超时")
    BAD.append(label)
    return False


def main():
    cfg = load_config()
    b = Blender(cfg)
    if not b.available():
        print("Blender 不可用：" + b.status())
        return 1
    print("\n" + b.status() + "\n")

    print("=== 基础几何体 ===")
    for kind in ("cube", "sphere", "cylinder", "cone", "torus", "plane", "monkey"):
        run(b, {"title": f"t_{kind}", "shapes": [{"type": kind, "size": 2}]}, kind)

    print("\n=== 新增几何体 ===")
    run(b, {"title": "t_circle",
            "shapes": [{"type": "circle", "radius": 1.5}]}, "circle 圆盘")
    run(b, {"title": "t_tube",
            "shapes": [{"type": "tube", "radius": 1.5,
                        "inner_radius": 0.9, "depth": 2}]}, "tube 空心管")
    run(b, {"title": "t_wedge",
            "shapes": [{"type": "wedge", "width": 2, "height": 2,
                        "depth": 2}]}, "wedge 楔形")
    run(b, {"title": "t_text",
            "shapes": [{"type": "text", "text": "Hi", "size": 1.5}]},
        "text 文字")

    print("\n=== 独立尺寸 ===")
    run(b, {"title": "t_dims",
            "shapes": [{"type": "cube", "width": 3, "height": 1,
                        "depth": 0.5}]}, "cube 三向尺寸")

    print("\n=== 修改器 ===")
    for mod, shape in [
        ("subdivision", {"type": "cube", "size": 2}),
        ("bevel", {"type": "cube", "size": 2}),
        ("solidify", {"type": "plane", "size": 3}),
        ("array", {"type": "cube", "size": 1}),
        ("wireframe", {"type": "sphere", "size": 2}),
    ]:
        sh = dict(shape)
        sh["modifiers"] = [{"type": mod}]
        run(b, {"title": f"t_m_{mod}", "shapes": [sh]}, f"修改器 {mod}")

    print("\n=== 布尔运算 ===")
    run(b, {
        "title": "t_bool_diff",
        "shapes": [
            {"type": "cube", "size": 2, "location": [0, 0, 0]},
            {"type": "sphere", "size": 2, "location": [1, 0, 0]},
        ],
        "booleans": [{"op": "difference", "from": 0, "to": 1}],
    }, "布尔相减")
    run(b, {
        "title": "t_bool_union",
        "shapes": [
            {"type": "cube", "size": 2, "location": [0, 0, 0]},
            {"type": "sphere", "size": 2, "location": [1.2, 0, 0]},
        ],
        "booleans": [{"op": "union", "from": 0, "to": 1}],
    }, "布尔合并")

    print("\n=== 多物体场景 ===")
    run(b, {
        "title": "t_scene",
        "shapes": [
            {"type": "cube", "size": 1, "location": [-2, 0, 0.5],
             "color": [0.9, 0.3, 0.3]},
            {"type": "sphere", "size": 1.2, "location": [0, 0, 0.6],
             "color": [0.3, 0.7, 0.9]},
            {"type": "cylinder", "size": 1, "location": [2, 0, 0.5],
             "color": [0.4, 0.9, 0.4]},
        ],
    }, "三物体场景")

    print("\n" + "=" * 60)
    total = len(OK) + len(BAD)
    print(f"能用 {len(OK)}/{total}")
    if BAD:
        print("失败：")
        for x in BAD:
            print("  - " + x)
    return 0


if __name__ == "__main__":
    sys.exit(main())
