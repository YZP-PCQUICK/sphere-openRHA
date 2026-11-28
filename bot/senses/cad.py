"""CAD 适配器：用 ezdxf 直接生成和修改 DXF，不依赖 AutoCAD。

为什么不用 AutoCAD COM：
它的类型库要早期绑定，而 gencache 在这个环境里不可用，
dynamic.Dispatch 下 Documents.Add() 直接报"调用被拒绝"。
ezdxf 纯 Python，不启动任何 GUI，无授权问题，可无头批量跑。

能力：
- 新建图纸（直线/圆/圆弧/矩形/文字/标注/多段线）
- 读已有 DXF（图元统计、边界框）
- 修改已有 DXF（增删图元）
- 渲染 PNG 发回微信

DXF 能在 AutoCAD、SolidWorks、Fusion、LibreCAD 里打开。
真要 .dwg 的话得另装 ODA File Converter，这里不做。
"""

import io
import math
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..jobtable import JobTable
from ..config import DATA_DIR

# 支持的图元，模型只能从这些里挑
ENTITIES = {
    "line": "直线",
    "circle": "圆",
    "arc": "圆弧",
    "rect": "矩形",
    "text": "文字",
    "polyline": "多段线",
    "dim": "线性标注",
    "rrect": "圆角矩形",
    "polygon": "正多边形",
    "slot": "腰形槽",
    "ellipse": "椭圆",
    "hatch": "剖面线填充",
    "dim_aligned": "对齐标注",
    "dim_radius": "半径标注",
    "spline": "样条曲线",
}

UNITS = {"mm": 4, "cm": 5, "m": 6, "in": 1}


class CadError(Exception):
    pass


def _ezdxf_ok():
    try:
        import ezdxf  # noqa: F401

        return True
    except ImportError:
        return False


def _render_ok():
    try:
        import matplotlib  # noqa: F401
        from ezdxf.addons.drawing.matplotlib import MatplotlibBackend  # noqa: F401

        return True
    except ImportError:
        return False


class Cad:
    """用 ezdxf 画图、改图、出预览。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("cad") or {}
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "cad"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.enabled = bool(self.cfg.get("enabled", True))
        self.jobs = JobTable(keep=self.cfg.get('keep_jobs', 60))
        self.lock = threading.RLock()
        # 当前在做的项目名，由 router 在派活时设置，用于归档目录
        self.current_project = ""

    # ---------- 可用性 ----------

    def available(self):
        return bool(self.enabled and _ezdxf_ok())

    def status(self):
        if not self.enabled:
            return "CAD 功能已关闭"
        if not _ezdxf_ok():
            return "缺少 ezdxf（pip install ezdxf）"
        extra = "，可渲染 PNG" if _render_ok() else "（未装 matplotlib，只出 DXF）"
        return f"CAD 可用{extra}"

    # ---------- 新建 ----------

    def create(self, spec):
        """按描述新建一张 DXF。

        spec:
        {
          "title": "底座板",
          "units": "mm",
          "entities": [
            {"type":"rect","p1":[0,0],"p2":[120,80]},
            {"type":"circle","center":[60,40],"radius":20},
            {"type":"line","p1":[0,0],"p2":[100,100]},
            {"type":"text","at":[5,88],"text":"底座板","height":6},
            {"type":"polyline","points":[[0,0],[50,30],[100,0]],"close":false},
            {"type":"arc","center":[0,0],"radius":30,"start":0,"end":180},
            {"type":"dim","p1":[0,0],"p2":[120,0],"base":[0,-12]}
          ]
        }
        """
        if not self.available():
            return None, self.status()

        items = self._validate_entities(spec.get("entities"))
        if not items:
            return None, "没给出有效的图形"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)

        title = str(spec.get("title") or "drawing")[:40]
        units = UNITS.get(str(spec.get("units", "mm")).lower(), 4)

        with self.lock:
            self.jobs[job_id] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "outdir": str(outdir),
                "title": title,
                "count": len(items),
                "op": "create",
            }
        threading.Thread(
            target=self._run_create,
            args=(job_id, items, title, units, outdir),
            daemon=True,
        ).start()
        return job_id, f"开始画（{len(items)} 个图元）"

    def _run_create(self, job_id, items, title, units, outdir):
        import ezdxf
        from ezdxf import colors

        t0 = time.time()
        result = {}
        try:
            doc = ezdxf.new("R2018", setup=True)
            doc.header["$INSUNITS"] = units
            msp = doc.modelspace()
            drawn = 0

            for it in items:
                try:
                    self._add_entity(msp, it, colors)
                    drawn += 1
                except Exception:  # noqa: BLE001 - 单个图元失败不该拖垮整张图
                    continue

            dxf_path = outdir / f"{_safe(title)}.dxf"
            doc.saveas(dxf_path)
            result["dxf"] = str(dxf_path)
            result["dxf_size"] = dxf_path.stat().st_size
            result["drawn"] = drawn

            png = self._render(doc, msp, outdir / "preview.png")
            result["png"] = str(png) if png else None

            # 成品挪到归档目录：data/cad 是临时区，7 天后会被清理器删掉，
            # 用户真要的 DXF 不能跟着一起没。
            try:
                from .. import archive

                new, _ = archive.archive(
                    result["dxf"], tool="cad", project=self.current_project or ""
                )
                if new and new != result["dxf"]:
                    result["dxf"] = new
            except Exception:  # noqa: BLE001 - 归档失败不影响出图
                pass
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"

        result["elapsed"] = round(time.time() - t0, 1)
        ok = bool(result.get("dxf"))
        with self.lock:
            self.jobs[job_id].update(
                {
                    "status": "done" if ok else "failed",
                    "ok": ok,
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )

    def _add_entity(self, msp, it, colors):
        import ezdxf

        t = it["type"]
        if t == "line":
            msp.add_line(it["p1"], it["p2"])
        elif t == "circle":
            msp.add_circle(it["center"], it["radius"])
        elif t == "arc":
            msp.add_arc(it["center"], it["radius"], it["start"], it["end"])
        elif t == "rect":
            x1, y1 = it["p1"]
            x2, y2 = it["p2"]
            msp.add_lwpolyline(
                [(x1, y1), (x2, y1), (x2, y2), (x1, y2)], close=True
            )
        elif t == "text":
            # 中文字体要在样式里指定，否则渲染出来是方块
            style = _ensure_cjk_style(msp.doc)
            msp.add_text(
                it["text"][:200],
                height=it["height"],
                dxfattribs={"insert": tuple(it["at"]), "style": style},
            )
        elif t == "polyline":
            msp.add_lwpolyline(
                [tuple(p) for p in it["points"]], close=bool(it.get("close"))
            )
        elif t == "dim":
            msp.add_linear_dim(
                base=tuple(it["base"]),
                p1=tuple(it["p1"]),
                p2=tuple(it["p2"]),
            ).render()
        elif t == "rrect":
            pts = _rounded_rect_points(
                it["p1"], it["p2"], it["radius"]
            )
            msp.add_lwpolyline(pts, close=True)
        elif t == "polygon":
            c = it["center"]
            r = it["radius"]
            n = max(3, min(64, int(it["sides"])))
            rot = math.radians(float(it.get("rotation") or 0))
            pts = []
            for i in range(n):
                a = rot + 2 * math.pi * i / n
                pts.append((c[0] + r * math.cos(a), c[1] + r * math.sin(a)))
            msp.add_lwpolyline(pts, close=True)
        elif t == "slot":
            pts = _slot_points(it["p1"], it["p2"], it["radius"])
            msp.add_lwpolyline(pts, close=True)
        elif t == "ellipse":
            c = it["center"]
            # ELLIPSE 没有 rotation 属性（ezdxf 会报 Invalid DXF attribute）。
            # 旋转要体现到 major_axis 向量上：把长轴按角度转一下。
            rx = float(it["rx"])
            ry = float(it["ry"])
            rot = math.radians(float(it.get("rotation") or 0))
            mx = rx * math.cos(rot)
            my = rx * math.sin(rot)
            msp.add_ellipse(
                center=(c[0], c[1], 0),
                major_axis=(mx, my, 0),
                ratio=max(0.01, min(1.0, ry / max(0.01, rx))),
            )
        elif t == "hatch":
            # 剖面线填充：先用 LWPOLYLINE 画边界，再让 hatch 认它
            pts = [tuple(p) for p in it["points"]]
            msp.add_lwpolyline(pts, close=True)
            try:
                hatch = msp.add_hatch(color=7)
                hatch.set_pattern_fill(
                    it.get("pattern") or "ANSI31",
                    scale=float(it.get("scale") or 1),
                )
                hatch.paths.add_polyline_path(pts, is_closed=True)
            except Exception:  # noqa: BLE001 - 填充失败不影响边界线
                pass
        elif t == "dim_aligned":
            msp.add_aligned_dim(
                p1=tuple(it["p1"]),
                p2=tuple(it["p2"]),
                distance=float(it["base"][1]),
            ).render()
        elif t == "dim_radius":
            c = it["center"]
            r = it["radius"]
            ang = math.radians(float(it.get("angle") or 45))
            msp.add_radius_dim(
                center=(c[0], c[1]),
                radius=r,
                angle=ang,
            ).render()
        elif t == "spline":
            msp.add_spline([tuple(p) for p in it["points"]])

    # ---------- 读 / 改 ----------

    def inspect(self, path):
        """读一张 DXF 的基本信息。"""
        if not self.available():
            return None, self.status()
        p = Path(str(path)).expanduser()
        if not p.is_file():
            return None, "文件不存在"
        if p.suffix.lower() != ".dxf":
            return None, "只支持 DXF（DWG 需要另外转换）"

        try:
            import ezdxf

            doc = ezdxf.readfile(str(p))
            msp = doc.modelspace()
            from collections import Counter

            counts = Counter(e.dxftype() for e in msp)
            bb = None
            try:
                pts = []
                for e in msp:
                    try:
                        for v in e.vertices() if hasattr(e, "vertices") else []:
                            pts.append((v.dxf.location.x, v.dxf.location.y))
                    except Exception:  # noqa: BLE001
                        continue
                if pts:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    bb = [round(min(xs), 2), round(min(ys), 2),
                          round(max(xs), 2), round(max(ys), 2)]
            except Exception:  # noqa: BLE001
                pass
            return {
                "file": p.name,
                "path": str(p),
                "entities": dict(counts),
                "total": sum(counts.values()),
                "bbox": bb,
                "layers": [l.dxf.name for l in doc.layers][:20],
            }, "读到了"
        except Exception as exc:  # noqa: BLE001
            return None, f"读不了：{str(exc)[:120]}"

    def modify(self, path, add=None, delete=None, out_name=""):
        """改一张已有 DXF。

        不改原文件：另存为新文件，原文件保持不动。
        add 是图元列表（同 create），delete 是图元索引列表。
        """
        if not self.available():
            return None, self.status()
        p = Path(str(path)).expanduser()
        if not p.is_file():
            return None, "文件不存在"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)

        with self.lock:
            self.jobs[job_id] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "outdir": str(outdir),
                "src": str(p),
                "op": "modify",
            }
        threading.Thread(
            target=self._run_modify,
            args=(job_id, p, add, delete, out_name, outdir),
            daemon=True,
        ).start()
        return job_id, "开始改"

    def _run_modify(self, job_id, src, add, delete, out_name, outdir):
        import ezdxf
        from ezdxf import colors

        t0 = time.time()
        result = {}
        try:
            doc = ezdxf.readfile(str(src))
            msp = doc.modelspace()

            removed = 0
            if delete:
                doomed = []
                for i, e in enumerate(msp):
                    if i in delete:
                        doomed.append(e)
                for e in doomed:
                    try:
                        msp.delete_entity(e)
                        removed += 1
                    except Exception:  # noqa: BLE001
                        continue

            added = 0
            for it in self._validate_entities(add or []):
                try:
                    self._add_entity(msp, it, colors)
                    added += 1
                except Exception:  # noqa: BLE001
                    continue

            name = out_name or f"{src.stem}_改后.dxf"
            target = outdir / _safe(name)
            if target.suffix.lower() != ".dxf":
                target = target.with_suffix(".dxf")
            doc.saveas(target)

            result["dxf"] = str(target)
            result["added"] = added
            result["removed"] = removed
            png = self._render(doc, msp, outdir / "preview.png")
            result["png"] = str(png) if png else None

            # 成品挪到归档目录：data/cad 是临时区，7 天后会被清理器删掉，
            # 用户真要的 DXF 不能跟着一起没。
            try:
                from .. import archive

                new, _ = archive.archive(
                    result["dxf"], tool="cad", project=self.current_project or ""
                )
                if new and new != result["dxf"]:
                    result["dxf"] = new
            except Exception:  # noqa: BLE001 - 归档失败不影响出图
                pass
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"

        result["elapsed"] = round(time.time() - t0, 1)
        ok = bool(result.get("dxf"))
        with self.lock:
            self.jobs[job_id].update(
                {
                    "status": "done" if ok else "failed",
                    "ok": ok,
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )

    # ---------- 渲染 ----------

    def _render(self, doc, msp, target):
        """渲染成 PNG。失败返回 None，不影响 DXF 产出。"""
        if not _render_ok():
            return None
        try:
            import matplotlib

            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            from ezdxf.addons.drawing import (
                Frontend, RenderContext, config,
            )
            from ezdxf.addons.drawing.matplotlib import MatplotlibBackend

            # 让中文能显示：matplotlib 和 ezdxf 两套都要设
            matplotlib.rcParams["font.sans-serif"] = [
                "SimSun", "Microsoft YaHei", "SimHei",
            ]
            matplotlib.rcParams["axes.unicode_minus"] = False
            # ezdxf 按 DXF 里的 style.font 选字体，不走 matplotlib 的 rcParams。
            # 把每个文字样式都指向系统里的中文字体，否则中文全是方块。
            _force_cjk_styles(doc)

            fig = plt.figure(figsize=(10, 7), dpi=110)
            ax = fig.add_axes([0, 0, 1, 1])
            ax.set_axis_off()
            cfg = config.Configuration(
                background_policy=config.BackgroundPolicy.BLACK
            )
            Frontend(
                RenderContext(doc), MatplotlibBackend(ax), config=cfg
            ).draw_layout(msp, finalize=True)
            fig.savefig(target, facecolor="#0e1016")
            plt.close(fig)
            return target if target.exists() else None
        except Exception:  # noqa: BLE001
            return None

    # ---------- 参数校验 ----------

    def _validate_entities(self, raw):
        if not isinstance(raw, list):
            return []
        out = []
        for item in raw[:80]:  # 一张图最多 80 个图元
            if not isinstance(item, dict):
                continue
            t = str(item.get("type", "")).lower()
            if t not in ENTITIES:
                continue
            try:
                out.append(self._norm_entity(t, item))
            except (ValueError, TypeError, KeyError):
                continue
        return out

    def _norm_entity(self, t, it):
        # 模型常用简写：r=radius, p/pos/at=位置, c=center
        def pick(*keys, default=None):
            for k in keys:
                if k in it and it[k] not in (None, "", []):
                    return it[k]
            return default

        def pt(*keys, default=(0.0, 0.0)):
            v = pick(*keys, default=default)
            if not isinstance(v, (list, tuple)) or len(v) < 2:
                v = default
            return [_num(v[0]), _num(v[1])]

        if t == "line":
            return {"type": t, "p1": pt("p1", "from", "start", "a"),
                    "p2": pt("p2", "to", "end", "b", default=(100, 100))}
        if t == "circle":
            return {"type": t, "center": pt("center", "c", "pos", "at"),
                    "radius": _num(pick("radius", "r", default=10), 10)}
        if t == "arc":
            return {
                "type": t, "center": pt("center", "c", "pos", "at"),
                "radius": _num(pick("radius", "r", default=10), 10),
                "start": _num(pick("start", "start_angle", default=0), 0),
                "end": _num(pick("end", "end_angle", default=180), 180),
            }
        if t == "rect":
            return {"type": t, "p1": pt("p1", "from", "start"),
                    "p2": pt("p2", "to", "end", default=(100, 60))}
        if t == "text":
            return {
                "type": t, "at": pt("at", "p", "pos", "insert"),
                "text": str(pick("text", "content", "value", default=""))[:200],
                "height": _num(pick("height", "size", "font_size", default=6), 6),
            }
        if t == "polyline":
            pts = it.get("points") or []
            clean = []
            for p in pts[:200]:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    clean.append([_num(p[0]), _num(p[1])])
            if len(clean) < 2:
                raise ValueError("多段线至少要两个点")
            return {"type": t, "points": clean, "close": bool(it.get("close"))}
        if t == "dim":
            return {
                "type": t, "p1": pt("p1"), "p2": pt("p2", (100, 0)),
                "base": pt("base", (0, -15)),
            }
        if t == "rrect":
            # 圆角矩形：ezdxf 有现成的 add_lwpolyline 带 bulge，但更稳的
            # 做法是直接生成点列 + 倒圆角，和 SolidWorks 那边共用同一套算法。
            return {
                "type": t,
                "p1": pt("p1", "from", "start"),
                "p2": pt("p2", "to", "end", default=(100, 60)),
                "radius": _num(pick("radius", "r", default=5), 5),
            }
        if t == "polygon":
            return {
                "type": t,
                "center": pt("center", "c", "pos", "at"),
                "radius": _num(pick("radius", "r", default=30), 30),
                "sides": int(_num(pick("sides", "n", default=6), 6)),
                "rotation": _num(pick("rotation", "rot", default=0), 0),
            }
        if t == "slot":
            return {
                "type": t,
                "p1": pt("p1", "from", "start"),
                "p2": pt("p2", "to", "end", default=(60, 0)),
                "radius": _num(pick("radius", "r", default=10), 10),
            }
        if t == "ellipse":
            return {
                "type": t,
                "center": pt("center", "c", "pos", "at"),
                "rx": _num(pick("rx", "radius_x", "major", default=30), 30),
                "ry": _num(pick("ry", "radius_y", "minor", default=20), 20),
                "rotation": _num(pick("rotation", "rot", default=0), 0),
            }
        if t == "hatch":
            # 填充：给一个封闭区域（矩形或多边形），填上剖面线
            pts = it.get("points") or []
            if not pts and it.get("p1") and it.get("p2"):
                x1, y1 = it["p1"]
                x2, y2 = it["p2"]
                pts = [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
            clean = []
            for p in pts[:100]:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    clean.append([_num(p[0]), _num(p[1])])
            if len(clean) < 3:
                raise ValueError("填充区域至少要三个点")
            return {
                "type": t,
                "points": clean,
                "pattern": str(it.get("pattern") or "ANSI31")[:20],
                "scale": _num(it.get("scale"), 1),
            }
        if t == "dim_aligned":
            return {
                "type": t, "p1": pt("p1"), "p2": pt("p2", (100, 0)),
                "base": pt("base", (0, -15)),
            }
        if t == "dim_radius":
            return {
                "type": t,
                "center": pt("center", "c", "pos"),
                "radius": _num(pick("radius", "r", default=10), 10),
                "angle": _num(pick("angle", default=45), 45),
                "base": pt("base", (20, 20)),
            }
        if t == "spline":
            pts = it.get("points") or []
            clean = []
            for p in pts[:50]:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    clean.append([_num(p[0]), _num(p[1])])
            if len(clean) < 3:
                raise ValueError("样条曲线至少要三个点")
            return {"type": t, "points": clean}
        raise ValueError(t)


def _rounded_rect_points(p1, p2, radius, segs=6):
    """圆角矩形的点列（用于 add_lwpolyline）。

    和 SolidWorks 那边同一套思路：四个角各画一段 90° 圆弧。
    """
    x1, y1 = float(p1[0]), float(p1[1])
    x2, y2 = float(p2[0]), float(p2[1])
    if x1 > x2:
        x1, x2 = x2, x1
    if y1 > y2:
        y1, y2 = y2, y1
    r = float(radius)
    r = max(0.0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    if r <= 0:
        return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]

    corners = [
        (x2 - r, y2 - r, 0, 90),      # 右上
        (x1 + r, y2 - r, 90, 180),    # 左上
        (x1 + r, y1 + r, 180, 270),   # 左下
        (x2 - r, y1 + r, 270, 360),   # 右下
    ]
    pts = []
    for cx, cy, a0, a1 in corners:
        for i in range(segs + 1):
            a = math.radians(a0 + (a1 - a0) * i / segs)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def _slot_points(p1, p2, radius, segs=6):
    """腰形槽的点列：两段半圆 + 两条直边。"""
    ax, ay = float(p1[0]), float(p1[1])
    bx, by = float(p2[0]), float(p2[1])
    r = float(radius)
    dx, dy = bx - ax, by - ay
    dist = math.hypot(dx, dy)
    if dist < 1e-9:
        return [
            (ax + r * math.cos(math.radians(a)),
             ay + r * math.sin(math.radians(a)))
            for a in range(0, 360, max(1, 360 // (segs * 2)))
        ]

    base = math.atan2(dy, dx)
    pts = []
    # a 端：从 +90° 转到 -90°
    for i in range(segs + 1):
        a = base + math.pi / 2 - math.pi * i / segs
        pts.append((ax + r * math.cos(a), ay + r * math.sin(a)))
    # b 端：从 -90° 转到 +90°
    for i in range(segs + 1):
        a = base - math.pi / 2 + math.pi * i / segs
        pts.append((bx + r * math.cos(a), by + r * math.sin(a)))
    return pts


def _force_cjk_styles(doc):
    """把所有文字样式的字体改成系统中文字体。

    ezdxf 的 matplotlib 后端按 style.dxf.font 找字体文件，
    不认识 'Microsoft YaHei' 这类 family 名，只认文件名
    （simsun.ttc 可以匹配到）。所以统一换掉最保险。
    """
    for st in doc.styles:
        try:
            st.dxf.font = "simsun.ttc"
        except Exception:  # noqa: BLE001
            continue


def _ensure_cjk_style(doc):
    """建一个用中文字体的文字样式，返回样式名。

    ezdxf 的渲染器按样式的 font 属性选字体。不指定就会退到
    Standard 样式，中文全渲染成方块。
    """
    name = "CJK"
    try:
        if name not in doc.styles:
            doc.styles.add(name, font="simsun.ttc")
        return name
    except Exception:  # noqa: BLE001
        return "Standard"


def _num(v, default=0.0):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return max(-1e6, min(1e6, f))


def _safe(name):
    import re

    s = re.sub(r"[^0-9A-Za-z_一-鿿.-]", "_", str(name or "drawing"))
    return s[:50] or "drawing"


def find_drawings(roots, limit=40):
    """在给定目录里找 DXF。"""
    found = []
    for root in roots or []:
        rp = Path(str(root)).expanduser()
        if not rp.is_dir():
            continue
        try:
            for p in rp.rglob("*.dxf"):
                found.append(p)
                if len(found) >= limit:
                    return found
        except OSError:
            continue
    return found
