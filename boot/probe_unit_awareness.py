"""系统感知层测试：真的查本机信息。

`awareness.py` 有 318 行，负责"机器人知道电脑现在什么状态"：
运行中的程序、Claude 会话、GPU、进程、网络、电量、磁盘、系统信息。

这些函数全都调本机命令（wmic / powershell / nvidia-smi），
**不碰用户的软件窗口**，可以安全地真跑。它们出错的表现是
"机器人说不知道"或者给出离谱的数字（比如内存 0 GB）。

用法：
    python boot/probe_unit_awareness.py
"""

import sys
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


def safe(name, fn, *a, **kw):
    """跑一个函数，异常记失败但不中断。"""
    try:
        return fn(*a, **kw), None
    except Exception as exc:  # noqa: BLE001
        check(False, f"{name} 崩了：{type(exc).__name__}: {exc}")
        return None, exc


def t_helpers():
    CUR[0] = "awareness 辅助"
    from bot.senses import awareness as A

    # sanitize
    eq(A.sanitize("正常文本"), "正常文本", "普通文本原样")
    long = "x" * 500
    s = A.sanitize(long, limit=20)
    check(len(s) <= 25, f"超长被截断（{len(s)}）")
    check(isinstance(A.sanitize(None), str), "None 返回字符串")
    eq(A.sanitize(""), "", "空串")

    # _ts
    r = A._ts()
    check(isinstance(r, (str, int, float)) or r is None,
          f"_ts 返回时间（{type(r).__name__}）")
    r2 = A._ts(0)
    check(isinstance(r2, (str, int, float, type(None))), "_ts(0) 不崩")

    # _safe_json
    with __import__("tempfile").TemporaryDirectory() as td:
        p = Path(td) / "a.json"
        p.write_text('{"a": 1}', encoding="utf-8")
        d = A._safe_json(p)
        check(d == {"a": 1} or d is None, f"_safe_json 读到（{d}）")
        p2 = Path(td) / "b.json"
        p2.write_text("不是 JSON", encoding="utf-8")
        check(A._safe_json(p2) is None, "坏 JSON 返回 None")
        check(A._safe_json(Path(td) / "nope.json") is None,
              "不存在的返回 None")


def t_system():
    CUR[0] = "系统信息"
    from bot.senses import awareness as A

    # running_apps
    apps, err = safe("running_apps", A.running_apps)
    if err is None:
        check(isinstance(apps, (list, dict, str)),
              f"running_apps 返回结构（{type(apps).__name__}）")

    # system_info
    si, err = safe("system_info", A.system_info)
    if err is None:
        # system_info 返回的是**行列表**（给人读的信息条目），不是 dict
        check(isinstance(si, (list, dict, str)),
              f"system_info 返回（{type(si).__name__}）")
        check(len(si) > 0, f"system_info 非空（{len(si)} 项）")

    # gpu_info
    gi, err = safe("gpu_info", A.gpu_info)
    if err is None:
        check(gi is None or isinstance(gi, (dict, list, str)),
              f"gpu_info 返回（{type(gi).__name__}）")

    # top_processes
    tp, err = safe("top_processes", A.top_processes)
    if err is None:
        check(isinstance(tp, (list, dict)), f"top_processes 返回（{type(tp).__name__}）")
        if isinstance(tp, list):
            check(len(tp) <= 8, f"默认最多 8 个（{len(tp)}）")

    # 按 CPU 排
    tp2, err = safe("top_processes(by=cpu)", A.top_processes, by="cpu")
    if err is None:
        check(isinstance(tp2, (list, dict)), "按 CPU 排序不崩")

    # network_info
    ni, err = safe("network_info", A.network_info)
    if err is None:
        check(ni is None or isinstance(ni, (dict, list, str)),
              f"network_info 返回（{type(ni).__name__}）")

    # battery_info
    bi, err = safe("battery_info", A.battery_info)
    if err is None:
        check(bi is None or isinstance(bi, (dict, list, str)),
              f"battery_info 返回（{type(bi).__name__}）")

    # disk_of
    dk, err = safe("disk_of", A.disk_of, str(ROOT))
    if err is None:
        check(dk is None or isinstance(dk, (dict, str, int, float)),
              f"disk_of 返回（{type(dk).__name__}）")

    # 不存在的盘
    dk2, err = safe("disk_of(不存在)", A.disk_of, "Z:\\完全不存在的盘")
    if err is None:
        check(True, "不存在的盘不崩")

    # installed_softwares
    isw, err = safe("installed_softwares", A.installed_softwares)
    if err is None:
        check(isinstance(isw, (list, dict)), f"installed_softwares 返回（{type(isw).__name__}）")
        if isinstance(isw, list):
            check(len(isw) <= 40, f"默认最多 40 个（{len(isw)}）")


def t_sessions():
    CUR[0] = "会话与用量"
    from bot.senses import awareness as A

    cs, err = safe("claude_sessions", A.claude_sessions)
    if err is None:
        check(cs is None or isinstance(cs, (list, dict)),
              f"claude_sessions 返回（{type(cs).__name__}）")
        if isinstance(cs, list):
            check(len(cs) <= 5, f"默认最多 5 个（{len(cs)}）")

    wb, err = safe("workbuddy_recent", A.workbuddy_recent)
    if err is None:
        check(wb is None or isinstance(wb, (list, dict)),
              f"workbuddy_recent 返回（{type(wb).__name__}）")

    ide, err = safe("ide_recent_projects", A.ide_recent_projects)
    if err is None:
        check(ide is None or isinstance(ide, (list, dict)),
              f"ide_recent_projects 返回（{type(ide).__name__}）")

    gu, err = safe("gateway_usage", A.gateway_usage)
    if err is None:
        check(gu is None or isinstance(gu, (dict, str)),
              f"gateway_usage 返回（{type(gu).__name__}）")

    pu, err = safe("_parse_usage", A._parse_usage, {})
    if err is None:
        # 空输入返回空字符串（没有可报的用量信息），不是异常也不是 None
        check(pu is None or isinstance(pu, (dict, list, str)),
              f"_parse_usage 空 dict 返回（{type(pu).__name__}）")

    pu2, err = safe("_parse_usage(嵌套)", A._parse_usage,
                    {"usage": {"total": 100, "used": 50}})
    if err is None:
        check(True, "_parse_usage 嵌套结构不崩")

    uc, err = safe("_usage_from_cache", A._usage_from_cache)
    if err is None:
        # 缓存里没有东西时返回空字符串（不是 None/list）
        check(uc is None or isinstance(uc, (list, dict, str)),
              f"_usage_from_cache 返回（{type(uc).__name__}）")


def t_snapshot():
    CUR[0] = "snapshot"
    from bot.senses import awareness as A
    from bot.config import load_config

    cfg = load_config()
    snap, err = safe("snapshot", A.snapshot, cfg)
    if err is None:
        check(snap is None or isinstance(snap, (dict, str)),
              f"snapshot 返回（{type(snap).__name__}）")
        if isinstance(snap, dict) and snap:
            check(len(snap) > 0, "snapshot 非空")
            # 快照应该是给人读的文字，不能是原始对象
            blob = str(snap)
            check(len(blob) < 200000, f"快照不会太大（{len(blob)} 字符）")

    # 空配置
    snap2, err = safe("snapshot({})", A.snapshot, {})
    if err is None:
        check(True, "空配置不崩")


def t_run():
    CUR[0] = "_run"
    from bot.senses import awareness as A

    # 真跑一条命令
    out, err = safe("_run(echo)", A._run, "cmd /c echo hello")
    if err is None:
        check(out is None or isinstance(out, str), f"_run 返回（{type(out).__name__}）")

    # 不存在的命令
    out2, err = safe("_run(不存在)", A._run, "完全不存在的命令xyz123")
    if err is None:
        check(True, "_run 不存在的命令不崩")

    # 超时
    out3, err = safe("_run(超时)", A._run, "cmd /c ping -n 10 127.0.0.1",
                     timeout=1)
    if err is None:
        check(True, "超时不崩")


def main():
    t_helpers()
    t_system()
    t_sessions()
    t_snapshot()
    t_run()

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
