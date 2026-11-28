"""三张参考图的实测：分层叶片植物 / 集装箱营地 / 卡通小孩。

    python boot/make_ref_tests.py plant
    python boot/make_ref_tests.py camp
    python boot/make_ref_tests.py kid
    python boot/make_ref_tests.py          # 全部
"""
import json
import math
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


def plant():
    """分层叶片植物：一圈圈向外下垂的叶子。"""
    sh = []
    # 树干：下粗上细，底部再外扩一圈做出根盘
    sh.append({"type": "trunk", "radius": 0.14, "radius2": 0.11, "depth": 0.72,
               "location": [0, 0, 0.36], "rotation": [0, 0, 0],
               "color": [0.55, 0.53, 0.30]})
    sh.append({"type": "cylinder", "radius": 0.26, "radius2": 0.19,
               "depth": 0.10, "location": [0, 0, 0.05],
               "rotation": [0, 0, 0], "color": [0.50, 0.49, 0.26]})

    # 绿叶：三圈，外层大、内层小，越往上越平（对应参考图的下垂层次）
    green_layers = [(0.62, 0.40, 13, 0.20, 62, [0.30, 0.50, 0.26]),
                    (0.80, 0.34, 12, 0.19, 48, [0.33, 0.55, 0.29]),
                    (0.96, 0.25, 11, 0.16, 34, [0.36, 0.58, 0.31])]
    for k, (z, rad, n, r, tilt, col) in enumerate(green_layers):
        for i in range(n):
            a = 2 * math.pi * i / n + k * 0.26
            sh.append({"type": "leaf", "radius": r,
                       "location": [rad * math.cos(a), rad * math.sin(a), z],
                       "rotation": [tilt, 0, math.degrees(a)], "color": col})

    # 紫花：两圈，往外张开，压在绿层上面
    for k, (z, rad, n, r, tilt, col) in enumerate([
            (1.10, 0.26, 12, 0.155, 30, [0.45, 0.30, 0.55]),
            (1.22, 0.15, 9, 0.125, 16, [0.52, 0.36, 0.62])]):
        for i in range(n):
            a = 2 * math.pi * i / n + k * 0.4
            sh.append({"type": "leaf", "radius": r,
                       "location": [rad * math.cos(a), rad * math.sin(a), z],
                       "rotation": [tilt, 0, math.degrees(a)], "color": col})
    sh.append({"type": "sphere", "radius": 0.11, "location": [0, 0, 1.30],
               "rotation": [0, 0, 0], "color": [0.50, 0.33, 0.58]})
    return {"shapes": sh,
            "camera": {"distance": 2.9, "angle": 8, "height": 0.75},
            "render": {"width": 800, "height": 600, "engine": "EEVEE",
                       "samples": 32},
            "title": "分层叶片植物"}


def camp():
    """集装箱营地：几组集装箱叠成平台，上面搭小屋。"""
    sh = []
    sh.append({"type": "disc", "radius": 5.2, "location": [0, 0, 0.0],
               "rotation": [0, 0, 0], "color": [0.82, 0.70, 0.48]})

    def container(x, y, z, w, d, hh, rot, col):
        sh.append({"type": "cube", "width": w, "height": d, "depth": hh,
                   "location": [x, y, z], "rotation": [0, 0, rot],
                   "color": col})

    # 左侧平台：橘色集装箱两层
    container(-2.4, -0.4, 0.75, 2.6, 1.5, 1.5, 4, [0.80, 0.52, 0.24])
    container(-2.4, -0.4, 2.1, 2.4, 1.4, 1.2, 4, [0.74, 0.48, 0.22])
    # 右侧主干：绿箱 + 木棕箱堆三到四层
    container(2.2, -0.6, 0.75, 2.4, 1.6, 1.5, -6, [0.34, 0.44, 0.28])
    container(2.2, -0.6, 2.2, 2.2, 1.5, 1.4, -6, [0.46, 0.40, 0.30])
    container(2.3, -0.5, 3.5, 1.9, 1.3, 1.2, -6, [0.52, 0.30, 0.24])
    container(0.2, 1.6, 0.75, 2.2, 1.5, 1.4, 12, [0.40, 0.34, 0.30])
    container(-0.6, -2.2, 0.70, 2.0, 1.4, 1.4, -3, [0.70, 0.44, 0.26])

    # 塔架：细长柱 + 斜撑
    sh.append({"type": "cube", "width": 0.16, "height": 0.16, "depth": 4.6,
               "location": [-0.7, -0.2, 2.3], "rotation": [0, 0, 0],
               "color": [0.46, 0.40, 0.32]})
    sh.append({"type": "cube", "width": 0.16, "height": 0.16, "depth": 4.6,
               "location": [0.5, -0.2, 2.3], "rotation": [0, 0, 0],
               "color": [0.46, 0.40, 0.32]})
    for zc in (1.0, 2.2, 3.4):
        sh.append({"type": "cube", "width": 1.3, "height": 0.10, "depth": 0.10,
                   "location": [-0.1, -0.2, zc], "rotation": [0, 0, 0],
                   "color": [0.42, 0.37, 0.30]})
    for sgn in (-1, 1):
        sh.append({"type": "cube", "width": 0.08, "height": 0.08, "depth": 2.6,
                   "location": [-0.1, -0.2, 2.2], "rotation": [0, 0, 0],
                   "color": [0.40, 0.35, 0.28]})
        sh[-1]["rotation"] = [0, 0, 0]
        sh[-1]["width"] = 0.08
    # 塔顶小屋
    sh.append({"type": "cube", "width": 1.9, "height": 1.5, "depth": 0.10,
               "location": [-0.1, -0.2, 4.5], "rotation": [0, 0, 0],
               "color": [0.52, 0.42, 0.32]})
    sh.append({"type": "cube", "width": 1.7, "height": 1.3, "depth": 1.1,
               "location": [-0.1, -0.2, 5.3], "rotation": [0, 0, 0],
               "color": [0.64, 0.40, 0.30]})
    sh.append({"type": "prism4", "radius": 1.15, "depth": 0.55,
               "location": [-0.1, -0.2, 6.0], "rotation": [0, 0, 0],
               "color": [0.58, 0.46, 0.34]})
    # 卫星天线
    sh.append({"type": "disc", "radius": 0.42, "location": [-0.35, -0.2, 6.8],
               "rotation": [25, 0, 0], "color": [0.85, 0.85, 0.84]})
    sh.append({"type": "cylinder", "radius": 0.03, "depth": 0.5,
               "location": [-0.35, -0.2, 6.5], "rotation": [0, 0, 0],
               "color": [0.5, 0.5, 0.5]})

    # 顶部遮阳伞
    sh.append({"type": "cone", "radius": 0.55, "depth": 0.28,
               "location": [0.9, -0.1, 4.95], "rotation": [0, 0, 0],
               "color": [0.86, 0.80, 0.62]})
    sh.append({"type": "cylinder", "radius": 0.03, "depth": 1.1,
               "location": [0.9, -0.1, 4.4], "rotation": [0, 0, 0],
               "color": [0.45, 0.42, 0.36]})

    # 地面杂物：油桶、箱子、梯子
    for x, y in ((-3.4, 1.5), (-3.0, 1.8), (3.6, 1.4), (3.9, 1.0)):
        sh.append({"type": "cylinder", "radius": 0.22, "depth": 0.55,
                   "location": [x, y, 0.28], "rotation": [0, 0, 0],
                   "color": [0.34, 0.30, 0.26]})
    for x, y, w in ((-1.6, 2.4, 0.5), (1.0, -3.0, 0.6), (-3.6, -1.6, 0.45)):
        sh.append({"type": "cube", "width": w, "height": w, "depth": w * 0.8,
                   "location": [x, y, w * 0.4], "rotation": [0, 12, 0],
                   "color": [0.66, 0.52, 0.36]})
    sh.append({"type": "ladder", "radius": 0.35, "depth": 1.6,
               "location": [-2.4, 0.9, 0.8], "rotation": [0, 0, 0],
               "color": [0.58, 0.52, 0.40]})
    sh.append({"type": "rock", "radius": 0.35, "location": [1.9, 2.6, 0.18],
               "rotation": [0, 30, 0], "color": [0.56, 0.54, 0.50]})
    return {"shapes": sh,
            "camera": {"distance": 12.0, "angle": 22, "height": 4.2},
            "render": {"width": 800, "height": 600, "engine": "EEVEE",
                       "samples": 32},
            "title": "集装箱营地"}


def kid():
    """卡通小孩：圆头、刘海、眼镜、短袖、短裤、袜子鞋。"""
    sh = []
    # 腿
    for sgn in (-1, 1):
        sh.append({"type": "cylinder", "radius": 0.055, "depth": 0.30,
                   "location": [sgn * 0.075, 0, 0.15], "rotation": [0, 0, 0],
                   "color": [0.98, 0.80, 0.68]})
    # 袜子
    for sgn in (-1, 1):
        sh.append({"type": "cylinder", "radius": 0.058, "depth": 0.12,
                   "location": [sgn * 0.075, 0, 0.10], "rotation": [0, 0, 0],
                   "color": [0.96, 0.96, 0.94]})
    # 鞋
    for sgn in (-1, 1):
        sh.append({"type": "cube", "width": 0.13, "height": 0.20, "depth": 0.09,
                   "location": [sgn * 0.075, -0.03, 0.045],
                   "rotation": [0, 0, 0], "color": [0.40, 0.24, 0.16]})
    # 短裤
    sh.append({"type": "cube", "width": 0.32, "height": 0.22, "depth": 0.22,
               "location": [0, 0, 0.42], "rotation": [0, 0, 0],
               "color": [0.24, 0.32, 0.56]})
    # 上衣
    sh.append({"type": "cube", "width": 0.34, "height": 0.24, "depth": 0.36,
               "location": [0, 0, 0.70], "rotation": [0, 0, 0],
               "color": [0.94, 0.94, 0.92]})
    # 手臂（张开）。圆柱沿 Z 轴、长度 = depth，绕 Y 转 62° 后局部 +Z
    # 落到 (sin62, 0, cos62)，**半长**是 depth/2 = 0.15：
    # 末端 = (±0.28 ± 0.15·sin62, 0, 0.66 + 0.15·cos62)
    #      = (±0.4125, 0, 0.7304)
    for sgn in (-1, 1):
        sh.append({"type": "cylinder", "radius": 0.045, "depth": 0.30,
                   "location": [sgn * 0.28, 0, 0.66],
                   "rotation": [0, sgn * 62, 0], "color": [0.98, 0.80, 0.68]})
        sh.append({"type": "sphere", "radius": 0.052,
                   "location": [sgn * 0.4125, 0, 0.7304],
                   "rotation": [0, 0, 0], "color": [0.98, 0.80, 0.68]})
    # 脖子
    sh.append({"type": "cylinder", "radius": 0.05, "depth": 0.08,
               "location": [0, 0, 0.90], "rotation": [0, 0, 0],
               "color": [0.98, 0.80, 0.68]})
    # 头
    sh.append({"type": "sphere", "radius": 0.24, "location": [0, 0, 1.12],
               "rotation": [0, 0, 0], "color": [0.98, 0.82, 0.70]})
    # 头发：后脑一大块 + 刘海几片
    sh.append({"type": "sphere", "radius": 0.235, "location": [0, 0.05, 1.20],
               "rotation": [0, 0, 0], "color": [0.32, 0.20, 0.13]})
    for i, (dx, tilt) in enumerate(((-0.13, -28), (0.0, -10), (0.13, 18))):
        sh.append({"type": "leaf", "radius": 0.10,
                   "location": [dx, -0.18, 1.28],
                   "rotation": [tilt, 0, 90], "color": [0.34, 0.21, 0.14]})
    # 眼睛 + 眼白
    for sgn in (-1, 1):
        sh.append({"type": "sphere", "radius": 0.042,
                   "location": [sgn * 0.085, -0.21, 1.13],
                   "rotation": [0, 0, 0], "color": [1, 1, 1]})
        sh.append({"type": "sphere", "radius": 0.024,
                   "location": [sgn * 0.085, -0.24, 1.13],
                   "rotation": [0, 0, 0], "color": [0.12, 0.10, 0.09]})
    # 眼镜框
    for sgn in (-1, 1):
        sh.append({"type": "torus", "radius": 0.062, "depth": 0.012,
                   "location": [sgn * 0.085, -0.235, 1.13],
                   "rotation": [90, 0, 0], "color": [0.16, 0.14, 0.13]})
    sh.append({"type": "cube", "width": 0.05, "height": 0.012, "depth": 0.012,
               "location": [0, -0.245, 1.13], "rotation": [0, 0, 0],
               "color": [0.16, 0.14, 0.13]})
    # 鼻子、嘴
    sh.append({"type": "sphere", "radius": 0.020,
               "location": [0, -0.245, 1.06], "rotation": [0, 0, 0],
               "color": [0.95, 0.74, 0.62]})
    sh.append({"type": "cube", "width": 0.055, "height": 0.012, "depth": 0.014,
               "location": [0, -0.238, 1.00], "rotation": [0, 0, 0],
               "color": [0.72, 0.42, 0.38]})
    # 耳朵
    for sgn in (-1, 1):
        sh.append({"type": "sphere", "radius": 0.045,
                   "location": [sgn * 0.235, 0, 1.10], "rotation": [0, 0, 0],
                   "color": [0.96, 0.79, 0.67]})
    return {"shapes": sh,
            "camera": {"distance": 3.0, "angle": 12, "height": 0.85},
            "render": {"width": 800, "height": 600, "engine": "EEVEE",
                       "samples": 32},
            "title": "卡通小孩"}


BUILDERS = {"plant": plant, "camp": camp, "kid": kid}


def main():
    which = [a for a in sys.argv[1:] if not a.startswith("--")] or list(BUILDERS)
    cfg = load_config()
    bl = Blender(cfg)
    outdir = Path("boot/_ref_tests")
    outdir.mkdir(exist_ok=True)
    for name in which:
        spec = BUILDERS[name]()
        (outdir / (name + ".json")).write_text(
            json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
        t0 = time.time()
        job, note = bl.create(spec)
        if not job:
            print("FAIL", name, note)
            continue
        for _ in range(400):
            time.sleep(1)
            j = bl.jobs.get(job) or {}
            if j.get("status") != "running":
                r = j.get("result") or {}
                if j.get("ok"):
                    print("OK %-6s %.0fs %s" % (name, time.time() - t0,
                                                r.get("render")))
                else:
                    print("ERR", name, (r.get("log") or "")[-500:])
                break


if __name__ == "__main__":
    main()
