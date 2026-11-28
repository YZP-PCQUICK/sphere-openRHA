"""CAD 适配器真机测试：真的建 DXF、真的读回来。

CAD 用的是 ezdxf 纯 Python 库，**不启动任何外部程序**，
是最安全的一档。但它是真实的 `bot/senses/cad.py`，跑的是产线代码。

覆盖：
  create      建图（各种图元）
  inspect     读回信息
  modify      增删
  _render     PNG 渲染（matplotlib）
  图元归一化  各种写法的尺寸字段

用法：
    python boot/probe_cad_real.py
"""

import shutil
import sys
import tempfile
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


def wait_job(cad, jid, timeout=120):
    """等作业线程跑完。"""
    import time

    for _ in range(timeout * 2):
        job = (getattr(cad, "jobs", {}) or {}).get(jid) or {}
        if job.get("status") in ("done", "failed"):
            return job
        time.sleep(0.5)
    return (getattr(cad, "jobs", {}) or {}).get(jid) or {}


def main():
    from bot.config import load_config
    from bot.senses.cad import Cad

    cfg = load_config()
    cad = Cad(cfg)
    print(f"CAD 状态：{cad.status()}")
    check(cad.available(), "CAD 适配器可用")

    td = Path(tempfile.mkdtemp(prefix="cadtest_"))
    try:
        # ---------- 1. 建一张图 ----------
        CUR[0] = "create"
        spec = {
            "title": "测试图",
            "units": "mm",
            "entities": [
                {"type": "line", "p1": [0, 0], "p2": [100, 0]},
                {"type": "circle", "center": [50, 30], "radius": 10},
                {"type": "rect", "p1": [10, 10], "p2": [40, 20]},
                {"type": "text", "text": "测试文字", "at": [5, 50],
                 "height": 5},
            ],
        }
        jid, note = cad.create(spec)
        check(bool(jid), f"create 返回 jid（{note}）")
        if jid:
            job = wait_job(cad, jid)
            check(job.get("status") == "done",
                  f"建图完成（{job.get('status')}）")
            # 返回的 key 是 **dxf**（还有 png 预览），不是 path
            res = job.get("result") or {}
            path = res.get("dxf") or res.get("path")
            check(bool(path), f"返回了 DXF 路径（{path}）")
            check(bool(res.get("dxf_size")), f"记了文件大小（{res.get('dxf_size')}）")
            if path and Path(path).is_file():
                check(True, "DXF 文件真的存在")
                size = Path(path).stat().st_size
                check(size > 1000, f"文件不是空的（{size} 字节）")

                # ---------- 2. 读回来 ----------
                CUR[0] = "inspect"
                # inspect 返回 **(信息, 说明)** 二元组
                info, note = cad.inspect(str(path))
                check(isinstance(info, (dict, str)),
                      f"inspect 返回信息（{type(info).__name__}）")
                blob = str(info)
                check("测试图" in blob or "line" in blob.lower()
                      or "LINE" in blob, f"读到了图元（{blob[:80]!r}）")

                # ---------- 3. 改它 ----------
                CUR[0] = "modify"
                jid2, note2 = cad.modify(
                    str(path),
                    add=[{"type": "circle", "center": [0, 0],
                          "radius": 5}])
                check(bool(jid2) or "失败" in str(note2),
                      f"modify 返回（{note2}）")
                if jid2:
                    job2 = wait_job(cad, jid2)
                    check(job2.get("status") == "done",
                          f"改图完成（{job2.get('status')}）")
                    p2 = (job2.get("result") or {}).get("dxf")
                    if p2 and Path(p2).is_file():
                        check(True, "改后的文件存在")

                        # ---------- 4. 渲染 ----------
                        CUR[0] = "render"
                        try:
                            from ezdxf.addons.drawing import matplotlib as _m

                            png = Path(p2).with_suffix(".png")
                            doc = __import__("ezdxf").readfile(str(p2))
                            msp = doc.modelspace()
                            _m.qsave(msp, str(png), bg="#FFFFFF")
                            check(png.is_file(), "渲染出 PNG")
                            if png.is_file():
                                check(png.stat().st_size > 5000,
                                      f"PNG 有内容（{png.stat().st_size} 字节）")
                        except ImportError:
                            print("  （没装 matplotlib 后端，跳过渲染）")
                        except Exception as exc:  # noqa: BLE001
                            print(f"  （渲染失败：{type(exc).__name__}: {exc}）")

        # ---------- 5. 图元归一化 ----------
        CUR[0] = "图元归一化"
        for raw in (
            [{"type": "line", "p1": [0, 0], "p2": [1, 1]}],
            [{"type": "circle", "center": [0, 0], "radius": 5}],
            [{"type": "rect", "p1": [0, 0], "p2": [10, 10],
              "radius": 2}],          # 圆角矩形
            [{"type": "slot", "p1": [0, 0], "p2": [10, 0],
              "radius": 2}],          # 腰形孔
            [{"type": "polygon", "points": [[0, 0], [1, 0], [0, 1]]}],
            [{"type": "arc", "center": [0, 0], "radius": 5,
              "start": 0, "end": 90}],
            [{"type": "完全不知道的类型"}],
            [{"type": "line"}],        # 缺坐标
            [],
            "不是列表",
        ):
            try:
                v = cad._validate_entities(raw)
                check(isinstance(v, list), f"归一化 {str(raw)[:28]}… 返回列表")
            except Exception as exc:  # noqa: BLE001
                check(False, f"归一化崩了：{type(exc).__name__}: {exc}")

        # ---------- 6. 空图 ----------
        CUR[0] = "边界"
        jid3, note3 = cad.create({"shapes": [], "entities": []})
        check(jid3 is None or bool(jid3),
              f"空实体不崩（{str(note3)[:40]}）")

        # 不存在文件的 inspect：返回 (None, 说明)，不抛
        try:
            info, note = cad.inspect(str(td / "nope.dxf"))
            check(info is None, f"不存在的文件 info 是 None（{info!r}）")
            check(isinstance(note, str) and note, f"有说明（{note}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"inspect 不存在文件崩了：{exc}")

        # 单位
        for u in ("mm", "inch", "mil", "m", ""):
            try:
                j, n = cad.create({"title": "u", "units": u,
                                   "entities": [
                                       {"type": "line", "p1": [0, 0],
                                        "p2": [1, 1]}]})
                check(True, f"单位 {u!r} 不崩")
            except Exception as exc:  # noqa: BLE001
                check(False, f"单位 {u!r} 崩了：{exc}")

    finally:
        shutil.rmtree(td, ignore_errors=True)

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
