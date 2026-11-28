"""Origin 绘图的**独立工作进程**。由 origin.py 用子进程调用。

## 为什么要单独起进程

originpro 的 COM 会话有个硬限制：**同一个 Python 进程里
第二次 `op.new_graph()` 就会抛**

    SystemError: <built-in function ApplicationBase_CreatePage>
    returned a result with an exception set

实测过的所有绕法都不行：
  - 不 exit，直接在会话里再画 → 第二次 CreatePage 炸
  - `op.exit()` 之后再画 → 每次新起一个 Origin64.exe（280MB），
    探针跑完堆了 8 个
  - 杀进程 → 正在跑的作业一起失败，COM 还会按需重新拉起

唯一稳的是**一个作业一个进程**：进程结束 OS 回收 COM 连接，
下一张图从干净状态开始。代价是每张图多几百毫秒的启动时间，
但不会再失败、也不会堆进程。

用法（由 origin.py 调）：
    python origin_plot_worker.py <spec.json> <outdir>
输出：往 stdout 打一行 JSON，形如
    {"png": "...", "opju": "...", "rows": 5, ..., "error": "可选"}
"""

import json
import sys
from pathlib import Path

# **覆盖率钩子（只在测试时生效）。**
# 这个文件跑在子进程里，主进程的 sys.settrace 看不到它。
# covmin 通过环境变量 COVMIN_DIR 传一个目录下来，这里挂上 trace、
# 退出时把命中落盘，主进程 report 时再合并。
# 生产环境没有这个环境变量，`subprocess_hook` 直接返回 False，
# **零开销、不影响功能**。
try:
    import os as _os
    import sys as _sys

    _boot = Path(__file__).resolve().parents[2] / "boot"
    if str(_boot) not in _sys.path:
        _sys.path.insert(0, str(_boot))
    import covmin as _cov

    _cov.subprocess_hook(root=str(Path(__file__).resolve().parents[1]))
except Exception:  # noqa: BLE001
    pass

# 图类型 → Origin `gl.add_plot(type=...)` 的**单字符**代码
PLOT_CODE = {
    "line": "l",
    "scatter": "s",
    "line_symbol": "y",
    "column": "c",
    "bar": "c",
    "area": "l",
}


def draw(spec, outdir):
    result = {}
    try:
        import originpro as op

        op.set_show(bool(spec.get("show_window")))

        xs = [float(v) for v in (spec.get("x") or [])]
        ys = [float(v) for v in (spec.get("y") or [])]
        title = str(spec.get("title") or "图表")[:60]
        ptype = str(spec.get("plot_type") or "line").lower()

        wks = op.new_sheet("w", lname="Data")
        wks.from_list(0, xs, str(spec.get("x_label") or "X"))
        wks.from_list(1, ys, str(spec.get("y_label") or "Y"))
        result["rows"] = len(ys)

        # 多曲线：series 里每条是一条线，共用 X
        series = spec.get("series") or []
        col_index = 2
        for i, s in enumerate(series[:8]):
            if not isinstance(s, dict):
                continue
            yss = s.get("y") or []
            if not isinstance(yss, list) or not yss:
                continue
            label = str(s.get("label") or ("曲线%d" % (i + 1)))[:40]
            try:
                wks.from_list(col_index, [float(v) for v in yss], label)
                col_index += 1
                result["series"] = result.get("series", 0) + 1
            except Exception:  # noqa: BLE001
                continue

        # **图名不能带中文。** originpro 的 LabTalk 脚本对中文
        # lname 会抛 SystemError: LT_execute。用安全名建图，
        # 中文标题靠图表内部的标题控件另设。
        gp = op.new_graph(lname="Graph")
        gl = gp[0]
        code = PLOT_CODE.get(ptype, "l")
        gl.add_plot(wks, coly=1, colx=0, type=code)
        for ci in range(2, col_index):
            try:
                gl.add_plot(wks, coly=ci, colx=0, type=code)
            except Exception:  # noqa: BLE001
                continue

        # 误差棒
        err = spec.get("yerr")
        if isinstance(err, list) and err:
            try:
                wks.from_list(col_index, [float(v) for v in err], "Err")
                gl.add_plot(wks, coly=1, colx=0, type="s")
                gl.set_cmd("-w 100; -e 1;")
                result["yerr_added"] = True
            except Exception:  # noqa: BLE001
                pass

        gl.rescale()

        if spec.get("fit") in ("linear", "拟合", "line"):
            try:
                gl.set_cmd("plotxy iy:=(1,2) plot:=201 ogl:=[<new>];")
                result["fit"] = "linear"
            except Exception:  # noqa: BLE001
                pass

        try:
            # **坐标轴标签也不要喂中文。**
            # `set_xlabel` 内部走 LabTalk（LT_execute），中文会抛
            #   SystemError: ApplicationBase_LT_execute ...
            # 而且偶发——同一套探针连跑，第一遍全过、第二遍必挂。
            # 列名（from_list 的 label）走的是工作表接口，中文没问题，
            # 所以数据列名保留中文，轴标签用安全值。
            _xl = str(spec.get("x_label") or "").strip()
            _yl = str(spec.get("y_label") or "").strip()
            if _xl and _xl.isascii():
                gl.set_xlabel(_xl[:40])
            if _yl and _yl.isascii():
                gl.set_ylabel(_yl[:40])
        except Exception:  # noqa: BLE001
            pass

        right_axis = [
            i for i, s in enumerate(series[:8])
            if isinstance(s, dict)
            and str(s.get("axis") or "").lower() in ("right", "右", "次坐标")
        ]
        if right_axis:
            try:
                gl.set_cmd("layer.y2.show=1;")
                result["right_axis"] = len(right_axis)
            except Exception:  # noqa: BLE001
                pass

        width = int(spec.get("width") or 1000)
        width = max(400, min(2400, width))
        png = Path(outdir) / "chart.png"
        gp.save_fig(str(png), type="png", width=width)
        result["png"] = str(png) if png.exists() else None
        if png.exists():
            result["png_size"] = png.stat().st_size

        try:
            opj = Path(outdir) / "chart.opju"
            op.save(str(opj))
            result["opju"] = str(opj) if opj.exists() else None
        except Exception:  # noqa: BLE001
            pass

    except Exception as exc:  # noqa: BLE001
        result["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:250])
    finally:
        # **本进程用完就关掉自己连着的那一个 Origin。**
        #
        # 事实（都实测过）：
        #   1. `op.exit()` 只断 COM 连接，Origin64.exe 留着
        #      （等 20 秒也不退），每个 280MB；
        #   2. 子进程内部 taskkill **整个镜像名** 是安全的——这时候
        #      图已存盘，也没有别的作业在用；
        #   3. 但父进程别杀：那会和下一个子进程的启动撞车，
        #      报 `LT_execute ... exception set`（实测第二遍必挂）。
        #
        # 所以清理只放在子进程里，父进程完全不管进程。
        try:
            import originpro as _op

            _op.exit()
        except Exception:  # noqa: BLE001
            pass
        try:
            import subprocess as _sp

            _sp.run(["taskkill", "/F", "/IM", "Origin64.exe"],
                    capture_output=True, timeout=20,
                    creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
        except Exception:  # noqa: BLE001
            pass
    return result


def main():
    if len(sys.argv) < 3:
        print(json.dumps({"error": "用法: origin_plot_worker.py spec.json outdir"}))
        return 2
    spec_path = Path(sys.argv[1])
    outdir = Path(sys.argv[2])
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": "读不到 spec: %s" % exc}, ensure_ascii=False))
        return 2
    result = draw(spec, outdir)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
