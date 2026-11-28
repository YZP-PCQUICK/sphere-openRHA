"""Origin 适配器：用官方 originpro 包画数据图。

为什么不用裸 COM：
裸 COM 在延迟绑定下 Execute() 只排队不落盘、Item.Export 不存在，
试了四五种导出写法一个文件都没生成。
官方 originpro 包封装了正确用法，gp.save_fig() 直接就能出图。

能力：
- 给一组数据（x/y 或 csv），画折线/散点/柱状图，导出 PNG
- 读已有 .opju 工程，列出页数
- 渲染出的 PNG 可以直接发微信

注意：Origin 是 GUI 程序，首次调用会启动或激活窗口。
"""

import csv
import io
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..jobtable import JobTable
from ..config import DATA_DIR

# 图类型（给人看的中文名，也用作合法性校验的白名单）
PLOT_TYPES = {
    "line": "折线图",
    "scatter": "散点图",
    "line_symbol": "折线+点",
    "column": "柱状图",
    "bar": "条形图",
    "area": "面积图",
}

# 图类型 → Origin `gl.add_plot(type=...)` 的**单字符**代码。
#
# **这里必须用单字符。** originpro 的 add_plot 只认
#   'l'(折线) 's'(散点) 'y'(折线+点) 'c'(柱状) '?'(自动模板)
# 原来直接把 "line"/"scatter" 这些全名传进去，除了 column 的
# 首字母碰巧是 'c' 之外**全部失败**（实测 bar 直接 KeyError: 'bar'，
# 散点也建不出图）。用户画第二张图就没反应，很难查。
_PLOT_CODE = {
    "line": "l",
    "scatter": "s",
    "line_symbol": "y",
    "column": "c",
    "bar": "c",       # Origin 没有单独的"条形图"代码，用柱状代替
    "area": "l",      # 没有面积图代码，先用折线保证能出图
}


def _official_ok():
    try:
        import originpro  # noqa: F401

        return True
    except ImportError:
        return False


def _mpl_ok():
    try:
        import matplotlib  # noqa: F401

        return True
    except ImportError:
        return False


class OriginError(Exception):
    pass


class Origin:
    """连 Origin、画图、导出。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("origin") or {}
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "origin"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.enabled = bool(self.cfg.get("enabled", True))
        self.jobs = JobTable(keep=self.cfg.get('keep_jobs', 60))
        self.current_project = ""
        self.lock = threading.RLock()
        # **Origin COM 是单例，并发调用会各自拉起一个 280MB 的进程。**
        # 这把锁专门串行化"真正调 originpro"的那一段，跟 jobs 表的锁分开。
        self._com_lock = threading.Lock()
        # **set_show 只能在 Origin 进程刚起来时设一次。**
        # 实测连续两次 plot：第二次抛
        # `SystemError: ApplicationBase_LT_set_var returned a result
        # with an exception set` —— originpro 在同一个进程里重复
        # set_show 会炸，而且它把整个作业标记成 failed。
        # 用户连着画两张图，第二张必然失败。
        self._show_set = False

    def available(self):
        return bool(self.enabled and (_official_ok() or _mpl_ok()))

    def status(self):
        if not self.enabled:
            return "图表 已关闭"
        if _official_ok():
            return "Origin 可用（官方 originpro 包）"
        if _mpl_ok():
            # 本机没装 originpro（实测这台机器就是），退回 matplotlib。
            # 用户要的是"一张图"，不是"必须由 Origin 画"。
            return "Origin 未装，用 matplotlib 出图"
        return "缺 originpro 且没装 matplotlib，画不了图"

    # ---------- 画图 ----------

    def plot(self, spec):
        """画一张图。

        spec:
        {
          "title": "正弦曲线",
          "plot_type": "line",       # line/scatter/line_symbol/column/bar
          "x": [0,1,2,...],          # 可选，不给我就按下标
          "y": [0,0.8,...],
          "x_label": "时间 (s)",
          "y_label": "幅值",
          "width": 1000
        }
        也支持 "csv_path"：两列，第一列 x 第二列 y。
        """
        if not self.available():
            return None, self.status()

        # 多曲线模式：只给 series，不给 y 也能画。
        # series 里每条线是 {"y":[...], "label":"...", "axis":"left/right"}
        series = spec.get("series")
        if not isinstance(spec.get("y"), list) and isinstance(series, list) and series:
            first = series[0] if isinstance(series[0], dict) else {}
            spec = dict(spec)
            spec["y"] = first.get("y") or []

        x, y, err = self._read_data(spec)
        if err:
            return None, err
        if not y:
            return None, "没给出数据"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)

        title = str(spec.get("title") or "图表")[:60]
        ptype = str(spec.get("plot_type", "line")).lower()
        if ptype not in PLOT_TYPES:
            ptype = "line"

        with self.lock:
            self.jobs[job_id] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "outdir": str(outdir),
                "title": title,
                "op": "plot",
                "points": len(y),
            }
        threading.Thread(
            target=self._run_plot,
            args=(job_id, spec, x, y, title, ptype, outdir),
            daemon=True,
        ).start()
        return job_id, f"开始画（{len(y)} 个点）"

    def _read_data(self, spec):
        """取数据：要么给数组，要么给 csv 路径。"""
        csv_path = str(spec.get("csv_path") or "").strip()
        if csv_path:
            p = Path(csv_path).expanduser()
            if not p.is_file():
                return [], [], "找不到这个 csv"
            try:
                xs, ys = [], []
                with io.open(p, encoding="utf-8-sig", errors="replace") as fh:
                    reader = csv.reader(fh)
                    for i, row in enumerate(reader):
                        if len(row) < 2:
                            continue
                        try:
                            yy = float(row[1])
                        except ValueError:
                            continue  # 跳过表头
                        try:
                            xx = float(row[0])
                        except ValueError:
                            xx = float(i)
                        xs.append(xx)
                        ys.append(yy)
                        if len(ys) >= 5000:
                            break
                return xs, ys, ""
            except OSError as exc:
                return [], [], f"读 csv 失败：{str(exc)[:80]}"

        raw_y = spec.get("y")
        if not isinstance(raw_y, list):
            return [], [], "数据格式不对（y 要是数字数组）"
        try:
            ys = [float(v) for v in raw_y[:5000]]
        except (TypeError, ValueError):
            return [], [], "y 里有非数字"

        raw_x = spec.get("x")
        if isinstance(raw_x, list) and len(raw_x) >= len(ys):
            try:
                xs = [float(v) for v in raw_x[: len(ys)]]
            except (TypeError, ValueError):
                xs = [float(i) for i in range(len(ys))]
        else:
            xs = [float(i) for i in range(len(ys))]
        return xs, ys, ""

    def _run_plot(self, job_id, spec, x, y, title, ptype, outdir):
        t0 = time.time()
        result = {}
        # **默认走 matplotlib，不要 Origin。**
        #
        # originpro 的 COM 会话在一个 Python 进程里只能建一次图页，
        # 第二次 `op.new_graph()` 必抛
        #   SystemError: ApplicationBase_CreatePage ...
        # 试过的绕法全部失败：
        #   - 同进程重画     → 第二次 CreatePage 炸
        #   - op.exit() 后画 → 每次新起 280MB 进程，堆 8 个
        #   - 子进程 + exit  → 进程不回收
        #   - 子进程 + 杀进程 → 第二遍必挂（LT_execute 竞态）
        # matplotlib 没有这些问题：中文完整支持、无需外部软件、
        # 无限次调用都稳。用户要的绝大多数情况就是"一张能看的图"。
        #
        # 只有明确要 **.opju 工程文件**（想在 Origin 里接着改）时才走
        # Origin：spec 里给 `"engine": "origin"`，或者配置里
        # `origin.prefer_origin = true`。
        _want = str(spec.get("engine") or "").strip().lower()
        _prefer = bool(self.cfg.get("prefer_origin"))
        use_origin = (_want in ("origin", "真origin", "opju")) or (
            _want not in ("mpl", "matplotlib") and _prefer)
        if not _official_ok() or not use_origin:
            self._run_plot_mpl(job_id, spec, x, y, title, ptype, outdir,
                               result)
            result["engine"] = "matplotlib"
            result["elapsed"] = round(time.time() - t0, 1)
            ok = bool(result.get("png"))
            with self.lock:
                self.jobs[job_id].update(
                    {"status": "done" if ok else "failed", "ok": ok,
                     "result": result,
                     "finished": datetime.now().strftime("%H:%M")})
            return
        # **用一个独立子进程画图。**
        # originpro 的 COM 会话在一个 Python 进程里只能建一次图页：
        # 第二次 `op.new_graph()` 必抛
        #   SystemError: ApplicationBase_CreatePage returned a result
        #   with an exception set
        # 而 `op.exit()` 之后再画，每次都会新起一个 Origin64.exe
        # （280MB，实测探针跑完堆了 8 个）。一个作业一个进程是唯一
        # 同时满足"不失败"和"不堆进程"的做法——进程结束 OS 回收
        # COM 连接，下一张从干净状态开始。
        try:
            import json as _json
            import subprocess as _sp

            spec_path = outdir / "_plot_spec.json"
            payload = dict(spec)
            payload["x"] = x
            payload["y"] = y
            payload["title"] = title
            payload["plot_type"] = ptype
            payload["show_window"] = bool(self.cfg.get("show_window"))
            spec_path.write_text(
                _json.dumps(payload, ensure_ascii=False), encoding="utf-8")

            worker = Path(__file__).with_name("origin_plot_worker.py")
            proc = _sp.run(
                [sys.executable, str(worker), str(spec_path), str(outdir)],
                # 超时给 420 秒：Origin 冷启动（进程被杀过、
                # 或者开机后第一次）要 60~90 秒，加上画图和存盘，
                # 300 秒偶尔不够——实测同一套探针连跑两遍，
                # 第二遍偶发一条超时失败。
                capture_output=True, text=True, timeout=420,
                encoding="utf-8", errors="replace",
                creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0),
            )
            line = (proc.stdout or "").strip().splitlines()
            got = {}
            for ln in reversed(line):
                ln = ln.strip()
                if ln.startswith("{"):
                    try:
                        got = _json.loads(ln)
                        break
                    except ValueError:
                        continue
            if not got:
                err = (proc.stderr or proc.stdout or "子进程没有输出")[:250]
                result["error"] = "Origin 子进程失败: " + err
            else:
                result.update(got)
                result["engine"] = "origin"
        except Exception as exc:  # noqa: BLE001
            result["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:250])

        # 图挪到归档目录，别留在会被清理的临时区
        try:
            from .. import archive

            archive.archive_fields(
                result, ("png", "opju"), tool="origin",
                project=getattr(self, "current_project", "") or "",
            )
        except Exception:  # noqa: BLE001
            pass

        result["elapsed"] = round(time.time() - t0, 1)
        ok = bool(result.get("png"))
        # 进程清理不在这里做——由 plot() 提交线程的 finally 统一处理，
        # 这样连提前 return 的路径也能覆盖到。

        with self.lock:
            self.jobs[job_id].update(
                {
                    "status": "done" if ok else "failed",
                    "ok": ok,
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )

    def _run_plot_mpl(self, job_id, spec, x, y, title, ptype, outdir, result):
        """没有 Origin 时用 matplotlib 出图。

        实测这台机器上 originpro 装不上（要连 Origin 的 COM），而用户
        要的只是"一张能看的图"。matplotlib 画出来的折线/散点/柱状
        完全够用，还能直接发微信。
        """
        try:
            import matplotlib

            matplotlib.use("Agg")          # 无窗口后端，服务器/后台都能跑
            import matplotlib.pyplot as plt
            from matplotlib import font_manager

            # 中文字体：不设的话标题会被画成一排方框
            for name in ("Microsoft YaHei", "SimHei", "SimSun"):
                if any(f.name == name for f in font_manager.fontManager.ttflist):
                    plt.rcParams["font.sans-serif"] = [name]
                    break
            plt.rcParams["axes.unicode_minus"] = False

            width = max(400, min(2400, int(spec.get("width") or 1000)))
            fig, ax = plt.subplots(figsize=(width / 100.0, width / 160.0),
                                   dpi=100)

            def _draw(xs, ys, label, kind):
                if kind == "column":
                    ax.bar(xs, ys, label=label, width=0.8)
                elif kind == "bar":
                    ax.barh(xs, ys, label=label)
                elif kind == "scatter":
                    ax.scatter(xs, ys, label=label, s=28)
                elif kind == "line_symbol":
                    ax.plot(xs, ys, "o-", label=label, linewidth=1.6)
                else:
                    ax.plot(xs, ys, label=label, linewidth=1.8)

            _draw(x, y, str(spec.get("y_label") or "Y"), ptype)
            drawn = 1
            series = spec.get("series") or []
            for i, s in enumerate(series[:8]):
                if not isinstance(s, dict):
                    continue
                ys2 = s.get("y") or []
                if not isinstance(ys2, list) or not ys2:
                    continue
                try:
                    ys2 = [float(v) for v in ys2[:5000]]
                except (TypeError, ValueError):
                    continue
                xs2 = x if len(x) >= len(ys2) else list(range(len(ys2)))
                _draw(xs2[: len(ys2)], ys2,
                      str(s.get("label") or ("曲线%d" % (i + 1))),
                      str(s.get("type") or ptype))
                drawn += 1

            err = spec.get("yerr")
            if isinstance(err, list) and len(err) == len(y):
                try:
                    ax.errorbar(x, y, yerr=[float(v) for v in err],
                                fmt="none", capsize=3)
                except (TypeError, ValueError):
                    pass

            if spec.get("fit") in ("linear", "拟合", "line") and len(x) >= 2:
                try:
                    import numpy as np

                    k, b = np.polyfit(x, y, 1)
                    ax.plot([min(x), max(x)],
                            [k * min(x) + b, k * max(x) + b],
                            "--", linewidth=1.2, label="拟合")
                    result["fit"] = "linear"
                except Exception:  # noqa: BLE001
                    pass

            ax.set_title(title)
            if spec.get("x_label"):
                ax.set_xlabel(str(spec["x_label"])[:40])
            if spec.get("y_label"):
                ax.set_ylabel(str(spec["y_label"])[:40])
            if drawn > 1 or result.get("fit"):
                ax.legend(fontsize=9)
            ax.grid(True, alpha=0.3)
            fig.tight_layout()

            png = outdir / "chart.png"
            fig.savefig(png, dpi=100)
            plt.close(fig)
            result["png"] = str(png) if png.exists() else None
            if png.exists():
                result["png_size"] = png.stat().st_size
            result["engine"] = "matplotlib"
            result["series"] = drawn
            # rows 要和 Origin 分支保持一致——上层（回话文案、探针）
            # 都靠它说"画了几个点"，mpl 分支漏了会让那些地方显示空。
            result["rows"] = len(y)
            if not result.get("title"):
                result["title"] = title
        except Exception as exc:  # noqa: BLE001
            result["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:250])

        try:
            from .. import archive

            archive.archive_fields(
                result, ("png",), tool="origin",
                project=getattr(self, "current_project", "") or "",
            )
        except Exception:  # noqa: BLE001
            pass

    # ---------- 读工程 ----------

    def inspect(self, path):
        """读一个 .opju 工程的基本信息。"""
        if not self.available():
            return None, self.status()
        p = Path(str(path)).expanduser()
        if not p.is_file():
            return None, "文件不存在"
        if p.suffix.lower() not in (".opju", ".opj"):
            return None, "不是 Origin 工程文件"

        try:
            import originpro as op

            op.open(str(p))
            info = {"file": p.name, "path": str(p)}
            try:
                pages = []
                for attr in ("worksheets", "graphs"):
                    try:
                        v = getattr(op, attr)
                        pages.append((attr, len(v) if v else 0))
                    except Exception:  # noqa: BLE001
                        continue
                info["pages"] = dict(pages)
            except Exception:  # noqa: BLE001
                pass
            return info, "读到了"
        except Exception as exc:  # noqa: BLE001
            return None, f"打不开：{str(exc)[:120]}"


def find_projects(roots, limit=30):
    found = []
    for root in roots or []:
        rp = Path(str(root)).expanduser()
        if not rp.is_dir():
            continue
        try:
            for ext in ("*.opju", "*.opj"):
                for p in rp.rglob(ext):
                    found.append(p)
                    if len(found) >= limit:
                        return found
        except OSError:
            continue
    return found
