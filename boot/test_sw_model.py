"""SolidWorks 建模能力的真机测试。

为什么必须真跑：COM 接口的签名和参数顺序很难猜对，
CreateCornerRectangle、FeatureCut4 这类都有坑（项目里记过好几条）。
只测数据归一化没有意义——要确认 SolidWorks 真的把东西建出来了。

跑法（需要 SolidWorks 已安装、能启动）：
    .venv\\Scripts\\python.exe boot/test_sw_model.py
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.config import load_config  # noqa: E402
from bot.senses.solidworks import SolidWorks  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  PASS  " + name)
    else:
        FAIL.append((name, detail))
        print("  FAIL  " + name + "  " + str(detail))


def build(sw, spec, label, timeout=180):
    """建一个零件，等它跑完，返回 job 结果。"""
    jid, note = sw.create_part(spec)
    if not jid:
        return None, note
    print("    已提交（" + str(note) + "），等待…")
    t0 = time.time()
    while time.time() - t0 < timeout:
        job = sw.jobs.get(jid) or {}
        if job.get("status") != "running":
            return job, note
        time.sleep(2)
    return None, "超时 %ds" % timeout


def section(title):
    print("")
    print("=== " + title + " ===")


def main():
    cfg = load_config()
    sw = SolidWorks(cfg)
    if not sw.available():
        print("SolidWorks 不可用：" + sw.status())
        return 1

    print("")
    print(sw.status())
    print("")

    section("1. 基础：带两个圆孔的板")
    job, note = build(sw, {
        "name": "测试_带孔板",
        "features": [
            {"type": "rect", "p1": [0, 0], "p2": [100, 60]},
            {"type": "circle", "center": [20, 30], "radius": 6},
            {"type": "circle", "center": [80, 30], "radius": 6},
        ],
        "thickness": 10,
    }, "带孔板")
    if job is None:
        check("带孔板建出来", False, note)
    else:
        res = job.get("result") or {}
        check("带孔板建出来", bool(res.get("sldprt")),
              res.get("error", "没有 sldprt"))

    section("2. 六边形")
    job, note = build(sw, {
        "name": "测试_六边形",
        "features": [{"type": "polygon", "center": [0, 0],
                      "radius": 30, "sides": 6}],
        "thickness": 8,
    }, "六边形")
    if job is None:
        check("六边形建出来", False, note)
    else:
        res = job.get("result") or {}
        check("六边形建出来", bool(res.get("sldprt")),
              res.get("error", "没有 sldprt"))

    section("3. 腰形槽")
    job, note = build(sw, {
        "name": "测试_腰形槽",
        "features": [{"type": "slot", "p1": [0, 0], "p2": [60, 0],
                      "radius": 10}],
        "thickness": 6,
    }, "腰形槽")
    if job is None:
        check("腰形槽建出来", False, note)
    else:
        res = job.get("result") or {}
        check("腰形槽建出来", bool(res.get("sldprt")),
              res.get("error", "没有 sldprt"))

    section("4. 切除：板上挖一个方槽")
    job, note = build(sw, {
        "name": "测试_切除",
        "features": [{"type": "rect", "p1": [0, 0], "p2": [100, 60]}],
        "thickness": 15,
        "ops": [
            {"op": "cut",
             "features": [{"type": "rect", "p1": [30, 20], "p2": [70, 40]}],
             "depth": 8},
        ],
    }, "切除")
    if job is None:
        check("切除成功", False, note)
    else:
        res = job.get("result") or {}
        applied = res.get("ops_applied", 0)
        failed = res.get("ops_failed") or []
        check("切除成功", applied >= 1,
              "applied=%s failed=%s" % (applied, failed))
        check("基体仍然存在", bool(res.get("sldprt")), res.get("error", ""))

    section("5. V 形槽切除")
    job, note = build(sw, {
        "name": "测试_V槽",
        "features": [{"type": "rect", "p1": [0, 0], "p2": [45, 33]}],
        "thickness": 30,
        "ops": [
            {"op": "cut",
             "features": [{"type": "vslot", "center_x": 30, "width": 18,
                           "depth": 7, "top_y": 33}],
             "depth": 8},
        ],
    }, "V槽")
    if job is None:
        check("V 槽切出来", False, note)
    else:
        res = job.get("result") or {}
        check("V 槽切出来", res.get("ops_applied", 0) >= 1,
              str(res.get("ops_failed")))

    section("6. 圆弧（半圆耳）")
    job, note = build(sw, {
        "name": "测试_半圆耳",
        "features": [{"type": "arc", "center": [0, 0], "radius": 20,
                      "start_angle": 0, "end_angle": 180}],
        "thickness": 10,
    }, "半圆耳")
    if job is None:
        check("半圆耳建出来", False, note)
    else:
        res = job.get("result") or {}
        check("半圆耳建出来", bool(res.get("sldprt")), res.get("error", ""))

    section("7. 台阶（折线侧轮廓）")
    job, note = build(sw, {
        "name": "测试_台阶块",
        "features": [{"type": "polyline",
                      "points": [[0, 0], [45, 0], [45, 20], [22, 20],
                                 [22, 33], [12, 33], [12, 20], [0, 20]]}],
        "thickness": 30,
    }, "台阶块")
    if job is None:
        check("台阶块建出来", False, note)
    else:
        res = job.get("result") or {}
        check("台阶块建出来", bool(res.get("sldprt")), res.get("error", ""))

    section("8. 完整 V 形块（台阶 + V 槽）")
    job, note = build(sw, {
        "name": "测试_V形块完整",
        "features": [{"type": "polyline",
                      "points": [[0, 0], [45, 0], [45, 20], [22, 20],
                                 [22, 33], [12, 33], [12, 20], [0, 20]]}],
        "thickness": 30,
        "ops": [
            {"op": "cut",
             "features": [{"type": "vslot", "center_x": 33, "width": 18,
                           "depth": 7, "top_y": 20}],
             "depth": 8},
        ],
    }, "V形块完整")
    if job is None:
        check("完整 V 形块", False, note)
    else:
        res = job.get("result") or {}
        check("完整 V 形块", bool(res.get("sldprt")), res.get("error", ""))
        check("V 槽也切了", res.get("ops_applied", 0) >= 1,
              str(res.get("ops_failed")))

    section("9. 圆周阵列（法兰盘 6 个螺栓孔）")
    job, note = build(sw, {
        "name": "测试_法兰盘",
        "thickness": 12,
        "features": [
            {"type": "circle", "center": [0, 0], "radius": 60},
            {"type": "circle", "center": [0, 0], "radius": 20},
            {"type": "circular_array", "count": 6, "center": [0, 0],
             "radius": 42, "start_angle": 0,
             "shape": {"type": "circle", "center": [42, 0], "radius": 6}},
        ],
    }, "法兰盘")
    if job is None:
        check("法兰盘建出来", False, note)
    else:
        res = job.get("result") or {}
        check("法兰盘建出来", bool(res.get("sldprt")), res.get("error", ""))
        check("阵列展开成 8 个轮廓", res.get("drawn") == 8,
              "drawn=%s" % res.get("drawn"))

    section("10. 线性阵列")
    job, note = build(sw, {
        "name": "测试_线性阵列",
        "thickness": 10,
        "features": [
            {"type": "rect", "p1": [0, 0], "p2": [120, 40]},
            {"type": "linear_array", "count": 4, "dx": 30, "dy": 0,
             "shape": {"type": "circle", "center": [15, 20], "radius": 5}},
        ],
    }, "线性阵列")
    if job is None:
        check("线性阵列建出来", False, note)
    else:
        res = job.get("result") or {}
        check("线性阵列建出来", bool(res.get("sldprt")), res.get("error", ""))
        check("展开成 5 个轮廓", res.get("drawn") == 5,
              "drawn=%s" % res.get("drawn"))

    section("11. 沉孔")
    job, note = build(sw, {
        "name": "测试_沉孔",
        "thickness": 15,
        "features": [
            {"type": "rect", "p1": [0, 0], "p2": [100, 60]},
            {"type": "cboresink", "center": [25, 30], "diameter": 8,
             "cboresink_diameter": 14, "cboresink_depth": 5},
        ],
    }, "沉孔")
    if job is None:
        check("沉孔建出来", False, note)
    else:
        res = job.get("result") or {}
        check("沉孔建出来", bool(res.get("sldprt")), res.get("error", ""))
        check("沉孔拆成 2 次切除", res.get("ops_applied", 0) >= 2,
              "applied=%s" % res.get("ops_applied"))

    section("12. 圆角矩形")
    job, note = build(sw, {
        "name": "测试_圆角矩形",
        "thickness": 15,
        "features": [{"type": "rrect", "p1": [0, 0], "p2": [60, 40],
                      "radius": 8}],
    }, "圆角矩形")
    if job is None:
        check("圆角矩形建出来", False, note)
    else:
        res = job.get("result") or {}
        check("圆角矩形建出来", bool(res.get("sldprt")), res.get("error", ""))

    total = len(PASS) + len(FAIL)
    print("")
    print("=" * 50)
    print("通过 %d/%d" % (len(PASS), total))
    if FAIL:
        for name, detail in FAIL:
            print("  - " + name + "  " + str(detail))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
