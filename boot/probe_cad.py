"""CAD（DXF）能力探底：逐个图元真跑一遍。

判断标准不是"没报错"，而是**生成的 DXF 里真的有这个图元**。
所以每次建完都重新读回来数一遍实体类型。

跑法：
    .venv\\Scripts\\python.exe boot/probe_cad.py
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.config import load_config  # noqa: E402
from bot.senses.cad import Cad  # noqa: E402

OK, BAD = [], []


def count_entities(path):
    """读回 DXF，统计各类型实体数量。"""
    try:
        import ezdxf
        from collections import Counter

        doc = ezdxf.readfile(str(path))
        msp = doc.modelspace()
        return Counter(e.dxftype() for e in msp)
    except Exception:  # noqa: BLE001
        return {}


def run(cad, label, entities, expect, timeout=120):
    """建一张图，确认产物里真的有期望的实体。"""
    jid, note = cad.create({
        "title": label,
        "units": "mm",
        "entities": entities,
    })
    if not jid:
        print(f"  [FAIL] {label:<22} 提交失败：{str(note)[:70]}")
        BAD.append(label)
        return False

    t0 = time.time()
    dxf = None
    while time.time() - t0 < timeout:
        job = cad.jobs.get(jid) or {}
        if job.get("status") != "running":
            res = job.get("result") or {}
            dxf = res.get("dxf")
            break
        time.sleep(1.5)

    if not dxf or not Path(str(dxf)).is_file():
        print(f"  [FAIL] {label:<22} 没生成 DXF")
        BAD.append(label)
        return False

    counts = count_entities(dxf)
    ok = any(counts.get(k, 0) >= v for k, v in expect.items())
    detail = "" if ok else f"实际={dict(counts)}"
    print(f"  [{'OK  ' if ok else 'FAIL'}] {label:<22} {detail}")
    (OK if ok else BAD).append(label)
    return ok


def main():
    cfg = load_config()
    cad = Cad(cfg)
    if not cad.available():
        print("CAD 不可用：" + cad.status())
        return 1
    print("\n" + cad.status() + "\n")

    print("=== 基础图元 ===")
    run(cad, "line", [{"type": "line", "p1": [0, 0], "p2": [100, 50]}],
        {"LINE": 1})
    run(cad, "circle", [{"type": "circle", "center": [0, 0], "radius": 20}],
        {"CIRCLE": 1})
    run(cad, "arc", [{"type": "arc", "center": [0, 0], "radius": 20,
                      "start": 0, "end": 180}], {"ARC": 1})
    run(cad, "rect", [{"type": "rect", "p1": [0, 0], "p2": [100, 60]}],
        {"LWPOLYLINE": 1})
    run(cad, "text", [{"type": "text", "at": [10, 10], "text": "测试",
                       "height": 6}], {"TEXT": 1})
    run(cad, "polyline", [{"type": "polyline",
                           "points": [[0, 0], [50, 0], [25, 40]],
                           "close": True}], {"LWPOLYLINE": 1})
    run(cad, "dim 线性标注",
        [{"type": "line", "p1": [0, 0], "p2": [100, 0]},
         {"type": "dim", "p1": [0, 0], "p2": [100, 0], "base": [0, -20]}],
        {"DIMENSION": 1})

    print("\n=== 新增图元 ===")
    run(cad, "rrect 圆角矩形",
        [{"type": "rrect", "p1": [0, 0], "p2": [100, 60], "radius": 10}],
        {"LWPOLYLINE": 1})
    run(cad, "polygon 正六边形",
        [{"type": "polygon", "center": [0, 0], "radius": 40, "sides": 6}],
        {"LWPOLYLINE": 1})
    run(cad, "slot 腰形槽",
        [{"type": "slot", "p1": [0, 0], "p2": [60, 0], "radius": 10}],
        {"LWPOLYLINE": 1})
    run(cad, "ellipse 椭圆",
        [{"type": "ellipse", "center": [0, 0], "rx": 40, "ry": 20}],
        {"ELLIPSE": 1})
    run(cad, "hatch 剖面线",
        [{"type": "hatch", "points": [[0, 0], [50, 0], [50, 30], [0, 30]],
          "pattern": "ANSI31", "scale": 1.5}], {"HATCH": 1})
    run(cad, "dim_aligned 对齐标注",
        [{"type": "line", "p1": [0, 0], "p2": [50, 50]},
         {"type": "dim_aligned", "p1": [0, 0], "p2": [50, 50],
          "base": [0, -15]}], {"DIMENSION": 1})
    run(cad, "dim_radius 半径标注",
        [{"type": "circle", "center": [0, 0], "radius": 25},
         {"type": "dim_radius", "center": [0, 0], "radius": 25,
          "angle": 45}], {"DIMENSION": 1})
    run(cad, "spline 样条",
        [{"type": "spline", "points": [[0, 0], [30, 20], [60, 0], [90, 25]]}],
        {"SPLINE": 1})

    print("\n=== 组合图纸 ===")
    run(cad, "带孔的板",
        [{"type": "rrect", "p1": [0, 0], "p2": [120, 80], "radius": 8},
         {"type": "circle", "center": [20, 20], "radius": 5},
         {"type": "circle", "center": [100, 20], "radius": 5},
         {"type": "circle", "center": [20, 60], "radius": 5},
         {"type": "circle", "center": [100, 60], "radius": 5},
         {"type": "text", "at": [40, 35], "text": "底板", "height": 8}],
        {"LWPOLYLINE": 1, "CIRCLE": 4, "TEXT": 1})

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
