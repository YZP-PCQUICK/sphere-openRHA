"""用标准库 sys.settrace 做行覆盖率采集（本机装不了 coverage 包）。

## 为什么自己写
`pip install coverage` 在这台机器上失败（代理连不上 PyPI）。
但 `sys.settrace` 是标准库，能拿到每一行执行记录，做"哪些行跑过"
足够了——没有分支覆盖那么精细，但对"这个函数到底有没有被执行过"
这个核心问题完全够用。

## 用法
    import covmin
    covmin.start()
    ...跑测试...
    covmin.report(["bot"])
"""

import os
import sys
import threading

_lock = threading.Lock()
_hits = {}          # {文件绝对路径: set(行号)}
_active = False
_root = None


def _norm(path):
    try:
        return os.path.normcase(os.path.abspath(path))
    except Exception:  # noqa: BLE001
        return path


def _trace(frame, event, arg):
    if not _active:
        return None
    if event == "line":
        fn = frame.f_code.co_filename
        if _root and not _norm(fn).startswith(_root):
            return _trace
        with _lock:
            _hits.setdefault(fn, set()).add(frame.f_lineno)
    return _trace


def start(root=None):
    """开始采集。root 是只采集这个目录下的文件。"""
    global _active, _root
    if root:
        _root = _norm(root)
    _active = True
    threading.settrace(_trace)
    sys.settrace(_trace)


def stop():
    global _active
    _active = False
    sys.settrace(None)
    threading.settrace(None)


# ---------- 子进程支持 ----------
#
# origin 的绘图跑在独立子进程里（`origin_plot_worker.py`），主进程的
# `sys.settrace` 看不到它，于是那个文件永远显示 6% 覆盖率——不是没测，
# 是统计不到。
#
# 做法：主进程通过环境变量把"输出目录"传下去，子进程在**启动时**
# 自动挂 trace、退出时把命中写成一个 json。子进程只需在入口最前面
# 调一次 `covmin.subprocess_hook()`；主进程 report 时自动把这些
# json 合并进来。

_CHILD_ENV = "COVMIN_DIR"


def subprocess_hook(root=None):
    """子进程入口调用：挂 trace + 退出时落盘。没设环境变量就什么都不做。"""
    import atexit
    import json as _json

    out_dir = os.environ.get(_CHILD_ENV)
    if not out_dir:
        return False
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError:
        return False
    start(root=root)

    def _dump():
        try:
            stop()
            p = os.path.join(out_dir, "cov_%d.json" % os.getpid())
            data = {k: sorted(v) for k, v in _hits.items() if v}
            with open(p, "w", encoding="utf-8") as fh:
                _json.dump(data, fh)
        except Exception:  # noqa: BLE001
            pass

    atexit.register(_dump)
    return True


def merge_child_files(out_dir):
    """把子进程写的覆盖率 json 合并进当前统计。返回合并了几个文件。"""
    import glob as _glob
    import json as _json

    n = 0
    for p in _glob.glob(os.path.join(out_dir, "cov_*.json")):
        try:
            with open(p, encoding="utf-8") as fh:
                data = _json.load(fh)
            for path, lines in (data or {}).items():
                with _lock:
                    _hits.setdefault(path, set()).update(lines)
            n += 1
        except Exception:  # noqa: BLE001
            continue
    return n


def reset():
    with _lock:
        _hits.clear()


def _executable_lines(path):
    """用 ast 找出这个文件里"可能被执行"的行（跳过注释/空行/文档串）。"""
    import ast

    try:
        src = open(path, encoding="utf-8", errors="replace").read()
        tree = ast.parse(src)
    except (OSError, SyntaxError):
        return set()

    lines = set()
    for node in ast.walk(tree):
        # 有 lineno 的语句节点才算可执行
        if isinstance(node, ast.stmt):
            # 跳过纯 docstring
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
                    and isinstance(node.value.value, str):
                continue
            if getattr(node, "lineno", None):
                lines.add(node.lineno)
    return lines


def report(roots, min_lines=20, show_missing=True):
    """打印覆盖率。roots 可以是目录或文件列表。"""
    import glob

    exts = (".py",)
    files = []
    for r in roots:
        if os.path.isdir(r):
            for dirpath, _dirs, names in os.walk(r):
                if "__pycache__" in dirpath:
                    continue
                for n in names:
                    if n.endswith(exts):
                        files.append(os.path.join(dirpath, n))
        elif os.path.isfile(r):
            files.append(r)
        else:
            files.extend(glob.glob(r, recursive=True))

    rows = []
    for f in sorted(set(files)):
        exe = _executable_lines(f)
        if len(exe) < min_lines:
            continue
        hit = _hits.get(f) or _hits.get(_norm(f)) or set()
        # 也按规范化路径找一遍
        if not hit:
            for k, v in _hits.items():
                if _norm(k) == _norm(f):
                    hit = v
                    break
        covered = len(exe & hit)
        pct = (covered / len(exe) * 100.0) if exe else 100.0
        rows.append((pct, f, covered, len(exe), sorted(exe - hit)))

    rows.sort()
    print("\n" + "=" * 70)
    print("覆盖率（按行）")
    print("=" * 70)
    total_covered = sum(r[2] for r in rows)
    total_lines = sum(r[3] for r in rows)
    for pct, f, cov, tot, miss in rows:
        rel = os.path.relpath(f)
        flag = "" if pct >= 70 else ("  ← 低" if pct >= 30 else "  ← 极低")
        print(f"{pct:5.1f}%  {cov:5d}/{tot:<5d}  {rel}{flag}")
        if show_missing and pct < 50 and miss:
            s = ",".join(str(x) for x in miss[:18])
            more = "" if len(miss) <= 18 else f" …+{len(miss)-18}"
            print(f"        未覆盖行：{s}{more}")

    if total_lines:
        print("-" * 70)
        print(f"合计 {total_covered}/{total_lines} = "
              f"{total_covered/total_lines*100:.1f}%")
    print(f"文件数 {len(rows)}")
    return rows


# ---------- 分批跑的累积 ----------
#
# 真软件那批（SolidWorks/Origin）跑一次要十几分钟，和快速集一起跑
# 会超时。所以支持"分批跑、累积合并"：每批结束时把命中存进一个
# 持久文件，下次启动自动读回来。

_ACCUM = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "_cov_accum.json")


def save_accum():
    """把当前命中合并进持久文件。"""
    import json as _json

    try:
        old = {}
        if os.path.isfile(_ACCUM):
            with open(_ACCUM, encoding="utf-8") as fh:
                old = _json.load(fh) or {}
        for k, v in _hits.items():
            old.setdefault(k, [])
            old[k] = sorted(set(old[k]) | set(v))
        with open(_ACCUM, "w", encoding="utf-8") as fh:
            _json.dump(old, fh)
        return len(old)
    except Exception:  # noqa: BLE001
        return 0


def load_accum():
    """把持久文件里的命中共进当前统计。返回合并了几个文件。"""
    import json as _json

    try:
        if not os.path.isfile(_ACCUM):
            return 0
        with open(_ACCUM, encoding="utf-8") as fh:
            data = _json.load(fh) or {}
        for path, lines in data.items():
            with _lock:
                _hits.setdefault(path, set()).update(lines)
        return len(data)
    except Exception:  # noqa: BLE001
        return 0


def clear_accum():
    try:
        os.remove(_ACCUM)
    except OSError:
        pass
