"""带覆盖率采集地跑一组探针，输出哪些代码从没被执行过。

本机装不了 coverage 包（代理不通），所以用 boot/covmin.py
（标准库 sys.settrace 实现）。

用法：
    python boot/probe_coverage.py                 # 跑默认探针组
    python boot/probe_coverage.py --list          # 列出可用探针
    python boot/probe_coverage.py --only a,b      # 只跑指定的
"""

import sys
import time
import traceback
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "boot"))

import covmin  # noqa: E402

# 这些探针不需要外部软件、不联网，可以稳定跑
FAST_PROBES = [
    "probe_import_all",
    "probe_framing",
    "probe_layout_regress",
    "probe_lceda_api_surface",
]

# 真开/真调外部软件的（本机已安装、安全）
REAL_PROBES = [
    "probe_cad_real",
    "probe_images_real",
    "probe_matlab_real",
    "probe_origin_real",
    "probe_keil_real",
    "probe_solidworks_real",
]

# 这些要调模型/建模型，慢但覆盖高
SLOW_PROBES = [
    "probe_controller_scenes",
    "probe_defect_rebuild",
    "probe_blender",
]

# 纯离线单元级（不联网、不起外部软件）
UNIT_PROBES = [
    "probe_unit_core",
    "probe_unit_router",
    "probe_unit_tools",
    "probe_unit_engine",
    "probe_unit_solidworks",
    "probe_unit_shapes",
    "probe_unit_pcb",
    "probe_unit_layout",
    "probe_unit_memory",
    "probe_unit_pcb_route",
    "probe_unit_background",
    "probe_unit_docs",
    "probe_unit_awareness",
    "probe_unit_misc",
    "probe_lceda_pure",
    "probe_unit_llm",
    "probe_unit_guard",
    "probe_unit_promise",
    "probe_unit_engine2",
    "probe_browser_gui",
    "probe_pcb_board",
    "probe_sch_pure",
    "probe_im_readonly",
    "probe_webhook_http",
    "probe_delegate",
    "probe_user_sim",
    "check_wall_pieces",
    "check_flags",
    "trace_layout",
]


def run_probe(mod_name):
    t0 = time.time()
    try:
        mod = __import__(mod_name)
        fn = getattr(mod, "main", None)
        if fn is None:
            return None, "没有 main()", time.time() - t0
        r = fn()
        return (r if isinstance(r, int) else 0), "", time.time() - t0
    except SystemExit as exc:
        return (exc.code or 0), "", time.time() - t0
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc().strip().splitlines()
        return 1, f"{type(exc).__name__}: {exc} | {tb[-2] if len(tb) > 1 else ''}", \
            time.time() - t0


def main():
    argv = sys.argv[1:]
    if "--list" in argv:
        print("快：" + ", ".join(FAST_PROBES))
        print("慢：" + ", ".join(SLOW_PROBES))
        print("单元：" + ", ".join(UNIT_PROBES))
        return 0

    # 只出报告（读累积文件，不跑任何探针）
    if "--report-only" in argv:
        n = covmin.load_accum()
        print(f"（读回 {n} 个文件的累积覆盖率）")
        covmin.report([str(ROOT / "bot")])
        return 0
    if "--clear" in argv:
        covmin.clear_accum()
        print("累积记录已清空")
        return 0

    only = None
    for a in argv:
        if a.startswith("--only"):
            v = a.split("=", 1)[1] if "=" in a else ""
            only = {x.strip() for x in v.split(",") if x.strip()}

    if only:
        names = [n for n in (FAST_PROBES + SLOW_PROBES + UNIT_PROBES
                             + REAL_PROBES) if n in only]
    elif "--real" in argv:
        names = FAST_PROBES + UNIT_PROBES + REAL_PROBES
    elif "--slow" in argv:
        names = FAST_PROBES + SLOW_PROBES + UNIT_PROBES
    else:
        names = FAST_PROBES + UNIT_PROBES

    # 子进程覆盖率：把输出目录通过环境变量传下去，
    # origin_plot_worker 那类子进程会自动挂 trace 并落盘。
    import os as _os
    import tempfile as _tf

    _covdir = _tf.mkdtemp(prefix="covchild_")
    _os.environ["COVMIN_DIR"] = _covdir
    covmin.start(root=str(ROOT / "bot"))
    results = []
    for n in names:
        print(f"\n--- {n} ---", flush=True)
        rc, err, dt = run_probe(n)
        results.append((n, rc, err, dt))
        print(f"    rc={rc} {dt:.0f}s {err}", flush=True)
    covmin.stop()
    try:
        _n = covmin.merge_child_files(_covdir)
        if _n:
            print(f"（合并了 {_n} 个子进程的覆盖率）")
    except Exception as _e:  # noqa: BLE001
        print("子进程覆盖率合并失败：", _e)

    print("\n" + "=" * 70)
    print("探针结果")
    for n, rc, err, dt in results:
        mark = "✅" if rc == 0 else "❌"
        print(f"  {mark} {n:32s} {dt:6.0f}s {err}")

    if "--save" in argv:
        _n = covmin.save_accum()
        print(f"（已存进累积文件，共 {_n} 个文件）")
        covmin.load_accum()

    covmin.report([str(ROOT / "bot")])
    return 0


if __name__ == "__main__":
    sys.exit(main())
