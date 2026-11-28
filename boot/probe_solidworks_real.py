"""SolidWorks 真机测试：真开 SW、真建零件、真存盘。

**这是最重的一个适配器（1325 行），也是最容易崩的**——
SolidWorks 的 COM 自动化有一堆坑（见 solidworks.py 的"踩坑记录"）。
之前全是靠人眼盯着试，没有自动回归。

分两层：
  1. **纯逻辑**（_norm_features / _norm_ops / _split_counterbores /
     _fold_fillets）—— 已在 probe_unit_solidworks 里覆盖；
  2. **真建模**（create_part）—— 真启动 SolidWorks，建块/圆柱/带孔件。

SolidWorks 启动要 30~90 秒，第一次很慢。跑完会留下 SLDWORKS.exe
进程（COM 常驻），这是正常的。

用法：
    python boot/probe_solidworks_real.py
    python boot/probe_solidworks_real.py --quick   # 只建一个最简单的
"""

import shutil
import sys
import tempfile
import time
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


def wait_job(sw, jid, timeout=300):
    for _ in range(timeout * 2):
        job = (getattr(sw, "jobs", {}) or {}).get(jid) or {}
        if job.get("status") in ("done", "failed"):
            return job
        time.sleep(0.5)
    return (getattr(sw, "jobs", {}) or {}).get(jid) or {}


def run_case(sw, label, spec, expect_ok=True):
    """建一个零件，检查结果。"""
    t0 = time.time()
    try:
        jid, note = sw.create_part(spec)
    except Exception as exc:  # noqa: BLE001
        check(False, f"{label} 提交崩了：{type(exc).__name__}: {exc}")
        return None
    if not jid:
        check(False, f"{label} 没返回 jid（{note}）")
        return None
    job = wait_job(sw, jid)
    dt = time.time() - t0
    res = job.get("result") or {}
    ok = job.get("status") == "done"
    print(f"  {label}：{dt:.0f}s {job.get('status')} "
          f"{str(res.get('error') or res.get('path') or '')[:80]}")
    if expect_ok:
        check(ok, f"{label} 建模成功"
              + ("" if ok else " 错误：" + str(res.get("error") or "?")[:150]))
    return job


def main():
    from bot.config import load_config
    from bot.senses.solidworks import SolidWorks

    cfg = load_config()
    sw = SolidWorks(cfg)
    print(f"SolidWorks 状态：{sw.status()}")
    if not sw.available():
        print("❌ SolidWorks 不可用，跳过")
        return 1

    quick = "--quick" in sys.argv

    # ---------- 1. 最简单：一个方块 ----------
    CUR[0] = "方块"
    job = run_case(sw, "方块 100×60×20", {
        "name": "测试方块",
        "profile": "rect",
        "width": 100, "height": 60,
        "thickness": 20,
    })
    if job and job.get("status") == "done":
        res = job.get("result") or {}
        # 产物 key 是 **sldprt / stl / shot**，不是泛称的 path
        part = res.get("sldprt") or res.get("path")
        check(bool(part), f"返回了 SLDPRT 路径（{part}）")
        if part:
            check(Path(part).is_file(), f"零件文件真的存在")
            check(Path(part).stat().st_size > 10000,
                  f"文件不是空的（{Path(part).stat().st_size} 字节）")
        stl = res.get("stl")
        if stl:
            check(Path(stl).is_file(), f"STL 也导出了（{Path(stl).name}）")
        check(bool(res.get("extruded")), "拉伸成功")
        info = res.get("info") or {}
        if info.get("volume_m3") is not None:
            check(info["volume_m3"] > 0,
                  f"算出了体积（{info['volume_m3']:.2e} m³）")
        shot = res.get("shot")
        if shot:
            check(Path(shot).is_file(), "出了预览截图")

    if quick:
        print("\n（--quick 模式，只跑一个）")
        return report()

    # ---------- 2. 圆柱 ----------
    CUR[0] = "圆柱"
    run_case(sw, "圆柱 r=30 h=50", {
        "name": "测试圆柱",
        "profile": "circle",
        "radius": 30,
        "thickness": 50,
    })

    # ---------- 3. 带孔的板（多轮廓） ----------
    CUR[0] = "带孔板"
    run_case(sw, "板 120×80 带两孔", {
        "name": "测试带孔板",
        "thickness": 10,
        "features": [
            {"type": "rect", "p1": [0, 0], "p2": [120, 80]},
            {"type": "circle", "center": [30, 40], "radius": 8},
            {"type": "circle", "center": [90, 40], "radius": 8},
        ],
    })

    # ---------- 4. 圆角矩形（fillets 折进轮廓） ----------
    CUR[0] = "圆角板"
    run_case(sw, "圆角板 100×60 r=8", {
        "name": "测试圆角板",
        "thickness": 12,
        "features": [
            {"type": "rect", "p1": [0, 0], "p2": [100, 60]},
        ],
        "ops": [{"type": "fillet", "radius": 8}],
    })

    # ---------- 5. inspect / convert / modify ----------
    # 用第 1 步建出的零件做后续操作，验证"建完还能读、能转、能改"。
    CUR[0] = "inspect"
    part = None
    if job and job.get("status") == "done":
        part = (job.get("result") or {}).get("sldprt")
    if part and Path(part).is_file():
        try:
            info, note = sw.inspect(part)
            check(isinstance(info, dict), f"inspect 返回 dict（{note}）")
            if isinstance(info, dict):
                check(bool(info), "info 非空")
                check("volume_m3" in info or "mass_kg" in info
                      or "title" in info,
                      f"有实质内容（{list(info)[:5]}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"inspect 崩了：{type(exc).__name__}: {exc}")

        # convert 导出 STEP
        CUR[0] = "convert"
        try:
            jid, note = sw.convert(part, "step")
            check(bool(jid), f"convert 返回 jid（{note}）")
            if jid:
                cj = wait_job(sw, jid, timeout=300)
                cr = cj.get("result") or {}
                ok = cj.get("status") == "done"
                check(ok, f"导出 STEP 成功（{cj.get('status')}）"
                      + ("" if ok else " 错误：" + str(
                          cr.get("error") or "?")[:120]))
                if ok:
                    # 产物字段名是 **export**
                    out = (cr.get("export") or cr.get("step")
                           or cr.get("path"))
                    check(bool(out), f"返回了 STEP 路径（{out}）")
                    if out and Path(out).is_file():
                        check(Path(out).stat().st_size > 1000,
                              f"STEP 有内容（{Path(out).stat().st_size} 字节）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"convert 崩了：{type(exc).__name__}: {exc}")

        # modify：改厚度
        CUR[0] = "modify"
        try:
            jid, note = sw.modify(part, {"thickness": 35})
            check(jid is not None or "失败" in str(note),
                  f"modify 返回（{str(note)[:40]}）")
            if jid:
                mj = wait_job(sw, jid, timeout=300)
                check(mj.get("status") in ("done", "failed"),
                      f"改完（{mj.get('status')}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"modify 崩了：{type(exc).__name__}: {exc}")
    else:
        print("  （没有可用的零件文件，跳过 inspect/convert/modify）")

    # ---------- 6. 错误输入不该崩 ----------
    CUR[0] = "错误输入"
    try:
        info, note = sw.inspect(str(Path(tempfile.gettempdir()) / "nope.sldprt"))
        check(info is None and isinstance(note, str),
              f"inspect 不存在的文件返回 (None, 说明)（{note}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"inspect 不存在文件崩了：{exc}")

    try:
        jid, note = sw.convert("不存在的.step", "step")
        check(jid is None, f"convert 不存在的文件返回 None（{note}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"convert 不存在文件崩了：{exc}")

    try:
        jid, note = sw.convert(part or __file__, "不支持的格式")
        check(jid is None, f"convert 不支持格式返回 None（{note}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"convert 不支持格式崩了：{exc}")

    for spec in (
        {"name": "缺尺寸"},
        {"name": "宽高为0", "profile": "rect", "width": 0, "height": 0,
         "thickness": 10},
        {"name": "超大", "profile": "rect", "width": 99999, "height": 10,
         "thickness": 10},
        {"name": "空 features", "features": []},
    ):
        try:
            jid, note = sw.create_part(spec)
            check(True, f"{spec.get('name')} 不崩（{str(note)[:30]}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"{spec.get('name')} 崩了：{type(exc).__name__}: {exc}")

    return report()


def report():
    print("\n" + "=" * 60)
    print(f"通过 {PASS[0]}，失败 {len(FAIL)}")
    if FAIL:
        print("\n失败明细：")
        for f in FAIL[:20]:
            print("  " + f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
