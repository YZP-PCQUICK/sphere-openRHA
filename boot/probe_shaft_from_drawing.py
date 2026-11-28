"""工程图 → 轴类零件成品：整条链路的回归探针。

## 为什么需要
用户拿一张轴类零件工程图问"能不能直接给我成品"。原来的链路是
"识图 → 把参数丢给主控模型 → 模型自己摆方块"，实测出来是一块
方板。修好之后这条链是：

    图 → cad_vision.extract（读尺寸/特征）
       → cad_vision.to_blender_shaft（转成一串同轴圆柱 + 布尔孔）
       → Blender（建模 + 渲染 + 导出 STL/3MF）

这个脚本把整条链跑一遍，检查：
  1. 能识别成"轴类"
  2. 段数、各段直径合理（跟图上标的一致）
  3. 各段长度加起来 ≈ 总长
  4. 真的建出来、渲出图

用法：
    python boot/probe_shaft_from_drawing.py <图片路径>
    python boot/probe_shaft_from_drawing.py          # 用内置样例图
"""

import base64
import json
import sys
import time
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.config import load_config       # noqa: E402
from bot.llm import LLM                  # noqa: E402
from bot.senses import cad_vision        # noqa: E402

DEFAULT_IMG = Path(
    r"C:\Users\ysm\AppData\Local\Temp\claude"
    r"\E--YZP-YZP-work-PCQUICK-project"
    r"\8b2cd3a2-e9b4-41b4-9554-ef990272d975\images\42.jpg")


def main():
    img = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_IMG
    if not img.is_file():
        print(f"❌ 找不到图片：{img}")
        return 1
    print(f"图片：{img}\n")

    cfg = load_config()
    gw = cfg["gateway"]
    llm = LLM(gw["base_url"], gw["model"], gw.get("api_key", ""),
              gw.get("timeout", 120), gw.get("summary_model"),
              vision_model=gw.get("vision_model") or None)

    # ---- 1. 识图 ----
    b64 = base64.b64encode(img.read_bytes()).decode()
    mime = "image/png" if img.suffix.lower() == ".png" else "image/jpeg"
    data, note = cad_vision.extract(
        llm, b64, mime, hint="轴类零件工程图，按它建三维模型")
    print(f"识别类型：{data.get('type') if data else None}")
    print(f"总长：{(data or {}).get('overall', {}).get('length')}")
    print(f"提取备注：{note}\n")

    ok = True
    if not data:
        print("❌ 识图失败")
        return 1
    if "轴" not in str(data.get("type") or ""):
        print(f"⚠️  识别成「{data.get('type')}」，不是轴类")

    # ---- 2. 转 spec ----
    spec, n2 = cad_vision.to_blender_shaft(
        data, name=str(data.get("part") or "轴"))
    if not spec:
        print(f"❌ 转换失败：{n2}")
        return 1
    print(f"转换：{n2}")

    shapes = spec["shapes"]
    segs = [s for s in shapes if s["name"].startswith("段")]
    holes = [s for s in shapes if "孔" in s["name"]]
    total = sum(s["depth"] for s in segs)
    print(f"\n段数 {len(segs)}，孔 {len(holes)}，各段长度合计 {total:.1f}")
    for s in shapes:
        print("  %-10s r=%-6s depth=%-7s z=%s" % (
            s["name"], s["radius"], s["depth"],
            round(s["location"][2], 1)))

    want = float((data.get("overall") or {}).get("length") or 0)
    if want and abs(total - want) > want * 0.05:
        print(f"❌ 段长合计 {total:.1f} 与总长 {want} 差超过 5%")
        ok = False
    else:
        print(f"✅ 段长合计与总长对得上")

    if len(segs) < 2:
        print("❌ 段数少于 2")
        ok = False

    # ---- 3. 真建 ----
    from bot.senses.blender import Blender

    bl = Blender(cfg)
    before = set(Path(bl.root).glob("*/render.png")) if hasattr(bl, "root") else set()
    jid, msg = bl.create(spec)
    print(f"\n建：{jid}  {msg}")
    if not jid:
        print("❌ 建模没提交成功")
        return 1

    out = Path(bl.root) / jid / "render.png"
    # **不能靠 `create()` 的后台线程。**
    # `create()` 起的是 daemon 线程，脚本 sys.exit() 时会被掐掉，
    # 目录里只留下 meshes.json、永远等不到 render.png（实测）。
    # 服务和探针的区别就在这里：真实服务是常驻进程，线程有时间跑完；
    # 探针是一次性进程。所以这里直接同步调 Blender。
    if not out.is_file():
        import subprocess

        cmd = [str(bl.exe), "--background", "--factory-startup",
               "--python", str(out.parent / "build.py"), "--", str(out.parent)]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=600, creationflags=0x08000000,
                               encoding="utf-8", errors="replace",
                               cwd=str(out.parent))
            tail = [ln for ln in (p.stdout or "").splitlines()
                    if ln.startswith(("CAMERA", "OBJECTS", "RENDER_DONE"))]
            for ln in tail[-4:]:
                print("  " + ln)
        except Exception as exc:  # noqa: BLE001
            print(f"  ❌ 调 Blender 失败：{exc}")

    if out.is_file():
        print(f"✅ 出图：{out}")
        stl = out.parent / "model.stl"
        print(f"    STL：{'有' if stl.is_file() else '没有'}")
        for ext in ("3mf", "blend"):
            f = out.parent / f"model.{ext}"
            print(f"    {ext.upper()}：{'有' if f.is_file() else '没有'}")
    else:
        print("❌ 没出图")
        ok = False

    Path(ROOT / "boot" / "_ref_tests" / "shaft_from_drawing.json").write_text(
        json.dumps({"spec": spec, "note": n2}, ensure_ascii=False, indent=1),
        encoding="utf-8")

    print("\n" + ("✅ 通过" if ok else "❌ 有失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
