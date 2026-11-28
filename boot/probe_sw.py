"""建模能力体检：逐个试所有功能，列出哪些真的能用。

和 test_sw_model.py 的区别：
那个是回归测试（已经能用的不能被改坏）；
这个是**探底**——把每个能力都跑一遍，明确列出"能用/不能用"，
包括还没实现或者一直失败的，用来决定下一步做什么。

跑法：
    .venv\\Scripts\\python.exe boot/probe_sw.py
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.config import load_config  # noqa: E402
from bot.senses.solidworks import SolidWorks  # noqa: E402

OK, BAD = [], []


def try_build(sw, spec, label, timeout=150):
    """建一次，返回 (成功?, 说明)。"""
    try:
        jid, note = sw.create_part(spec)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:80]}"
    if not jid:
        return False, str(note)[:100]

    t0 = time.time()
    while time.time() - t0 < timeout:
        job = sw.jobs.get(jid) or {}
        if job.get("status") != "running":
            res = job.get("result") or {}
            if res.get("sldprt"):
                detail = ""
                if res.get("ops_failed"):
                    detail = "（附加特征失败：" + str(res["ops_failed"]) + "）"
                return True, detail
            return False, str(res.get("error") or "没有 sldprt")[:90]
        time.sleep(2)
    return False, "超时"


def probe(sw, label, spec, note=""):
    ok, detail = try_build(sw, spec, label)
    mark = "OK  " if ok else "FAIL"
    print(f"  [{mark}] {label:<28} {detail}")
    (OK if ok else BAD).append(label)
    return ok


def main():
    cfg = load_config()
    sw = SolidWorks(cfg)
    if not sw.available():
        print("SolidWorks 不可用：" + sw.status())
        return 1

    print("\n=== 草图图元 ===")
    for label, feat in [
        ("rect 矩形", {"type": "rect", "p1": [0, 0], "p2": [60, 40]}),
        ("circle 圆", {"type": "circle", "center": [0, 0], "radius": 30}),
        ("polygon 正多边形",
         {"type": "polygon", "center": [0, 0], "radius": 30, "sides": 6}),
        ("polyline 折线",
         {"type": "polyline", "points": [[0, 0], [60, 0], [30, 50]]}),
        ("slot 腰形槽",
         {"type": "slot", "p1": [0, 0], "p2": [50, 0], "radius": 8}),
        ("arc 圆弧",
         {"type": "arc", "center": [0, 0], "radius": 25,
          "start_angle": 0, "end_angle": 180}),
        ("rrect 圆角矩形",
         {"type": "rrect", "p1": [0, 0], "p2": [60, 40], "radius": 8}),
    ]:
        probe(sw, label, {
            "op": "建模", "name": "体检_" + label.split()[0],
            "thickness": 10, "features": [feat],
        })

    print("\n=== 阵列 ===")
    probe(sw, "circular_array 圆周阵列", {
        "op": "建模", "name": "体检_圆周阵列", "thickness": 10,
        "features": [
            {"type": "circle", "center": [0, 0], "radius": 50},
            {"type": "circular_array", "count": 6, "center": [0, 0],
             "radius": 35, "start_angle": 0,
             "shape": {"type": "circle", "center": [35, 0], "radius": 5}},
        ],
    })
    probe(sw, "linear_array 线性阵列", {
        "op": "建模", "name": "体检_线性阵列", "thickness": 10,
        "features": [
            {"type": "rect", "p1": [0, 0], "p2": [120, 40]},
            {"type": "linear_array", "count": 4, "dx": 30, "dy": 0,
             "shape": {"type": "circle", "center": [15, 20], "radius": 5}},
        ],
    })
    probe(sw, "grid_array 网格阵列", {
        "op": "建模", "name": "体检_网格阵列", "thickness": 10,
        "features": [
            {"type": "rect", "p1": [0, 0], "p2": [120, 80]},
            {"type": "grid_array", "cols": 3, "rows": 2, "dx": 40, "dy": 40,
             "shape": {"type": "circle", "center": [20, 20], "radius": 5}},
        ],
    })

    print("\n=== 孔 ===")
    probe(sw, "通孔 cut(through)", {
        "op": "建模", "name": "体检_通孔", "thickness": 15,
        "features": [
            {"type": "rect", "p1": [0, 0], "p2": [80, 60]},
            {"type": "circle", "center": [40, 30], "radius": 5},
        ],
    })
    probe(sw, "沉孔 cboresink", {
        "op": "建模", "name": "体检_沉孔", "thickness": 15,
        "features": [
            {"type": "rect", "p1": [0, 0], "p2": [80, 60]},
            {"type": "cboresink", "center": [40, 30], "diameter": 8,
             "cboresink_diameter": 14, "cboresink_depth": 5},
        ],
    })
    probe(sw, "埋头孔 csink", {
        "op": "建模", "name": "体检_埋头孔", "thickness": 15,
        "features": [
            {"type": "rect", "p1": [0, 0], "p2": [80, 60]},
            {"type": "csink", "center": [40, 30], "diameter": 8,
             "csink_diameter": 16, "angle": 90},
        ],
    })

    print("\n=== 加工特征（ops）===")
    base = [{"type": "rect", "p1": [0, 0], "p2": [80, 60]}]
    probe(sw, "cut 矩形切除", {
        "op": "建模", "name": "体检_切除", "thickness": 20,
        "features": base,
        "ops": [{"op": "cut", "depth": 8,
                 "features": [{"type": "rect", "p1": [20, 20], "p2": [60, 40]}]}],
    })
    probe(sw, "cut V形槽 vslot", {
        "op": "建模", "name": "体检_V槽", "thickness": 20,
        "features": base,
        "ops": [{"op": "cut", "depth": 6,
                 "features": [{"type": "vslot", "center_x": 40, "width": 20,
                               "depth": 6, "top_y": 20}]}],
    })
    probe(sw, "fillet 圆角（实体）", {
        "op": "建模", "name": "体检_圆角", "thickness": 20,
        "features": base,
        "ops": [{"op": "fillet", "radius": 5}],
    }, note="走 _fold_fillets 折叠成圆角矩形")
    probe(sw, "chamfer 倒角（实体）", {
        "op": "建模", "name": "体检_倒角", "thickness": 20,
        "features": base,
        "ops": [{"op": "chamfer", "distance": 3}],
    })
    probe(sw, "shell 抽壳", {
        "op": "建模", "name": "体检_抽壳", "thickness": 20,
        "features": base,
        "ops": [{"op": "shell", "thickness": 2}],
    })
    probe(sw, "boss 凸台", {
        "op": "建模", "name": "体检_凸台", "thickness": 20,
        "features": base,
        "ops": [{"op": "boss", "height": 10,
                 "features": [{"type": "circle", "center": [40, 30],
                               "radius": 12}]}],
    })
    probe(sw, "step 台阶", {
        "op": "建模", "name": "体检_台阶", "thickness": 20,
        "features": base,
        "ops": [{"op": "step", "x1": 0, "y1": 0, "x2": 40, "y2": 60,
                 "depth": 8}],
    })

    print("\n" + "=" * 60)
    total = len(OK) + len(BAD)
    print(f"能用 {len(OK)}/{total}")
    if BAD:
        print("失败：")
        for b in BAD:
            print("  - " + b)
    return 0


if __name__ == "__main__":
    sys.exit(main())
