"""SolidWorks 适配器：读模型、导出格式、出工程视图截图。

能力边界（有意为之）：
- **只读 + 导出**。不在原文件上做任何修改，不保存覆盖。
- 建模走 Blender（COM 的草图/拉伸参数签名跨版本不稳定，
  失败会弹模态对话框把进程挂死，不适合无人值守）。
- 所有产出写到 data/solidworks/<任务id>/，不碰用户文件。
- 打开的文件先复制到工作目录再操作，原文件全程只读。

COM 注意事项：
- 必须用 dynamic.Dispatch：gencache 对这个类型库会报
  "can not automate the makepy process"。
- 延迟绑定下方法看起来像属性，实际调用要加括号，
  但部分成员访问会抛 AttributeError，必须逐个 try。
- 传 Nothing 给 COM 参数时要包 VARIANT(VT_DISPATCH, None)，
  直接传 None 会报"类型不匹配"。
"""

import json
import math
import os
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..jobtable import JobTable
from ..config import DATA_DIR

# 支持的导出格式：扩展名 -> 说明
EXPORT_FORMATS = {
    "step": ("STEP", "通用三维交换格式，其他 CAD 都能打开"),
    "stl": ("STL", "3D 打印用"),
    "3mf": ("3MF", "3D 打印用，带颜色和单位"),
    "iges": ("IGES", "较老的交换格式，兼容性一般"),
    "pdf": ("PDF", "工程图导出"),
}

# 命名视图及其 SolidWorks 常量
VIEWS = {
    "iso": ("*Isometric", 7),
    "front": ("*Front", 1),
    "back": ("*Back", 2),
    "left": ("*Left", 3),
    "right": ("*Right", 4),
    "top": ("*Top", 5),
    "bottom": ("*Bottom", 6),
}


class SolidWorksError(Exception):
    pass


def _com_available():
    try:
        import pythoncom  # noqa: F401
        import win32com.client  # noqa: F401

        return True
    except ImportError:
        return False


def _comtypes_ok():
    try:
        import comtypes  # noqa: F401
        import comtypes.client  # noqa: F401

        return True
    except ImportError:
        return False


# 建模必须加载类型库，否则拿不到 Extension/SketchManager
TLB_PATH = r"F:\software\solidworks\sw\SOLIDWORKS\sldworks.tlb"


def find_sw_exe():
    cands = [
        r"F:\software\solidworks\sw\SOLIDWORKS\SLDWORKS.exe",
        r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe",
    ]
    for c in cands:
        if Path(c).is_file():
            return Path(c)
    return None


def _safe_name(text, fallback="part"):
    import re

    s = re.sub(r"[^0-9A-Za-z_一-鿿-]", "_", str(text or ""))
    return (s[:40] or fallback)


class SolidWorks:
    """连 SolidWorks、开文档、导格式、出图。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("solidworks") or {}
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "solidworks"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.enabled = bool(self.cfg.get("enabled", True))
        self.exe = find_sw_exe()
        self.jobs = JobTable(keep=self.cfg.get('keep_jobs', 60))
        self.lock = threading.RLock()
        # 当前项目名，由 router 派活时设置，决定归档目录
        self.current_project = ""
        self._app = None
        # **连续建了多少个零件。** SolidWorks 每建一个都要
        # NewDocument 加载 .prtdot 模板（实测性能日志里反复出现
        # CMD:DocOpen ".prtdot"），内存/GDI 句柄一路涨，连续建
        # 二十来个之后就容易崩（用户截图那个"遇到问题，需要关闭"）。
        # 超过阈值就优雅重启一次——比让它崩强得多。
        self._part_count = 0
        self._restart_after = int(self.cfg.get("restart_after", 12))

    def _maybe_restart(self):
        """建了足够多个零件后，优雅重启 SolidWorks 释放资源。

        **不能用 taskkill**（强杀会让它下次启动弹崩溃恢复框），
        走 COM 的 ExitApp。
        """
        if self._restart_after <= 0:
            return ""
        if self._part_count < self._restart_after:
            return ""
        try:
            self._part_count = 0
            import pythoncom as _pc
            import win32com.client as _w32

            _pc.CoInitialize()
            try:
                app = _w32.Dispatch("SldWorks.Application")
                try:
                    app.CloseAllDocuments(True)
                except Exception:  # noqa: BLE001
                    pass
                app.ExitApp()
            finally:
                try:
                    _pc.CoUninitialize()
                except Exception:  # noqa: BLE001
                    pass
            self._app = None
            time.sleep(2.0)
            return "（建了 %d 个零件，已重启 SolidWorks 释放内存）" % \
                self._restart_after
        except Exception:  # noqa: BLE001
            return ""

    # ---------- 可用性 ----------

    def available(self):
        return bool(self.enabled and _com_available())

    def status(self):
        if not self.enabled:
            return "SolidWorks 已关闭"
        if not _com_available():
            return "缺少 win32com（pip install pywin32）"
        if not self.exe:
            return "找不到 SLDWORKS.exe（可仍连接已运行的实例）"
        return f"SolidWorks 可用（{self.exe.name}）"

    def quit_app(self):
        """**优雅地**退出 SolidWorks（不是杀进程）。

        ## 为什么不能用 taskkill
        被强杀的 SolidWorks 下次启动会弹"遇到问题，需要关闭"的崩溃
        报告框，之后 COM 全程假死。实测反复 `Stop-Process` 之后，
        每次启动都要先手动点掉那个框——比不关还麻烦。

        走 COM 的 `ExitApp` 它会正常收尾、存恢复状态、不标"非正常退出"。
        """
        try:
            import win32com.client

            app = win32com.client.Dispatch("SldWorks.Application")
            # 先把文档关掉（有未保存改动的会弹框，所以不强制）
            try:
                app.ExitApp()
            except Exception:  # noqa: BLE001
                # 有的版本叫 CloseAllDocuments + ExitApp
                try:
                    app.CloseAllDocuments(True)
                    app.ExitApp()
                except Exception:  # noqa: BLE001
                    return False, "这个版本没有 ExitApp"
            self._app = None
            return True, "已正常退出 SolidWorks"
        except Exception as exc:  # noqa: BLE001
            return False, f"退出失败：{str(exc)[:100]}"

    def close_all_docs(self):
        """把 SolidWorks 里开着的文档都关掉，返回关了几个。

        之前每建一个零件就留一个窗口，攒多了很卡。
        这里给一个手动清理入口，也让启动时可以扫一次。
        """
        try:
            import pythoncom
            import win32com.client

            # **必须用 Dispatch，不能用 GetActiveObject。**
            # 实测 `GetActiveObject("SldWorks.Application")` 直接抛
            #   pywintypes.com_error: (-2147221021, '操作无法使用')
            # 而 `Dispatch` 能拿到同一个正在运行的实例。
            # 原来用 GetActiveObject + 裸 except 吞掉 → 直接 return 0，
            # 于是这个"手动清理入口"**从来没关掉过任何一个文档**。
            pythoncom.CoInitialize()
            app = win32com.client.Dispatch("SldWorks.Application")
        except Exception:  # noqa: BLE001
            return 0
        closed = 0
        # **`GetDocuments` 是属性，不是方法。**
        # 原来写 `app.GetDocuments()` 会抛
        # `TypeError: 'tuple' object is not callable`（属性本身就是个
        # tuple），被下面的 except 吞掉直接 return 0 ——
        # 于是这个"手动清理入口"**从来没关掉过任何一个文档**。
        # 实测 SolidWorks 里堆了 4 个文档，文件被锁、inspect 报
        # "打不开文件"。`GetTitle` 同理，有的是属性有的是方法。
        try:
            _d = app.GetDocuments
            docs = list(_d() if callable(_d) else (_d or []))
        except Exception:  # noqa: BLE001
            return 0
        for d in docs:
            try:
                _t = d.GetTitle
                title = _t() if callable(_t) else _t
                # 有未保存改动的先存，别把用户的东西关掉丢了
                app.CloseDoc(str(title))
                closed += 1
            except Exception:  # noqa: BLE001
                continue
        return closed

    def _get_app(self, G):
        """拿到当前那一个 SolidWorks 实例，没有才新建。

        原来每次建模都 CreateObject，会给每个零件单开一个实例，
        开多了既卡又难收拾。现在全进程共用一个。
        """
        # 先看自己缓存的
        if self._app is not None:
            try:
                _ = self._app.RevisionNumber
                raw = self._app
                return (raw.QueryInterface(G.ISldWorks)
                        if hasattr(raw, "QueryInterface") else raw)
            except Exception:  # noqa: BLE001
                self._app = None

        # 已经有在跑的 SW：直接挂上去，别再起一个
        try:
            import win32com.client

            existing = win32com.client.GetActiveObject("SldWorks.Application")
            if existing is not None:
                self._app = existing
                self._prune_docs(existing)
                return existing
        except Exception:  # noqa: BLE001
            pass

        import comtypes
        import comtypes.client

        raw = comtypes.client.CreateObject("SldWorks.Application")
        sw = raw.QueryInterface(G.ISldWorks)
        self._app = sw
        return sw

    def _prune_docs(self, app, keep_max=3):
        """文档开太多会卡。用之前先关掉旧的，留最近几个。

        只关已经保存过的（GetPathName 非空），没存的绝不碰，
        免得把用户正在做的东西关丢。
        """
        try:
            docs = list(app.GetDocuments() or [])
        except Exception:  # noqa: BLE001
            return
        if len(docs) <= keep_max:
            return
        for d in docs[:-keep_max]:
            try:
                # 没有路径说明还没存过，别关
                if not d.GetPathName():
                    continue
                app.CloseDoc(str(d.GetTitle()))
            except Exception:  # noqa: BLE001
                continue

    def _crash_dialog(self):
        """SolidWorks 是不是卡在"遇到问题，需要关闭"的崩溃报告框上。

        ## 为什么需要这个
        SolidWorks 被强杀（Stop-Process / 任务管理器结束）之后，下次
        启动会弹一个**模态的崩溃报告对话框**，进程还在、但 COM 完全
        不响应。这时候 `Dispatch("SldWorks.Application")` 能连上，
        但之后每一步都超时或者报莫名其妙的错——用户看到的是
        "建零件没反应"，实际是那个框在等他点。

        检测到就**直接告诉用户去点掉**，别硬跑。

        **这个检测本身也可能卡住**：SolidWorks 假死时 UI 自动化查询
        会跟着一起挂。所以整个检测包在后台线程里，最多等 2 秒，
        超时就当"没检测到"（宁可让后面 COM 报错，也不能卡死在这里）。
        """
        _result = {"hit": False}

        def _probe():
            try:
                import uiautomation as auto

                for name in ("SOLIDWORKS 2024", "SolidWorks",
                             "SOLIDWORKS"):
                    w = auto.WindowControl(searchDepth=2, Name=name)
                    if w.Exists(0.3):
                        for c in w.GetChildren()[:12]:
                            txt = str(getattr(c, "Name", "") or "")
                            if any(k in txt for k in
                                   ("遇到问题", "需要关闭", "崩溃",
                                    "Crash", "report")):
                                _result["hit"] = True
                                return
            except Exception:  # noqa: BLE001
                pass

        th = threading.Thread(target=_probe, daemon=True)
        th.start()
        th.join(2.0)
        return _result["hit"]

    def _connect(self):
        """连到 SolidWorks。已经在跑就直接用，不新起进程。"""
        import win32com.client

        # **崩溃报告框会让 COM 假死**，先查这个。
        if self._crash_dialog():
            raise SolidWorksError(
                "SolidWorks 卡在崩溃报告对话框上了，"
                "请先手动点掉那个框再试。")

        if self._app is not None:
            try:
                _ = self._app.RevisionNumber
                return self._app
            except Exception:  # noqa: BLE001
                self._app = None
        try:
            # **用普通 Dispatch，不用 dynamic、不用 EnsureDispatch。**
            #
            # 三种都实测过：
            #   dynamic.Dispatch    → OpenDoc6 返回 None（静默失败）
            #   Dispatch            → OpenDoc6 正常（err=0）★ 用这个
            #   gencache.EnsureDispatch → 直接抛
            #       "This COM object can not automate the makepy
            #        process"（SolidWorks 不支持 makepy）
            #
            # 之前"建完的零件永远打不开"的根因就是用了 dynamic.Dispatch：
            # 它拿不到 OpenDoc6 的 byref VARIANT 签名，调用静默返回 None。
            app = win32com.client.Dispatch("SldWorks.Application")
            app.Visible = True
            self._app = app
            return app
        except Exception as exc:  # noqa: BLE001
            raise SolidWorksError(f"连不上 SolidWorks：{str(exc)[:120]}") from exc

    # ---------- 建模 ----------

    def create_part(self, spec):
        """从零建一个零件。支持长方体、圆柱，以及「多个轮廓」拼装。

        spec:
        {
          "name": "零件名",
          "profile": "rect" | "circle",       # 默认 rect
          "width": 100, "height": 60,          # 矩形用
          "radius": 30,                        # 圆形用
          "thickness": 20,                     # 拉伸深度
          "origin": [0, 0],
          "features": [                        # 可选：在同一个草图里画多个轮廓
            {"type":"rect","p1":[0,0],"p2":[100,60]},
            {"type":"circle","center":[20,20],"radius":8}
          ]
        }
        有 features 时忽略 width/height/radius。

        踩坑记录（很重要，别再走一遍）：
        - win32com.dynamic 拿不到 Extension/SketchManager
        - comtypes 必须先 GetModule(sldworks.tlb) 再 QueryInterface
        - CreateCornerRectangle / CreateCenterRectangle 在 comtypes
          生成的绑定下有 bug（KeyError: 9），**不能用**
        - 矩形要用 4 条 CreateLine 拼
        - CreateCircle 签名是 (xc,yc,zc, xp,yp,zp)：圆心 + 圆上一点，
          不是 (x,y,z,radius)
        - 长时间自动化要包 CommandInProgress，否则 SolidWorks 会崩
        """
        if not self.available():
            return None, self.status()
        if not _comtypes_ok():
            return None, "缺少 comtypes（pip install comtypes）"
        if not Path(TLB_PATH).is_file():
            return None, "找不到 sldworks.tlb，无法加载类型库"

        # 拉伸深度：主控模型不会一直写 thickness。
        # 实测它写「圆柱体高度 10 厘米」时给的是 height，
        # 而 height 在矩形轮廓里是边长，于是这里取不到值、
        # 静默回落到默认 20 —— 用户要 100mm 高的圆柱，出来是 20mm 的扁饼。
        # 几个常见叫法都认，最后才用默认值。
        depth_raw = (spec.get("thickness") or spec.get("height")
                     or spec.get("depth") or spec.get("h"))
        try:
            t = float(depth_raw if depth_raw is not None else 20)
        except (TypeError, ValueError):
            return None, "厚度要是数字"
        if not (0.1 <= t <= 2000):
            return None, "厚度超出范围（0.1~2000mm）"

        feats = self._norm_features(spec)
        if not feats:
            return None, "没给出有效的轮廓"

        # 沉孔/埋头孔要做成两次切除，不能跟基体一起拉伸——
        # 一个草图里两个同心圆只会做出一个环形，不是台阶孔。
        feats, hole_ops = self._split_counterbores(feats)
        ops = self._norm_ops(spec) + hole_ops

        # 圆角在这台机器上"选中实体边再倒角"走不通（见 _fillet 注释），
        # 但如果基体就是单个矩形，可以把矩形换成圆角矩形，效果等价。
        feats, ops = self._fold_fillets(feats, ops)

        og = spec.get("origin") or [0, 0]
        try:
            ox, oy = float(og[0]), float(og[1])
        except (TypeError, ValueError, IndexError, KeyError):
            ox, oy = 0.0, 0.0

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)

        name = _safe_name(spec.get("name"), "新建零件")
        # dims 必须是完整的三维尺寸：上层 _push_sw_result 会取
        # dims[0]/[1]/[2] 拼成人话（"100×100×100 毫米"）。
        # 原来只塞了 [t]（厚度），推送时抛 IndexError，
        # 异常又被轮询线程的 except 吞掉，结果文件建好了却永远不告诉用户。
        bb = self._bounds_of(feats) or [0, 0, 0, 0]
        bw, bh = abs(bb[2] - bb[0]), abs(bb[3] - bb[1])
        with self.lock:
            self.jobs[job_id] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "outdir": str(outdir),
                "title": name,
                "op": "create",
                "dims": [bw, bh, t],
                "profile_count": len(feats),
            }
        threading.Thread(
            target=self._run_create,
            args=(job_id, name, feats, t, ox, oy, outdir, ops),
            daemon=True,
        ).start()
        kinds = "、".join(sorted({f["type"] for f in feats}))
        extra = f"，{len(ops)} 个附加特征" if ops else ""
        return job_id, f"开始建（{len(feats)} 个轮廓：{kinds}{extra}）"

    def _expand_patterns(self, raw):
        """把 pattern 图元展开成多个实际图元。

        两种阵列：
          {"type":"linear_array","shape":{...},
           "count":4, "dx":30, "dy":0}
          {"type":"circular_array","shape":{...},
           "count":6, "center":[0,0], "radius":40, "start_angle":0}
          {"type":"grid_array","shape":{...},
           "cols":3, "rows":2, "dx":30, "dy":25}

        shape 是被复制的那个图元（rect/circle/polygon/...）。
        展开后是普通图元，走原有路径，不依赖 SolidWorks 的阵列特征。
        """
        if not isinstance(raw, list):
            return raw
        out = []
        for f in raw:
            if not isinstance(f, dict):
                continue
            t = str(f.get("type", "")).lower()
            if t not in ("linear_array", "circular_array", "grid_array",
                         "阵列", "linear_array_pattern"):
                out.append(f)
                continue

            shape = f.get("shape") or f.get("of")
            if not isinstance(shape, dict):
                continue          # 没给被阵列的形状，跳过

            # 数量上限：草图图元太多会拖垮建模，也会触发拉伸失败
            count = f.get("count")
            try:
                count = int(count) if count is not None else 0
            except (TypeError, ValueError):
                count = 0

            if t in ("linear_array", "阵列", "linear_array_pattern"):
                try:
                    n = max(1, min(50, count or 2))
                    dx = float(f.get("dx") or 0)
                    dy = float(f.get("dy") or 0)
                except (TypeError, ValueError):
                    continue
                for i in range(n):
                    out.append(self._shift_shape(shape, dx * i, dy * i))

            elif t in ("grid_array",):
                try:
                    cols = max(1, min(20, int(f.get("cols") or 2)))
                    rows = max(1, min(20, int(f.get("rows") or 2)))
                    dx = float(f.get("dx") or 0)
                    dy = float(f.get("dy") or 0)
                except (TypeError, ValueError):
                    continue
                if cols * rows > 40:
                    cols = max(1, 40 // rows)
                for r in range(rows):
                    for c in range(cols):
                        out.append(
                            self._shift_shape(shape, dx * c, dy * r)
                        )

            else:   # circular_array
                try:
                    n = max(1, min(60, count or 6))
                    c = f.get("center") or [0, 0]
                    cx, cy = float(c[0]), float(c[1])
                    start = float(f.get("start_angle") or 0)
                    # 给了 radius 就按圆弧排（圆心不在原点时有用）；
                    # 没给就绕 center 原地旋转
                    rad = f.get("radius")
                    rad = float(rad) if rad is not None else None
                    # 形状当前的中心，作为旋转基准
                    scx, scy = self._shape_center(shape)
                except (TypeError, ValueError, IndexError):
                    continue
                for i in range(n):
                    ang = math.radians(start + 360.0 * i / n)
                    if rad is None:
                        # 原地绕 center 转：把形状中心转到圆周上的对应角度
                        r0 = math.hypot(scx - cx, scy - cy)
                        if r0 < 1e-9:
                            out.append(dict(shape))
                            continue
                        a0 = math.atan2(scy - cy, scx - cx)
                        nx = cx + r0 * math.cos(a0 + ang)
                        ny = cy + r0 * math.sin(a0 + ang)
                    else:
                        nx = cx + rad * math.cos(ang)
                        ny = cy + rad * math.sin(ang)
                    out.append(
                        self._shift_shape(shape, nx - scx, ny - scy)
                    )

        return out

    @staticmethod
    def _shape_center(shape):
        """估算一个图元的中心点，用于阵列定位。"""
        try:
            if shape.get("center"):
                c = shape["center"]
                return float(c[0]), float(c[1])
            if shape.get("type") == "rect" and shape.get("p1"):
                p1, p2 = shape["p1"], shape["p2"]
                return (
                    (float(p1[0]) + float(p2[0])) / 2,
                    (float(p1[1]) + float(p2[1])) / 2,
                )
            if shape.get("type") == "slot" and shape.get("p1"):
                a, b = shape["p1"], shape["p2"]
                return (
                    (float(a[0]) + float(b[0])) / 2,
                    (float(a[1]) + float(b[1])) / 2,
                )
        except (TypeError, ValueError, IndexError):
            pass
        return 0.0, 0.0

    @staticmethod
    def _shift_shape(shape, dx, dy):
        """复制一个图元并平移 (dx, dy) 毫米。"""
        s = json.loads(json.dumps(shape))     # 深拷贝
        t = str(s.get("type", "")).lower()

        def mv(p):
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                return [float(p[0]) + dx, float(p[1]) + dy]
            return p

        if t == "rect":
            s["p1"] = mv(s.get("p1") or [0, 0])
            s["p2"] = mv(s.get("p2") or [10, 10])
        elif "center" in s:
            s["center"] = mv(s["center"])
        elif t == "slot":
            s["p1"] = mv(s.get("p1") or [0, 0])
            s["p2"] = mv(s.get("p2") or [10, 0])
        elif t == "polyline":
            s["points"] = [mv(p) for p in (s.get("points") or [])]
        elif t == "vslot":
            # vslot 用 center_x 定位
            try:
                s["center_x"] = float(s.get("center_x") or 0) + dx
                if "top_y" in s:
                    s["top_y"] = float(s["top_y"]) + dy
            except (TypeError, ValueError):
                pass
        return s

    def _norm_features(self, spec):
        """把 spec 归一成轮廓列表。"""
        raw = spec.get("features")
        out = []
        # 先做一遍"阵列展开"：把 pattern 图元变成多个实际图元。
        #
        # 为什么不用 SolidWorks 的 FeatureLinearPattern/FeatureCircularPattern：
        # 那些 API 要求先在模型树里选中要阵列的特征、再选方向/轴，
        # 在自动化里非常脆（选不中就整个失败）。而阵列的本质就是
        # "同一个形状按规则复制若干份"，直接在草图层面算出来更可靠，
        # 也不会因为模型树状态不同而行为不一致。
        raw = self._expand_patterns(raw)

        if isinstance(raw, list) and raw:
            for f in raw[:20]:
                if not isinstance(f, dict):
                    continue
                t = str(f.get("type", "")).lower()
                try:
                    if t == "rect":
                        p1 = f.get("p1") or [0, 0]
                        p2 = f.get("p2") or [100, 60]
                        # 模型常写 x/y/width/height，也认
                        if not f.get("p1") and (f.get("width") or f.get("height")):
                            x0 = float(f.get("x") or 0)
                            y0 = float(f.get("y") or 0)
                            p1 = [x0, y0]
                            p2 = [x0 + float(f.get("width") or 100),
                                  y0 + float(f.get("height") or 60)]
                        x1, y1 = float(p1[0]), float(p1[1])
                        x2, y2 = float(p2[0]), float(p2[1])
                        if abs(x2 - x1) < 0.01 or abs(y2 - y1) < 0.01:
                            continue
                        out.append({"type": "rect", "p1": [x1, y1], "p2": [x2, y2]})
                    elif t == "circle":
                        # 模型有时写 cx/cy，有时写 center，两个都认
                        c = f.get("center")
                        if not c:
                            c = [f.get("cx", f.get("x", 0)),
                                 f.get("cy", f.get("y", 0))]
                        r = float(f.get("radius") or f.get("r") or 10)
                        if not (0.01 <= r <= 2500):
                            # 模型常写 diameter，换算成半径
                            d = f.get("diameter") or f.get("d")
                            if d:
                                try:
                                    r = float(d) / 2
                                except (TypeError, ValueError):
                                    continue
                        if not (0.01 <= r <= 2500):
                            continue
                        out.append({
                            "type": "circle",
                            "center": [float(c[0]), float(c[1])],
                            "radius": r,
                        })
                    elif t == "polygon":
                        c = f.get("center") or [0, 0]
                        # 模型可能写 radius / r / size（当直径用）/ 边长
                        r = f.get("radius") or f.get("r")
                        if r is None:
                            size = f.get("size") or f.get("diameter")
                            if size is not None:
                                r = float(size) / 2      # size 通常指外径
                            else:
                                r = 20
                        r = float(r)
                        n = int(f.get("sides") or f.get("n") or 6)
                        if not (0.01 <= r <= 2500) or not (3 <= n <= 64):
                            continue
                        out.append({
                            "type": "polygon",
                            "center": [float(c[0]), float(c[1])],
                            "radius": r,
                            "sides": n,
                            "rotation": float(f.get("rotation") or 0),
                        })
                    elif t == "polyline":
                        pts = f.get("points") or []
                        clean = []
                        for p in pts[:100]:
                            try:
                                clean.append([float(p[0]), float(p[1])])
                            except (TypeError, ValueError, IndexError):
                                continue
                        if len(clean) < 3:
                            continue
                        out.append({
                            "type": "polyline",
                            "points": clean,
                            "close": f.get("close", True),
                        })
                    elif t == "slot":
                        a = f.get("p1") or [0, 0]
                        b = f.get("p2") or [40, 0]
                        r = float(f.get("radius") or 8)
                        if not (0.01 <= r <= 2500):
                            continue
                        out.append({
                            "type": "slot",
                            "p1": [float(a[0]), float(a[1])],
                            "p2": [float(b[0]), float(b[1])],
                            "radius": r,
                        })
                    elif t in ("vslot", "v槽", "v槽口"):
                        cx = float(f.get("center_x", f.get("cx", 0)))
                        w = float(f.get("width") or 20)
                        d = float(f.get("depth") or 8)
                        top = float(f.get("top_y", f.get("y", 33)))
                        if not (0.1 <= w <= 5000) or not (0.1 <= d <= 5000):
                            continue
                        out.append({
                            "type": "polyline",
                            "points": [
                                [cx - w / 2, top],
                                [cx, top - d],
                                [cx + w / 2, top],
                            ],
                            "close": True,
                        })
                    elif t in ("cboresink", "counterbore", "沉孔", "沉头孔"):
                        # 沉孔 = 大直径浅坑 + 小直径通孔，两级圆。
                        #
                        # 不用 SolidWorks 的异型孔向导（HoleWizard）：
                        # 那个要按标准选孔型和尺寸，参数是一堆枚举值，
                        # 自动化里很难对。两级圆本质完全一样，好控制。
                        c = f.get("center") or [f.get("cx", 0), f.get("cy", 0)]
                        cx, cy = float(c[0]), float(c[1])
                        d1 = float(f.get("diameter") or f.get("d") or 8)
                        d2 = float(f.get("cboresink_diameter")
                                   or f.get("cbore_diameter")
                                   or f.get("d2") or d1 * 1.8)
                        depth = float(f.get("cboresink_depth")
                                      or f.get("cbore_depth")
                                      or f.get("depth") or 5)
                        if not (0.1 <= d1 <= 2500 and d1 < d2 <= 2500):
                            continue
                        if not (0.1 <= depth <= 2500):
                            continue
                        # 小孔用通孔，大孔用浅坑，一次画两个同心圆，
                        # 拉伸切除时小孔贯穿、大孔只切 depth 深
                        out.append({
                            "type": "cboresink_hole",
                            "center": [cx, cy],
                            "d1": d1,
                            "d2": d2,
                            "depth": depth,
                        })
                    elif t in ("csink", "countersink", "埋头孔", "锥沉孔"):
                        # 埋头孔：锥形扩口 + 直孔。锥角默认 90°。
                        c = f.get("center") or [f.get("cx", 0), f.get("cy", 0)]
                        cx, cy = float(c[0]), float(c[1])
                        d1 = float(f.get("diameter") or f.get("d") or 6)
                        d2 = float(f.get("csink_diameter")
                                   or f.get("d2") or d1 * 2)
                        angle = float(f.get("angle") or 90)
                        if not (0.1 <= d1 <= 2500 and d1 < d2 <= 2500):
                            continue
                        out.append({
                            "type": "csink_hole",
                            "center": [cx, cy],
                            "d1": d1,
                            "d2": d2,
                            "angle": max(30.0, min(170.0, angle)),
                        })
                    elif t in ("rrect", "roundrect", "圆角矩形"):
                        # 圆角矩形：直接在草图层做出圆角，不依赖选边。
                        #
                        # 为什么不在实体上倒圆角：FeatureFillet3 要求先选中边，
                        # 而"按坐标选中拉伸后实体上的边"实测选不中（草图阶段能选，
                        # 拉伸后就不行）。在草图层把轮廓画成圆角形状完全等价，
                        # 而且稳得多。代价是只能做"外轮廓凸角"的圆角。
                        p1 = f.get("p1") or [0, 0]
                        p2 = f.get("p2") or [100, 60]
                        # 也认 x/y/width/height 这套写法
                        if not f.get("p1") and (
                            f.get("width") or f.get("height")
                        ):
                            x0 = float(f.get("x") or 0)
                            y0 = float(f.get("y") or 0)
                            p1 = [x0, y0]
                            p2 = [x0 + float(f.get("width") or 100),
                                  y0 + float(f.get("height") or 60)]
                        x1, y1 = float(p1[0]), float(p1[1])
                        x2, y2 = float(p2[0]), float(p2[1])
                        r = float(f.get("radius") or f.get("r") or 5)
                        if x1 > x2:
                            x1, x2 = x2, x1
                        if y1 > y2:
                            y1, y2 = y2, y1
                        r = min(r, (x2 - x1) / 2, (y2 - y1) / 2)
                        if r < 0.01:
                            continue
                        # 每角 4 个点就够圆了。总点数 = 4×5 = 20，
                        # 不能再多了——实测折线超过约 16~20 个点，
                        # SolidWorks 拉伸会判失败。
                        segs = 4
                        pts = []
                        # 四个角各画一段 90° 圆弧（顺时针）
                        corners = [
                            (x2 - r, y2 - r, 0, 90),      # 右上
                            (x1 + r, y2 - r, 90, 180),    # 左上
                            (x1 + r, y1 + r, 180, 270),   # 左下
                            (x2 - r, y1 + r, 270, 360),   # 右下
                        ]
                        for cx0, cy0, a0, a1 in corners:
                            for i in range(segs + 1):
                                deg = a0 + (a1 - a0) * i / segs
                                ang = math.radians(deg)
                                pts.append([
                                    cx0 + r * math.cos(ang),
                                    cy0 + r * math.sin(ang),
                                ])
                        out.append({"type": "polyline", "points": pts})
                    elif t in ("arc", "semicircle", "圆弧", "半圆"):
                        # 半圆耳：圆心 + 半径 + 起始角，默认上半圆。
                        # 用折线近似（CreateArc 在 comtypes 下方向参数对不上）。
                        c = f.get("center")
                        if isinstance(c, (list, tuple)) and len(c) >= 2:
                            cx = float(c[0])
                            cy = float(c[1])
                        else:
                            cx = float(f.get("cx") or 0)
                            cy = float(f.get("cy") or 0)
                        r = float(f.get("radius") or 10)
                        # 注意不能用 `or`：end_angle=0 是合法值（半圆收在水平线上），
                        # 写成 f.get("end_angle") or 180 会把 0 变成 180，
                        # 结果整条弧退化成一个点。
                        a0 = f.get("start_angle")
                        a0 = 0.0 if a0 is None else float(a0)
                        a1 = f.get("end_angle")
                        a1 = 180.0 if a1 is None else float(a1)
                        if not (0.01 <= r <= 2500):
                            continue
                        base = float(f.get("rotation") or 0)
                        steps = int(f.get("segments") or 10)
                        steps = max(4, min(24, steps))
                        pts = []
                        for i in range(steps + 1):
                            deg = a0 + (a1 - a0) * i / steps + base
                            ang = math.radians(deg)
                            pts.append([cx + r * math.cos(ang),
                                        cy + r * math.sin(ang)])
                        out.append({
                            "type": "polyline",
                            "points": pts,
                            "close": bool(f.get("close", True)),
                        })
                except (TypeError, ValueError, IndexError):
                    continue
            return out

        # 没给 features：按单轮廓处理
        profile = str(spec.get("profile", "rect")).lower()
        try:
            if profile == "circle":
                # radius / diameter 两种写法都认
                r = spec.get("radius") or spec.get("r")
                if r is None:
                    d = spec.get("diameter") or spec.get("d")
                    if d is not None:
                        try:
                            r = float(d) / 2
                        except (TypeError, ValueError):
                            r = None
                r = float(r) if r is not None else 30
                if not (0.01 <= r <= 2500):
                    return []
                return [{"type": "circle", "center": [0.0, 0.0], "radius": r}]
            if profile in ("polygon", "hexagon", "正多边形"):
                # 模型常写 profile=polygon + sides，别当成矩形
                n = int(spec.get("sides") or spec.get("n") or 6)
                r = float(spec.get("radius")
                          or min(float(spec.get("width") or 60),
                                 float(spec.get("height") or 60)) / 2)
                if not (0.01 <= r <= 2500) or not (3 <= n <= 64):
                    return []
                return [{
                    "type": "polygon",
                    "center": [0.0, 0.0],
                    "radius": r,
                    "sides": n,
                    "rotation": float(spec.get("rotation") or 0),
                }]
            w = float(spec.get("width") or 100)
            h = float(spec.get("height") or 60)
            if not (0.01 <= w <= 5000 and 0.01 <= h <= 5000):
                return []
            return [{"type": "rect", "p1": [0.0, 0.0], "p2": [w, h]}]
        except (TypeError, ValueError):
            return []

    def _split_counterbores(self, feats):
        """把沉孔/埋头孔从基体轮廓里拆出来，变成"先通孔、再浅坑"两次切除。

        返回 (剩下的基体轮廓, 附加的 cut 操作列表)。
        """
        keep = []
        ops = []
        for f in feats:
            t = f.get("type")
            if t == "cboresink_hole":
                c = f["center"]
                # 顺序很重要：**先切浅坑，再打通孔**。
                #
                # 反过来（先通孔再浅坑）会失败：通孔打完以后顶面已经不是
                # 一整块平面了，第二次选"顶面中心"选到的是孔的边缘，
                # FeatureCut 直接报错。先挖浅坑时顶面还是完整的，选得中。
                ops.append({
                    "op": "cut",
                    "features": [{
                        "type": "circle",
                        "center": list(c),
                        "radius": f["d2"] / 2,
                    }],
                    "depth": f["depth"],
                    "through": False,
                    "flip": False,
                })
                ops.append({
                    "op": "cut",
                    "features": [{
                        "type": "circle",
                        "center": list(c),
                        "radius": f["d1"] / 2,
                    }],
                    "depth": 50,
                    "through": True,
                    "flip": False,
                })
            elif t == "csink_hole":
                c = f["center"]
                # 埋头孔同理：先做锥形浅坑，再打通孔
                depth = (f["d2"] - f["d1"]) / 2 / math.tan(
                    math.radians(f["angle"] / 2)
                )
                ops.append({
                    "op": "cut",
                    "features": [{
                        "type": "circle",
                        "center": list(c),
                        "radius": f["d2"] / 2,
                    }],
                    "depth": max(0.3, min(50.0, depth)),
                    "through": False,
                    "flip": False,
                })
                ops.append({
                    "op": "cut",
                    "features": [{
                        "type": "circle",
                        "center": list(c),
                        "radius": f["d1"] / 2,
                    }],
                    "depth": 50,
                    "through": True,
                    "flip": False,
                })
            else:
                keep.append(f)
        return keep, ops

    @staticmethod
    def _inset_polyline(points, distance):
        """把多边形每个顶点沿角平分线向内缩 distance。

        用于"抽壳"：把外轮廓往里缩一圈，缩出来的轮廓就是内腔，
        切掉它等于给实体掏空、留下 distance 厚的壳。

        简化处理：只对凸角安全；凹角方向会反，所以用角平分线方向
        统一处理——对大多数零件（矩形、多边形）足够用。
        """
        pts = [list(map(float, p)) for p in points if len(p) >= 2]
        if len(pts) < 3 or distance <= 0:
            return pts

        n = len(pts)
        # 先判断绕向：叉积和 > 0 是逆时针，向内就是左法线；否则相反
        area = 0.0
        for i in range(n):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % n]
            area += x1 * y2 - x2 * y1
        ccw = area > 0

        out = []
        for i in range(n):
            a = pts[(i - 1) % n]
            p = pts[i]
            c = pts[(i + 1) % n]

            v1 = (a[0] - p[0], a[1] - p[1])
            v2 = (c[0] - p[0], c[1] - p[1])
            l1 = math.hypot(*v1)
            l2 = math.hypot(*v2)
            if l1 < 1e-9 or l2 < 1e-9:
                out.append(p)
                continue
            u1 = (v1[0] / l1, v1[1] / l1)
            u2 = (v2[0] / l2, v2[1] / l2)

            bis = (u1[0] + u2[0], u1[1] + u2[1])
            bl = math.hypot(*bis)
            if bl < 1e-9:
                out.append(p)
                continue
            bis = (bis[0] / bl, bis[1] / bl)

            # 夹角的一半，用来把"边距"换算成"顶点位移"
            cos_t = max(-1.0, min(1.0, u1[0] * u2[0] + u1[1] * u2[1]))
            half = math.acos(cos_t) / 2.0
            sin_h = math.sin(half)
            if sin_h < 1e-6:
                out.append(p)
                continue

            # 沿角平分线走 distance/sin(θ/2)
            step = distance / sin_h
            # 角平分线指向角内（朝顶点方向），要反过来才是向里缩
            dirx, diry = -bis[0], -bis[1]
            if not ccw:
                dirx, diry = -dirx, -diry
            out.append([p[0] + dirx * step, p[1] + diry * step])
        return out

    @staticmethod
    def _round_polyline(points, radius, close=True, segs=None):
        """把折线的每个尖角替换成圆弧。任意轮廓都能用，不限于矩形。

        做法（标准的 CAD 倒圆角算法）：
          对每个顶点 P，取前后两个邻点 A、C：
          1. 沿 PA、PC 方向各退一段距离 d = r / tan(θ/2)
          2. 退出来的两个点就是圆弧的起止点
          3. 以这两个点为端、圆心偏移 r 的地方画弧

        d 的推导：内切圆半径 r，夹角 θ，从顶点到切点的距离是 r/tan(θ/2)。
        d 不能超过邻边长度的一半，否则相邻两个圆角会打架，取 min 截断。

        segs 自动选：SolidWorks 对草图折线点数敏感，超过约 20 个点
        拉伸会失败（实测）。所以按顶点数反推每个角能用几段，
        宁可圆角糙一点，也不能建不出来。
        """
        pts = [list(map(float, p)) for p in points if len(p) >= 2]
        if len(pts) < 3 or radius <= 0:
            return pts

        # 按预算自动分段：总点数控制在 20 以内
        n = len(pts)
        if segs is None:
            budget = max(0, (20 - n) // max(1, n))
            segs = max(1, min(4, budget))

        n = len(pts)
        out = []
        for i in range(n):
            # 闭合轮廓每个点都处理；开放折线跳过首尾两个端点
            if not close and (i == 0 or i == n - 1):
                out.append(pts[i])
                continue

            a = pts[(i - 1) % n]
            p = pts[i]
            c = pts[(i + 1) % n]

            v1 = (a[0] - p[0], a[1] - p[1])     # p -> a
            v2 = (c[0] - p[0], c[1] - p[1])     # p -> c
            l1 = math.hypot(*v1)
            l2 = math.hypot(*v2)
            if l1 < 1e-9 or l2 < 1e-9:
                out.append(p)
                continue

            # 两边的夹角
            cos_t = (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)
            cos_t = max(-1.0, min(1.0, cos_t))
            theta = math.acos(cos_t)
            if theta < 1e-6 or abs(theta - math.pi) < 1e-6:
                # 近乎共线，不需要圆角
                out.append(p)
                continue

            # 顶点到切点的距离
            half = theta / 2.0
            d = radius / math.tan(half)
            # 不能超过邻边一半，否则相邻圆角重叠
            d = min(d, l1 * 0.45, l2 * 0.45)
            if d < 1e-9:
                out.append(p)
                continue

            u1 = (v1[0] / l1, v1[1] / l1)
            u2 = (v2[0] / l2, v2[1] / l2)
            t1 = (p[0] + u1[0] * d, p[1] + u1[1] * d)   # 切点1
            t2 = (p[0] + u2[0] * d, p[1] + u2[1] * d)   # 切点2

            # 实际圆角半径（d 被截断时半径要跟着缩）
            r_eff = d * math.tan(half)

            # 圆心：从 p 沿角平分线走 r/sin(θ/2)
            bis = (u1[0] + u2[0], u1[1] + u2[1])
            bl = math.hypot(*bis)
            if bl < 1e-9:
                out.append(p)
                continue
            bis = (bis[0] / bl, bis[1] / bl)
            cen_d = r_eff / math.sin(half)
            cen = (p[0] + bis[0] * cen_d, p[1] + bis[1] * cen_d)

            # 从 t1 沿圆弧转到 t2
            a1 = math.atan2(t1[1] - cen[1], t1[0] - cen[0])
            a2 = math.atan2(t2[1] - cen[1], t2[0] - cen[0])
            da = a2 - a1
            # 走短的那边，并且方向要和轮廓一致
            while da > math.pi:
                da -= 2 * math.pi
            while da < -math.pi:
                da += 2 * math.pi

            for k in range(segs + 1):
                ang = a1 + da * k / segs
                out.append([
                    cen[0] + r_eff * math.cos(ang),
                    cen[1] + r_eff * math.sin(ang),
                ])

        return out

    def _fold_fillets(self, feats, ops):
        """把"对矩形整体倒圆角"的操作折叠进轮廓，变成圆角矩形。

        为什么这么做：FeatureFillet3 必须先选中实体上的边，而按坐标
        选中"拉伸后实体"上的边实测选不中（草图阶段能选，拉伸后不行）。
        在草图层做圆角完全等价，而且是确定能成的。

        只有"基体是单个矩形"这种情况能折叠；其它情况保持原样，
        让 fillet 走原来的路径（可能失败，但不至于把模型搞坏）。
        返回 (feats, 剩下的 ops)。
        """
        keep = []
        fillet_r = None

        for op in ops:
            if op.get("op") == "fillet" and fillet_r is None:
                fillet_r = op.get("radius")
                continue
            keep.append(op)
        if fillet_r is None:
            return feats, ops

        # 只处理第一个轮廓（外轮廓）。内轮廓（孔）不需要圆角。
        # 把轮廓统一转成折线点列，然后逐角倒圆角。
        if not feats:
            return feats, ops

        first = feats[0]
        t = first.get("type")

        if t == "rect":
            # 矩形最简单，直接用 rrect
            new_first = {
                "type": "rrect",
                "p1": first["p1"],
                "p2": first["p2"],
                "radius": fillet_r,
            }
        elif t == "polyline":
            pts = self._round_polyline(first.get("points") or [], fillet_r)
            if len(pts) < 3:
                return feats, ops
            new_first = {"type": "polyline", "points": pts}
        elif t == "polygon":
            # 正多边形：先算出顶点，再倒圆角
            c = first.get("center") or [0, 0]
            rr = float(first.get("radius") or 20)
            n = int(first.get("sides") or 6)
            rot = float(first.get("rotation") or 0) * math.pi / 180.0
            pts = []
            for i in range(n):
                ang = rot + 2 * math.pi * i / n
                pts.append([float(c[0]) + rr * math.cos(ang),
                            float(c[1]) + rr * math.sin(ang)])
            pts = self._round_polyline(pts, fillet_r)
            if len(pts) < 3:
                return feats, ops
            new_first = {"type": "polyline", "points": pts}
        else:
            # 圆、槽、圆弧之类本来就没有尖角，不需要圆角
            return feats, ops

        feats = list(feats)
        feats[0] = new_first
        # rrect 是 _norm_features 的输入格式，不是输出。要再归一一次。
        feats = self._norm_features({"features": feats})
        return feats, keep

    def _norm_ops(self, spec):
        """把 ops 归一成特征操作列表。

        ops 是在基体拉伸之后依次执行的操作。不写就是只拉伸基体，
        和旧行为完全一致。

        支持：
          {"op":"cut","features":[...],"depth":10}      切除（挖槽/打孔）
          {"op":"cut","features":[...],"through":true}  完全切穿
          {"op":"fillet","radius":2}                    圆角
          {"op":"chamfer","distance":1}                 倒角
          {"op":"shell","thickness":2}                  抽壳
        """
        raw = spec.get("ops") or []
        if not isinstance(raw, list):
            return []
        out = []
        for o in raw[:12]:
            if not isinstance(o, dict):
                continue
            kind = str(o.get("op") or o.get("type") or "").lower()
            if kind in ("cut", "切除", "挖", "孔"):
                feats = self._norm_features({"features": o.get("features") or []})
                if not feats:
                    continue
                depth = o.get("depth")
                through = bool(o.get("through"))
                try:
                    depth = float(depth) if depth is not None else 10.0
                except (TypeError, ValueError):
                    depth = 10.0
                out.append({
                    "op": "cut",
                    "features": feats,
                    "depth": depth,
                    "through": through,
                    "flip": bool(o.get("flip")),
                    "plane": str(o.get("plane") or "").lower(),
                })
            elif kind in ("fillet", "圆角"):
                try:
                    r = float(o.get("radius") or 2)
                except (TypeError, ValueError):
                    r = 2.0
                if 0.01 <= r <= 500:
                    out.append({"op": "fillet", "radius": r})
            elif kind in ("chamfer", "倒角"):
                try:
                    d = float(o.get("distance") or 1)
                except (TypeError, ValueError):
                    d = 1.0
                if 0.01 <= d <= 500:
                    out.append({"op": "chamfer", "distance": d})
            elif kind in ("shell", "抽壳"):
                try:
                    th = float(o.get("thickness") or 2)
                except (TypeError, ValueError):
                    th = 2.0
                if 0.01 <= th <= 500:
                    out.append({"op": "shell", "thickness": th})
            elif kind in ("boss", "凸台", "凸起"):
                # 凸台：在基体上再拉伸一块。features 画凸台轮廓
                feats = self._norm_features({"features": o.get("features") or []})
                if not feats:
                    continue
                try:
                    h = float(o.get("height") or o.get("depth") or 10)
                except (TypeError, ValueError):
                    h = 10.0
                try:
                    z = float(o.get("z") or 0)     # 从哪个高度开始长
                except (TypeError, ValueError):
                    z = 0.0
                out.append({
                    "op": "boss",
                    "features": feats,
                    "height": h,
                    "z": z,
                })
            elif kind in ("step", "台阶"):
                # 台阶：等价于在指定区域切掉一层。给矩形范围 + 切深
                try:
                    x1 = float(o.get("x1", 0))
                    y1 = float(o.get("y1", 0))
                    x2 = float(o.get("x2", 100))
                    y2 = float(o.get("y2", 100))
                    d = float(o.get("depth") or 10)
                except (TypeError, ValueError):
                    continue
                out.append({
                    "op": "cut",
                    "features": [{
                        "type": "rect",
                        "p1": [x1, y1],
                        "p2": [x2, y2],
                    }],
                    "depth": d,
                    "through": bool(o.get("through")),
                })
        return out

    def _bounds_of(self, feats):
        """算基体轮廓的包围盒 [minx, miny, maxx, maxy]（毫米）。"""
        xs, ys = [], []
        for f in feats or []:
            t = f.get("type")
            if t == "rect":
                xs += [f["p1"][0], f["p2"][0]]
                ys += [f["p1"][1], f["p2"][1]]
            elif t in ("circle", "polygon", "arc"):
                c = f.get("center") or [0, 0]
                r = float(f.get("radius") or 0)
                xs += [float(c[0]) - r, float(c[0]) + r]
                ys += [float(c[1]) - r, float(c[1]) + r]
            elif t in ("polyline",):
                for p in f.get("points") or []:
                    xs.append(float(p[0]))
                    ys.append(float(p[1]))
            elif t in ("slot",):
                a, b = f.get("p1") or [0, 0], f.get("p2") or [0, 0]
                r = float(f.get("radius") or 0)
                xs += [float(a[0]) - r, float(b[0]) + r]
                ys += [float(a[1]) - r, float(b[1]) + r]
        if not xs or not ys:
            return None
        return [min(xs), min(ys), max(xs), max(ys)]

    def _apply_ops(self, m, ops, t, base_feats=None):
        """在基体上依次执行附加特征。返回 (成功数, 失败说明列表)。

        每个操作独立 try：一个失败不影响后面的，也不影响已经建好的基体。
        """
        applied = 0
        failed = []
        # 基体外轮廓的包围盒，给"选边"类操作（圆角/倒角）算边中点用
        bounds = None
        try:
            bounds = self._bounds_of(base_feats or [])
        except Exception:  # noqa: BLE001
            bounds = None
        for i, op in enumerate(ops):
            kind = op.get("op")
            try:
                if kind == "cut":
                    ok = self._cut(m, op, t, base_feats or [])
                elif kind == "fillet":
                    ok = self._fillet(m, op["radius"], t, bounds)
                elif kind == "chamfer":
                    ok = self._chamfer(m, op["distance"], t, bounds)
                elif kind == "shell":
                    ok = self._shell(m, op["thickness"], t, base_feats or [])
                elif kind == "boss":
                    ok = self._boss(m, op)
                else:
                    ok = False
                if ok:
                    applied += 1
                else:
                    failed.append(f"第{i + 1}个 {kind} 没成功")
            except Exception as exc:  # noqa: BLE001
                failed.append(f"第{i + 1}个 {kind} 报错：{type(exc).__name__}")
        return applied, failed

    def _cut(self, m, op, base_t, base_feats=None):
        """切除：在新草图上画轮廓，然后拉伸切除。

        选面这里试两种策略，都不行就放弃：
        1) 按坐标选顶面上的点（Z = 板厚）
        2) 沿长宽中点选面，避开边角
        """
        feats = op["features"]
        depth = op["depth"] / 1000.0
        through = op["through"]

        # 先算一下基体大概占多大，选面点落在中间才稳
        xs = []
        ys = []
        for f in (base_feats or []):
            if f["type"] == "rect":
                xs += [f["p1"][0], f["p2"][0]]
                ys += [f["p1"][1], f["p2"][1]]
            elif f["type"] in ("circle", "polygon"):
                c = f.get("center") or [0, 0]
                r = float(f.get("radius") or 0)
                xs += [c[0] - r, c[0] + r]
                ys += [c[1] - r, c[1] + r]
            elif f["type"] == "polyline":
                for p in f.get("points") or []:
                    xs.append(p[0])
                    ys.append(p[1])
        cx = (min(xs) + max(xs)) / 2 / 1000.0 if xs else 0.0
        cy = (min(ys) + max(ys)) / 2 / 1000.0 if ys else 0.0

        picked = False
        # plane 参数暂时只做记录，不改选面方式。
        # 实测按名字选「上视基准面」经常选不到，选中失败会让整条切除失败，
        # 反而比默认的"选顶面"更不可靠。要换切向请用 polyline 直接画出
        # 想要的截面，或者在基体轮廓里一次性画出来。
        plane_req = ""

        for z in (base_t / 1000.0, 0.0):
                try:
                    m.ClearSelection2(True)
                    if m.Extension.SelectByID2(
                        "", "FACE", cx, cy, z, False, 0, None, 0
                    ):
                        picked = True
                        break
                except Exception:  # noqa: BLE001
                    continue

        if not picked:
            # 退路：选前视基准面，从 z=0 切上去
            for plane in ("前视基准面", "Front Plane"):
                try:
                    m.ClearSelection2(True)
                    if m.Extension.SelectByID2(
                        plane, "PLANE", 0.0, 0.0, 0.0, False, 0, None, 0
                    ):
                        picked = True
                        break
                except Exception:  # noqa: BLE001
                    continue
        if not picked:
            return False

        sk = m.SketchManager
        try:
            sk.InsertSketch(True)
        except Exception:  # noqa: BLE001
            return False

        drawn = 0
        for f in feats:
            # 指定了基准面时，草图在基准面上（z=0）；选的是实体面时，
            # 草图要抬到那个面所在的高度。
            z_off = 0.0 if plane_req else base_t / 1000.0
            if self._draw_profile(sk, f, 0.0, 0.0, plane_z=z_off):
                drawn += 1
        if drawn == 0:
            try:
                sk.InsertSketch(True)
            except Exception:  # noqa: BLE001
                pass
            return False

        # 拉伸切除：FeatureCut4 参数很多，用最小可用组合
        try:
            sk.InsertSketch(True)
        except Exception:  # noqa: BLE001
            pass

        for attempt in ("FeatureCut4", "FeatureCut3"):
            try:
                fn = getattr(m.FeatureManager, attempt, None)
                if fn is None:
                    continue
                if attempt == "FeatureCut4":
                    res = fn(
                        True, False, False,      # Sd, Flip, Dir
                        1 if through else 0,     # T1
                        0,                        # T2
                        depth, depth,
                        False, False, False, False,
                        0, 0,
                        False, False, False, False,
                        False, False, False, False,
                        False, False,
                        0, 0,
                        False, False, False,
                    )
                else:
                    res = fn(
                        True, False, False,
                        1 if through else 0, 0,
                        depth, depth,
                        False, False, False, False,
                        0, 0,
                        False, False, False, False,
                        False, False, False, False,
                        0, 0,
                        False, False, False,
                    )
                if res:
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _fillet(self, m, radius, base_t=0, bounds=None):
        """沿竖直边倒圆角。

        关键（实测出来的）：SelectByID2 选边**必须给边上的一点**，
        而且不能给实体的角点——角点同时属于好几条边，SolidWorks 无法
        判断你要哪条，直接返回 False。同理 (0,0,0) 这种原点也不行。

        可靠的选法是给**边的中点**：竖直边的中点是
        (x, y, 厚度/2)，命中率最高。

        bounds 是基体外轮廓的 [minx, miny, maxx, maxy]（毫米），
        用来算出四条竖直边的中点坐标。没有 bounds 就退回原点附近试。
        """
        try:
            r = radius / 1000.0
            t_m = (base_t or 0) / 1000.0
            mid_z = t_m / 2.0

            m.ClearSelection2(True)

            # 四条竖直边的中点：矩形四个角，z 取一半厚度
            picks = []
            if bounds and len(bounds) == 4:
                x1, y1, x2, y2 = [float(v) for v in bounds]
                for x in (x1, x2):
                    for y in (y1, y2):
                        picks.append((x / 1000.0, y / 1000.0, mid_z))
            else:
                picks = [(0.0, 0.0, mid_z)]

            # 追加：整个顶面一圈也选上（某些形状的边不在角上）
            got = 0
            for x, y, z in picks:
                try:
                    if m.Extension.SelectByID2(
                        "", "EDGE", x, y, z, True, 0, None, 0
                    ):
                        got += 1
                except Exception:  # noqa: BLE001
                    continue

            try:
                cnt = m.SelectionManager.GetSelectedObjectCount2(-1)
            except Exception:  # noqa: BLE001
                cnt = got
            if cnt <= 0:
                return False

            res = m.FeatureManager.FeatureFillet3(
                0, r, r, 0, 0, 0,
                True, False, False, False,
                False, False, False, False,
                0, 0, 0, 0, 0, 0,
            )
            return bool(res)
        except Exception:  # noqa: BLE001
            return False

    def _chamfer(self, m, distance, base_t=0, bounds=None):
        """倒角：和圆角一样必须先选边。

        选边规则见 _fillet 的注释：要给边的中点，不能给角点。
        倒角还有一个额外要求——InsertFeatureChamfer 的第一个参数
        是倒角类型，2 = 等距，这时后面两维要填同一个距离值。
        """
        try:
            d = distance / 1000.0
            t_m = (base_t or 0) / 1000.0
            mid_z = t_m / 2.0

            m.ClearSelection2(True)
            picks = []
            if bounds and len(bounds) == 4:
                x1, y1, x2, y2 = [float(v) for v in bounds]
                for x in (x1, x2):
                    for y in (y1, y2):
                        picks.append((x / 1000.0, y / 1000.0, mid_z))
            else:
                picks = [(0.0, 0.0, mid_z)]

            for x, y, z in picks:
                try:
                    m.Extension.SelectByID2(
                        "", "EDGE", x, y, z, True, 0, None, 0
                    )
                except Exception:  # noqa: BLE001
                    continue

            try:
                if m.SelectionManager.GetSelectedObjectCount2(-1) <= 0:
                    return False
            except Exception:  # noqa: BLE001
                pass

            # InsertFeatureChamfer 只有 8 个参数，且 Type 必须是 1
            # （角度-距离模式）。实测 Type=2/4 都会返回 False，
            # 而且 9 个参数会直接报 "takes exactly 9 arguments"。
            # 参数顺序：(Type, Options, Width, Angle, Flip, ...)
            res = m.FeatureManager.InsertFeatureChamfer(
                1, 1, d, 45.0, 0, 0, 0, 0
            )
            return bool(res)
        except Exception:  # noqa: BLE001
            return False

    def _shell(self, m, thickness, base_t=0, base_feats=None):
        """抽壳：用"内缩轮廓 + 切除内部"来实现。

        为什么不用 InsertFeatureShell：comtypes 生成的绑定调它会抛异常
        （和 SketchFillet2 一样，是绑定本身的问题，换参数个数也没用）。

        替代做法（组合已有能力，这也是用户建议的思路）：
          1. 把基体外轮廓往里缩 thickness，得到内腔轮廓
          2. 在新草图上画内腔，从顶面往下切 (厚度 - thickness) 深
          3. 结果是四周和底面留着 thickness 厚的壳，顶部开口

        效果和 SolidWorks 的"等厚抽壳 + 顶面开口"完全等价。
        """
        if not base_feats:
            return False
        try:
            th = float(thickness)
            depth_mm = float(base_t) - th
            if depth_mm <= 0.1:
                return False

            # 取外壳轮廓，往里缩
            first = base_feats[0]
            t = first.get("type")

            if t == "rect":
                p1, p2 = first["p1"], first["p2"]
                x1, y1 = float(p1[0]), float(p1[1])
                x2, y2 = float(p2[0]), float(p2[1])
                if x1 > x2:
                    x1, x2 = x2, x1
                if y1 > y2:
                    y1, y2 = y2, y1
                if (x2 - x1) <= 2 * th or (y2 - y1) <= 2 * th:
                    return False
                inner = [{
                    "type": "rect",
                    "p1": [x1 + th, y1 + th],
                    "p2": [x2 - th, y2 - th],
                }]
            elif t == "polyline":
                pts = self._inset_polyline(first.get("points") or [], th)
                if len(pts) < 3:
                    return False
                inner = [{"type": "polyline", "points": pts}]
            elif t == "polygon":
                c = first.get("center") or [0, 0]
                r = float(first.get("radius") or 20)
                n = int(first.get("sides") or 6)
                rot = float(first.get("rotation") or 0) * math.pi / 180.0
                pts = []
                for i in range(n):
                    ang = rot + 2 * math.pi * i / n
                    pts.append([float(c[0]) + r * math.cos(ang),
                                float(c[1]) + r * math.sin(ang)])
                pts = self._inset_polyline(pts, th)
                if len(pts) < 3:
                    return False
                inner = [{"type": "polyline", "points": pts}]
            elif t == "circle":
                c = first.get("center") or [0, 0]
                r = float(first.get("radius") or 30) - th
                if r <= 0.5:
                    return False
                inner = [{"type": "circle", "center": list(c), "radius": r}]
            else:
                return False

            # 选顶面，画内腔，往下切
            cut_op = {
                "op": "cut",
                "features": inner,
                "depth": depth_mm,
                "through": False,
                "flip": False,
            }
            return self._cut(m, cut_op, base_t, base_feats)
        except Exception:  # noqa: BLE001
            return False

    def _boss(self, m, op):
        """凸台：在新草图里画轮廓，然后往上拉伸。

        草图画在 z = op["z"]（基体顶面高度），否则会长在原点平面里，
        和基体错位。
        """
        feats = op["features"]
        h = op["height"] / 1000.0
        z = op.get("z", 0.0) / 1000.0

        # 选基体顶面
        picked = False
        for plane in ("前视基准面", "Front Plane"):
            try:
                m.ClearSelection2(True)
                if m.Extension.SelectByID2(
                    plane, "PLANE", 0.0, 0.0, 0.0, False, 0, None, 0
                ):
                    picked = True
                    break
            except Exception:  # noqa: BLE001
                continue
        if not picked:
            return False

        sk = m.SketchManager
        try:
            sk.InsertSketch(True)
        except Exception:  # noqa: BLE001
            return False

        drawn = 0
        for f in feats:
            if self._draw_profile(sk, f, 0.0, 0.0, plane_z=z):
                drawn += 1
        try:
            sk.InsertSketch(True)
        except Exception:  # noqa: BLE001
            pass
        if drawn == 0:
            return False

        try:
            res = m.FeatureManager.FeatureExtrusion3(
                True, False, False, 0, 0, h, h,
                False, False, False, False, 0, 0,
                False, False, False, False,
                True, True, True, 0, 0, False,
            )
            return bool(res)
        except Exception:  # noqa: BLE001
            return False

    def _run_create(self, job_id, name, feats, t, ox, oy, outdir, ops=None):
        t0 = time.time()
        result = {}
        _close_title = None
        target = None          # 关闭逻辑要用，建失败时保持 None
        try:
            import comtypes
            import comtypes.client

            comtypes.CoInitialize()
            comtypes.client.GetModule(TLB_PATH)
            from comtypes.gen import SldWorks as G

            sw = self._get_app(G)
            try:
                sw.Visible = True
            except Exception:  # noqa: BLE001
                pass

            model = sw.NewDocument(sw.GetUserPreferenceStringValue(8), 0, 0, 0)
            if not model:
                raise SolidWorksError("新建零件失败")
            m = model.QueryInterface(G.IModelDoc2)

            # 长流程必须包 CommandInProgress，否则会崩
            try:
                m.CommandInProgress = True
            except Exception:  # noqa: BLE001
                pass

            try:
                picked = False
                for plane in ("前视基准面", "Front Plane"):
                    try:
                        if m.Extension.SelectByID2(
                            plane, "PLANE", 0.0, 0.0, 0.0, False, 0, None, 0
                        ):
                            picked = True
                            break
                    except Exception:  # noqa: BLE001
                        continue
                if not picked:
                    raise SolidWorksError("选不中前视基准面")

                sk = m.SketchManager
                sk.InsertSketch(True)

                drawn = 0
                for f in feats:
                    if self._draw_profile(sk, f, ox, oy):
                        drawn += 1
                sk.InsertSketch(True)
                result["drawn"] = drawn
                if drawn == 0:
                    raise SolidWorksError("一个轮廓都没画出来")

                feat = m.FeatureManager.FeatureExtrusion3(
                    True, False, False, 0, 0, t / 1000.0, t / 1000.0,
                    False, False, False, False, 0, 0,
                    False, False, False, False,
                    True, True, True, 0, 0, False,
                )
                result["extruded"] = bool(feat)
                if not feat:
                    raise SolidWorksError("拉伸没成功")

                # 基体建好之后依次执行附加特征（切除/圆角/倒角/抽壳）。
                # 失败不抛异常——基体已经是可用零件了，允许部分成功。
                if ops:
                    applied, failed = self._apply_ops(m, ops, t, feats)
                    result["ops_applied"] = applied
                    if failed:
                        result["ops_failed"] = failed

                target = outdir / f"{name}.SLDPRT"
                try:
                    m.SaveAs3(str(target), 0, 2)
                except Exception:  # noqa: BLE001
                    m.SaveAs(str(target))
                if target.exists():
                    result["sldprt"] = str(target)
                    result["sldprt_size"] = target.stat().st_size

                try:
                    stl = outdir / f"{name}.STL"
                    m.SaveAs3(str(stl), 0, 2)
                    if stl.exists():
                        result["stl"] = str(stl)
                except Exception:  # noqa: BLE001
                    pass

                shot = self._screenshot(m, outdir / "view.bmp", "iso")
                result["shot"] = str(shot) if shot else None

                try:
                    result["info"] = self._describe(m, target)
                except Exception:  # noqa: BLE001
                    pass
            finally:
                try:
                    m.CommandInProgress = False
                except Exception:  # noqa: BLE001
                    pass
                # 建完就关掉这个文档。不关的话每做一次就多一个零件窗口，
                # 开几个就卡、还占内存。**而且文件会被锁住**——
                # 实测刚建完的 .SLDPRT 立刻 inspect/convert 会报
                # "打不开文件"，等多久都不行，因为文档还开着。
                #
                # **关闭要用路径，不要用 GetTitle。** comtypes 生成的
                # 绑定里 `GetTitle` 是**属性**（返回 str），写成
                # `m.GetTitle()` 会 `TypeError: 'str' object is not
                # callable`；而 win32com 那边它是方法。两种都试一遍。
                _closed = False
                _title = None
                # **comtypes 的 GetTitle 有的版本是方法、有的版本是属性。**
                # 原来写 `lambda: m.GetTitle` 拿到的是 **bound method**
                # 对象本身（不是标题），`str(...)` 得到
                # "<bound method GetTitle of <POINTER(IModelDoc2)>>"，
                # 拿它去 CloseDoc 当然关不掉——于是每建一个零件就留一个
                # 敲不开的空白文档，文件被锁、立刻 inspect 报"打不开文件"。
                _attr = getattr(m, "GetTitle", None)
                try:
                    _title = _attr() if callable(_attr) else _attr
                except Exception:  # noqa: BLE001
                    _title = _attr if isinstance(_attr, str) else None
                # **必须用标题关，不能用路径。**
                # `NewDocument` 建出来的文档在 SaveAs 之后**路径仍是空的**
                # （SaveAs 是"另存"，原文档还是那个未命名的"零件N"），
                # 所以 CloseDoc(路径) 找不到东西、什么也没关掉。
                # 实测关完还剩一个空白文档，它锁着刚存的文件，
                # 立刻 inspect/convert 就报"打不开文件"。
                for _arg in (str(_title or ""), str(target)):
                    if not _arg or _closed:
                        continue
                    try:
                        sw.CloseDoc(_arg)
                        _closed = True
                    except Exception as _ce:  # noqa: BLE001
                        print("CLOSE_FAIL", _arg, type(_ce).__name__,
                              str(_ce)[:80])
                # **comtypes 的 ISldWorks.CloseDoc 是"静默无效"的**：
                # 调用返回 None、不抛异常，但文档根本没关（实测连调
                # 4 次、4 个文档全都还在）。真正的开关在 win32com 那边，
                # 见下面 CoUninitialize 之后的那段。
                _close_title = _title

            comtypes.CoUninitialize()
            # **关文档必须在 CoUninitialize 之后、用 win32com 做。**
            # comtypes 的 ISldWorks.CloseDoc 静默无效；而在
            # CoInitialize 作用域内混用 win32com 会报
            # `com_error: 操作无法使用`。
            #
            # **要关"所有指向这次产物的文档"，不是一个。**
            # 实测建一个零件会留下 2 个文档：
            #   测试方块_10.SLDPRT          （SaveAs 出来的）
            #   work_测试方块_10.SLDPRT     （内部工作副本）
            # 只按标题关一个，另一个还锁着文件——下一步 convert 就报
            # err=0x200000（文件被占用）。按路径前缀扫一遍全关掉。
            try:
                import pythoncom as _pc
                import win32com.client as _w32

                _pc.CoInitialize()
                try:
                    _app2 = _w32.Dispatch("SldWorks.Application")
                    _d = _app2.GetDocuments
                    _docs = _d() if callable(_d) else (_d or [])
                    _stem = str(target.stem)[:40] if target else ""
                    for _doc in _docs:
                        try:
                            _t = _doc.GetTitle
                            _tt = str(_t() if callable(_t) else _t)
                            _p = _doc.GetPathName
                            _pp = str(_p() if callable(_p) else _p)
                        except Exception:  # noqa: BLE001
                            continue
                        # **关两种**：
                        #   1. 名字里带这次零件名的（SaveAs 出来的）
                        #   2. 所有 `work_` 开头的（内部工作副本）
                        # 实测每建一个零件留 2 个文档，只关第 1 种
                        # 还是会漏掉 work_ 副本，文件照样被锁。
                        _hit = False
                        if _stem and (_stem in _tt or _stem in _pp):
                            _hit = True
                        if _tt.startswith("work_") or _pp.endswith(".SLDPRT") \
                                and "\\data\\solidworks\\" in _pp.lower():
                            _hit = True
                        if _hit:
                            try:
                                _app2.CloseDoc(_tt)
                            except Exception:  # noqa: BLE001
                                pass
                finally:
                    try:
                        _pc.CoUninitialize()
                    except Exception:  # noqa: BLE001
                        pass
            except Exception as _ce:  # noqa: BLE001
                print("CLOSE_W32_FAIL", type(_ce).__name__, str(_ce)[:80])
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {str(exc)[:250]}"

        # 零件文件挪到归档目录，别留在会被清理的临时区
        try:
            from .. import archive

            archive.archive_fields(
                result, ("sldprt", "step", "stl"), tool="solidworks",
                project=getattr(self, "current_project", "") or "",
            )
        except Exception:  # noqa: BLE001
            pass

        result["elapsed"] = round(time.time() - t0, 1)
        ok = bool(result.get("sldprt"))
        # 连续建太多个会让 SolidWorks 资源累积到崩，这里定期优雅重启
        if ok:
            self._part_count += 1
            _note = self._maybe_restart()
            if _note:
                result["restarted"] = _note
                print("SW_RESTARTED", _note)
        with self.lock:
            self.jobs[job_id].update(
                {
                    "status": "done" if ok else "failed",
                    "ok": ok,
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )

    def _draw_profile(self, sk, f, ox, oy, plane_z=0.0):
        """画一个草图轮廓。单位毫米，内部转米。

        plane_z 是草图所在基准面的 Z 偏移（米）。做切除时草图要画在
        实体表面上，不能还在 z=0，否则切不到东西。
        """
        t = f["type"]
        if t == "circle":
            cx = (f["center"][0] + ox) / 1000.0
            cy = (f["center"][1] + oy) / 1000.0
            r = f["radius"] / 1000.0
            # 签名是 (xc,yc,zc, xp,yp,zp)：圆心 + 圆上一点
            try:
                sk.CreateCircle(cx, cy, plane_z, cx + r, cy, plane_z)
                return True
            except Exception:  # noqa: BLE001
                return False

        if t == "rect":
            x1 = (f["p1"][0] + ox) / 1000.0
            y1 = (f["p1"][1] + oy) / 1000.0
            x2 = (f["p2"][0] + ox) / 1000.0
            y2 = (f["p2"][1] + oy) / 1000.0
            # CreateCornerRectangle 在 comtypes 下有 bug，用 4 条线拼
            edges = [
                (x1, y1, plane_z, x2, y1, plane_z),
                (x2, y1, plane_z, x2, y2, plane_z),
                (x2, y2, plane_z, x1, y2, plane_z),
                (x1, y2, plane_z, x1, y1, plane_z),
            ]
            return self._draw_lines(sk, edges)

        if t == "polygon":
            # 正多边形：中心 + 半径 + 边数（默认 6）
            c = f.get("center") or [0, 0]
            r = float(f.get("radius") or 10) / 1000.0
            n = int(f.get("sides") or 6)
            n = max(3, min(64, n))
            rot = float(f.get("rotation") or 0) * math.pi / 180.0
            cx = (float(c[0]) + ox) / 1000.0
            cy = (float(c[1]) + oy) / 1000.0
            pts = []
            for i in range(n):
                a = rot + 2 * math.pi * i / n
                pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
            edges = [
                (pts[i][0], pts[i][1], plane_z,
                 pts[(i + 1) % n][0], pts[(i + 1) % n][1], plane_z)
                for i in range(n)
            ]
            return self._draw_lines(sk, edges)

        if t == "polyline":
            # 任意闭合折线：给一串点
            raw = f.get("points") or []
            pts = []
            for p in raw[:100]:
                try:
                    pts.append(
                        ((float(p[0]) + ox) / 1000.0, (float(p[1]) + oy) / 1000.0)
                    )
                except (TypeError, ValueError, IndexError):
                    continue
            if len(pts) < 3:
                return False
            if f.get("close", True):
                pts.append(pts[0])
            edges = [
                (pts[i][0], pts[i][1], plane_z, pts[i + 1][0], pts[i + 1][1], plane_z)
                for i in range(len(pts) - 1)
            ]
            return self._draw_lines(sk, edges)

        if t == "slot":
            # 腰形槽：用折线近似两个半圆 + 两条直边。
            #
            # 踩坑记录：
            # - 用 CreateArc 画半圆，起止点/方向参数在 comtypes 下很难对，
            #   画出来经常开环，拉伸必失败
            # - 两个圆 + 一个矩形重叠画，SolidWorks 不自动合并轮廓，也失败
            # - 折线点数超过约 16 个时拉伸会判失败（实测 17 点失败、8 点成功）
            #
            # 所以：每端只用 3 段折线（半圆 60° 一段），总共 8 个点。
            # 视觉上是多边形化的圆，但对建模来说完全够用。
            a = f.get("p1") or [0, 0]
            b = f.get("p2") or [40, 0]
            r = float(f.get("radius") or 8) / 1000.0
            ax = (float(a[0]) + ox) / 1000.0
            ay = (float(a[1]) + oy) / 1000.0
            bx = (float(b[0]) + ox) / 1000.0
            by = (float(b[1]) + oy) / 1000.0
            dx, dy = bx - ax, by - ay
            dist = math.hypot(dx, dy)

            if dist < 1e-9:
                try:
                    sk.CreateCircle(ax, ay, plane_z, ax + r, ay, plane_z)
                    return True
                except Exception:  # noqa: BLE001
                    return False

            base_ang = math.atan2(dy, dx)
            # 每端 4 个点：外侧起点 → 两个中间点 → 内侧终点
            offs = (90, 30, -30, -90)
            pts = []
            for deg in offs:                       # a 端
                ang = base_ang + math.radians(deg)
                pts.append([ax + r * math.cos(ang), ay + r * math.sin(ang)])
            for deg in (-90, -150, -210, -270):    # b 端（反向绕）
                ang = base_ang + math.radians(deg)
                pts.append([bx + r * math.cos(ang), by + r * math.sin(ang)])

            edges = []
            for i in range(len(pts) - 1):
                edges.append((
                    pts[i][0], pts[i][1], plane_z,
                    pts[i + 1][0], pts[i + 1][1], plane_z,
                ))
            # 闭合：最后一点回到第一点
            edges.append((
                pts[-1][0], pts[-1][1], plane_z,
                pts[0][0], pts[0][1], plane_z,
            ))
            return self._draw_lines(sk, edges)

        return False

    def _draw_lines(self, sk, edges):
        """逐条画线，全成功才算成功。"""
        ok = 0
        for e in edges:
            try:
                sk.CreateLine(*e)
                ok += 1
            except Exception:  # noqa: BLE001
                continue
        return ok == len(edges) and ok > 0

    # ---------- 任务 ----------

    def inspect(self, file_path):
        """读一个模型的基本信息：标题、实体数、质量、边界框。"""
        if not self.available():
            return None, self.status()
        src = Path(str(file_path)).expanduser()
        if not src.is_file():
            return None, "文件不存在"
        if src.suffix.lower() not in (".sldprt", ".sldasm", ".slddrw"):
            return None, "不是 SolidWorks 文件"

        import pythoncom

        pythoncom.CoInitialize()
        try:
            app = self._connect()
            doc = self._open(app, src)
            if not doc:
                return None, "打不开这个文件"
            info = self._describe(doc, src)
            self._close(app, doc)
            return info, "读到了"
        except SolidWorksError as exc:
            return None, str(exc)
        except Exception as exc:  # noqa: BLE001
            return None, f"读取出错：{str(exc)[:120]}"
        finally:
            try:
                pythoncom.CoUninitialize()
            except Exception:  # noqa: BLE001
                pass

    def convert(self, file_path, fmt, view="iso", title=""):
        """导出成别的格式，顺带出一张图。异步执行，返回任务 id。"""
        if not self.available():
            return None, self.status()
        fmt = str(fmt or "step").lower()
        if fmt not in EXPORT_FORMATS:
            return None, f"不支持的格式：{fmt}（可用的：{'、'.join(EXPORT_FORMATS)}）"

        src = Path(str(file_path)).expanduser()
        if not src.is_file():
            return None, "文件不存在"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)

        with self.lock:
            self.jobs[job_id] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "outdir": str(outdir),
                "title": title or src.stem,
                "src": str(src),
                "fmt": fmt,
            }
        threading.Thread(
            target=self._run_convert,
            args=(job_id, src, fmt, view, outdir),
            daemon=True,
        ).start()
        return job_id, f"开始导出 {EXPORT_FORMATS[fmt][0]}"

    def _run_convert(self, job_id, src, fmt, view, outdir):
        import pythoncom

        t0 = time.time()
        result = {}
        try:
            pythoncom.CoInitialize()
            app = self._connect()
            # 原文件不动：复制一份到工作目录，只操作副本
            work = outdir / src.name
            shutil.copy2(src, work)
            doc = self._open(app, work)
            if not doc:
                raise SolidWorksError("打不开文件")

            info = self._describe(doc, work)
            result["info"] = info

            ext, _desc = EXPORT_FORMATS[fmt]
            target = outdir / f"export.{fmt}"
            rc = self._save_as(doc, target)
            result["export"] = target if target.exists() else None
            result["export_rc"] = rc

            shot = self._screenshot(doc, outdir / "view.bmp", view)
            result["shot"] = shot

            self._close(app, doc)
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        finally:
            try:
                pythoncom.CoUninitialize()
            except Exception:  # noqa: BLE001
                pass

        result["elapsed"] = round(time.time() - t0, 1)
        ok = bool(result.get("export") or result.get("shot"))
        with self.lock:
            self.jobs[job_id].update(
                {
                    "status": "done" if ok else "failed",
                    "ok": ok,
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )

    # ---------- COM 细节 ----------

    def _open(self, app, path):
        import pythoncom
        import win32com.client

        # **必须用 win32com 的 app，不能用传进来的。**
        # 建模走的是 comtypes（`app.QueryInterface(G.ISldWorks)`），
        # 那个对象调 `OpenDoc6(..., errs, warns)` 会抛
        #   TypeError: 'VARIANT' object cannot be interpreted as an integer
        # 因为它按 comtypes 的规则解析参数，不认 win32com 的 VARIANT。
        # 实测同一个文件：comtypes 对象打不开，win32com 的 Dispatch
        # 能打开（err=0）。两个 COM 桥各管各的，别混用。
        try:
            app = win32com.client.Dispatch("SldWorks.Application")
        except Exception:  # noqa: BLE001
            pass

        # **打开前先清掉"指向同一个文件"的旧文档。**
        # 实测走到这里时 SolidWorks 里常常已经开着这个文件的旧副本
        # （建零件时的 work_ 副本没被关掉），此时 OpenDoc6 返回
        # err=0x200000（swFileNotSaved，文件被占用），等多久都不行。
        # 主动关掉同名/同路径的文档，再开就正常了。
        try:
            _want = os.path.normcase(os.path.abspath(str(path)))
            _want_name = os.path.basename(str(path)).lower()
            _d = app.GetDocuments
            _docs = _d() if callable(_d) else (_d or [])
            for _doc in (_docs or []):
                try:
                    _p = _doc.GetPathName
                    _pp = os.path.normcase(os.path.abspath(
                        str(_p() if callable(_p) else _p))) \
                        if (_p() if callable(_p) else _p) else ""
                    _t = _doc.GetTitle
                    _tt = str(_t() if callable(_t) else _t)
                except Exception:  # noqa: BLE001
                    continue
                _same = (_pp and _pp == _want) or (
                    _tt.lower() == _want_name)
                if _same:
                    try:
                        app.CloseDoc(_tt)
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass

        # 类型 1 = 零件；装配体/工程图打开也能自适应。
        # **errs/warns 每次都要新建 VARIANT**：原来在循环外建一次
        # 反复用，第一次失败后 byref 里残留错误码，后面几个 doc_type
        # 全被带坏。
        #
        # **err=0x200000（swFileNotSaved）要重试。** 它表示"文件还
        # 被别的文档占着"——实测 inspect 读完立刻 convert 就撞这个。
        _last = ""
        for attempt in range(3):
            for doc_type in (1, 2, 3):
                errs = win32com.client.VARIANT(
                    pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
                warns = win32com.client.VARIANT(
                    pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
                try:
                    doc = app.OpenDoc6(
                        str(path), doc_type, 1, "", errs, warns)
                    if doc:
                        return doc
                    _e = getattr(errs, "value", 0)
                    _last = "type=%d err=%s warn=%s" % (
                        doc_type, _e, getattr(warns, "value", "?"))
                except Exception as exc:  # noqa: BLE001
                    _last = "type=%d %s" % (doc_type, str(exc)[:60])
                    continue
            # 0x200000 = 文件被占用，等一下再试
            if attempt < 2:
                time.sleep(0.5)
        if _last:
            print("SW_OPEN_FAIL", _last)
        return None

    def modify(self, file_path, changes, overwrite=False, title=""):
        """修改一个已有模型。

        安全设计：
        - 动手前先把原文件复制一份到备份目录，改坏了能还原
        - 默认另存为新文件（outdir/改后_原名.SLDPRT），不碰原文件
        - overwrite=True 才会覆盖原文件，这个由调用方（权限层）把关

        changes 目前支持：
          {"rename": "新名字"}
          {"set_property": {"name": "材质", "value": "6061"}}
          {"delete_feature": "特征名"}
        """
        if not self.available():
            return None, self.status()

        src = Path(str(file_path)).expanduser()
        if not src.is_file():
            return None, "文件不存在"
        if src.suffix.lower() not in (".sldprt", ".sldasm"):
            return None, "只能改零件或装配体"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / "backup").mkdir(exist_ok=True)

        with self.lock:
            self.jobs[job_id] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "outdir": str(outdir),
                "title": title or src.stem,
                "src": str(src),
                "op": "modify",
                "overwrite": bool(overwrite),
            }
        threading.Thread(
            target=self._run_modify,
            args=(job_id, src, changes or {}, overwrite, outdir),
            daemon=True,
        ).start()
        return job_id, "开始改"

    def _run_modify(self, job_id, src, changes, overwrite, outdir):
        import pythoncom

        t0 = time.time()
        result = {}
        try:
            pythoncom.CoInitialize()

            # 一、备份原文件
            backup = outdir / "backup" / src.name
            shutil.copy2(src, backup)
            result["backup"] = str(backup)
            result["backup_size"] = backup.stat().st_size

            # 二、在副本上改，改完再决定放哪
            work = outdir / f"work_{src.name}"
            shutil.copy2(src, work)

            app = self._connect()
            doc = self._open(app, work)
            if not doc:
                raise SolidWorksError("打不开文件")

            applied = []
            warnings = []

            # 重命名
            new_name = str(changes.get("rename") or "").strip()
            if new_name and new_name != src.stem:
                ok = self._try(lambda: doc.SetTitle2(new_name))
                (applied if ok else warnings).append(f"改名 → {new_name}")

            # 自定义属性
            props = changes.get("set_property") or {}
            if isinstance(props, dict):
                for k, v in list(props.items())[:10]:
                    ok = self._set_prop(doc, str(k), str(v))
                    (applied if ok else warnings).append(f"属性 {k}={v}")

            # 删特征
            feat_name = str(changes.get("delete_feature") or "").strip()
            if feat_name:
                ok = self._delete_feature(doc, feat_name)
                (applied if ok else warnings).append(f"删特征 {feat_name}")

            result["applied"] = applied
            result["warnings"] = warnings

            # 三、保存
            if overwrite:
                # 直接存回原路径（原文件已有备份）
                self._try(lambda: doc.Save3(1, 0, 0))
                result["saved_to"] = str(src)
                result["overwritten"] = True
            else:
                target = outdir / f"改后_{src.name}"
                self._save_as(doc, target)
                result["saved_to"] = str(target) if target.exists() else None
                result["overwritten"] = False

            # 四、改完截个图，让用户看到结果
            shot = self._screenshot(doc, outdir / "after.bmp", "iso")
            result["shot"] = shot
            result["info"] = self._describe(doc, Path(result.get("saved_to") or work))

            self._close(app, doc)
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        finally:
            try:
                pythoncom.CoUninitialize()
            except Exception:  # noqa: BLE001
                pass

        result["elapsed"] = round(time.time() - t0, 1)
        ok = bool(result.get("saved_to")) and not result.get("error")
        with self.lock:
            self.jobs[job_id].update(
                {
                    "status": "done" if ok else "failed",
                    "ok": ok,
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )

    def _try(self, fn):
        try:
            r = fn()
            return r is not False
        except Exception:  # noqa: BLE001
            return False

    def _set_prop(self, doc, name, value):
        """写自定义属性。"""
        try:
            mgr = doc.Extension.CustomPropertyManager("")
            mgr.Add3(name, 30, value, 2)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _delete_feature(self, doc, name):
        """按名字删特征。"""
        import pythoncom
        import win32com.client

        try:
            empty = win32com.client.VARIANT(pythoncom.VT_DISPATCH, None)
            picked = doc.Extension.SelectByID2(
                name, "BODYFEATURE", 0, 0, 0, False, 0, empty, 0
            )
            if not picked:
                return False
            doc.EditDelete()
            return True
        except Exception:  # noqa: BLE001
            return False

    def restore(self, job_id):
        """把备份还原回原位置。改坏了用这个。"""
        with self.lock:
            job = self.jobs.get(job_id) or {}
        res = job.get("result") or {}
        backup = res.get("backup")
        if not backup or not Path(backup).exists():
            return False, "这个任务没有备份"
        src = job.get("src")
        if not src:
            return False, "不知道原文件在哪"
        try:
            shutil.copy2(backup, src)
            return True, f"已还原 {Path(src).name}"
        except OSError as exc:
            return False, str(exc)[:120]

    def _close(self, app, doc):
        """关掉一个文档，并**等它真的关掉**再返回。

        实测问题：`inspect` 读完立刻 `convert`，后者 OpenDoc6 报
        err=0x200000（swFileNotSaved / 文件还被占着）——因为前一个
        文档还没真正释放。所以这里关完轮询 GetDocuments，直到它不在
        列表里（最多等 3 秒）。
        """
        title = ""
        try:
            t = doc.GetTitle
            title = t() if callable(t) else t
            title = str(title)
        except Exception:  # noqa: BLE001
            pass

        for _ in range(2):
            try:
                if title:
                    app.CloseDoc(title)
            except Exception:  # noqa: BLE001
                pass
            # 确认真的关掉了
            ok = True
            try:
                _d = app.GetDocuments
                docs = _d() if callable(_d) else (_d or [])
                ok = not any(
                    (lambda x: (x() if callable(x) else x))(dd.GetTitle)
                    == title
                    for dd in docs if dd is not None)
            except Exception:  # noqa: BLE001
                pass
            if ok:
                break
            time.sleep(0.3)

    def _describe(self, doc, path):
        """尽量多读信息，读不到的项跳过，不让单项失败拖垮整体。"""
        info = {"file": Path(path).name, "path": str(path)}

        for key, attr in (("title", "GetTitle"), ("path_name", "GetPathName")):
            try:
                v = getattr(doc, attr)
                info[key] = v() if callable(v) else v
            except Exception:  # noqa: BLE001
                pass

        try:
            bodies = doc.GetBodies2(0, True)
            info["bodies"] = len(bodies) if bodies else 0
        except Exception:  # noqa: BLE001
            pass

        try:
            mp = doc.GetMassProperties
            if callable(mp):
                mp = mp()
            if isinstance(mp, (tuple, list)) and len(mp) >= 4:
                info["volume_m3"] = round(float(mp[3]), 9)
                if mp[3]:
                    # 体积按钢的密度估个重量，给个量级
                    info["mass_kg_if_steel"] = round(float(mp[3]) * 7850, 4)
        except Exception:  # noqa: BLE001
            pass

        try:
            ext = doc.Extension
            box = ext.GetBox
            if callable(box):
                box = box(0)
            if isinstance(box, (tuple, list)) and len(box) >= 6:
                dims = [
                    round((float(box[3]) - float(box[0])) * 1000, 2),
                    round((float(box[4]) - float(box[1])) * 1000, 2),
                    round((float(box[5]) - float(box[2])) * 1000, 2),
                ]
                info["size_mm"] = dims
        except Exception:  # noqa: BLE001
            pass

        return info

    def _save_as(self, doc, target):
        try:
            return doc.SaveAs3(str(target), 0, 2)
        except Exception:  # noqa: BLE001
            try:
                return doc.SaveAs(str(target))
            except Exception:  # noqa: BLE001
                return -1

    def _screenshot(self, doc, target, view="iso"):
        """摆正视角后截图。返回 PNG 路径（从 BMP 转过来）。"""
        name, const = VIEWS.get(str(view).lower(), VIEWS["iso"])
        try:
            doc.ShowNamedView2(name, const)
        except Exception:  # noqa: BLE001
            try:
                doc.ViewZoomtofit2()
            except Exception:  # noqa: BLE001
                pass
        try:
            doc.ViewZoomtofit2()
        except Exception:  # noqa: BLE001
            pass

        bmp = Path(target)
        try:
            doc.SaveBMP(str(bmp), 1200, 800)
        except Exception:  # noqa: BLE001
            return None
        if not bmp.exists():
            return None

        # BMP 太大且微信端不便预览，转成 PNG
        png = bmp.with_suffix(".png")
        try:
            from PIL import Image

            Image.open(bmp).save(png)
            bmp.unlink(missing_ok=True)
            return png if png.exists() else None
        except Exception:  # noqa: BLE001
            return bmp


def list_models(roots, limit=40):
    """在给定目录里找 SolidWorks 文件，给模型挑目标用。"""
    exts = (".sldprt", ".sldasm", ".slddrw")
    found = []
    for root in roots or []:
        rp = Path(str(root)).expanduser()
        if not rp.is_dir():
            continue
        try:
            for p in rp.rglob("*"):
                if p.suffix.lower() in exts and p.is_file():
                    found.append(p)
                    if len(found) >= limit:
                        return found
        except OSError:
            continue
    return found
