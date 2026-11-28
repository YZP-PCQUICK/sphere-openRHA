"""自造工具：模型缺能力时写一段代码，经用户批准后装进来。

为什么需要：
能力是写死的 16 个工具。遇上没覆盖的需求（查温度、读某个软件的状态…），
模型只能硬凑或编——刚问显卡占用时它就是自己编了一大段然后报错。
每补一个能力都要改代码，这条路永远补不完。

所以让模型自己写。但**绝不允许它自动装**，因为：
- 它写的代码可能有删文件、发网络、读密钥的操作，而它自己意识不到
- 装错了会长期带病运行，越晚发现越难查

流程（每一步都缺一不可）：
  1. 模型输出【造工具】{"name":"...","why":"...","code":"..."}
  2. 系统**只登记不执行**，把代码原文发给用户
  3. 用户回「批准」→ 落盘 + 自检 + 注册
  4. 用户回「不」→ 丢弃

安全约束（安装前后都检查）：
- 代码里出现删文件/网络/执行外部命令/读密钥 → 直接拒绝，不给用户看
- 安装前在受限环境里跑一遍自检用例，跑不通不装
- 装进去的工具只能被【查】类调用，不参与写操作
"""
import ast
import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from .config import DATA_DIR, ROOT

TOOLS_DIR = ROOT / "bot" / "tools_dynamic"
PENDING_FILE = DATA_DIR / "tool_proposals.json"

# 危险操作：出现任何一个就拒绝。不用正则模糊匹配，宁可误杀。
_FORBIDDEN_CALLS = {
    "eval", "exec", "compile", "__import__", "open", "input",
    "os.system", "os.popen", "os.remove", "os.unlink", "os.rmdir",
    "os.removedirs", "os.rename", "os.replace", "os.mkdir", "os.makedirs",
    "shutil.rmtree", "shutil.move", "shutil.copy", "shutil.copy2",
    "subprocess.run", "subprocess.Popen", "subprocess.call",
    "subprocess.check_output", "subprocess.check_call",
    "socket.socket", "socket.create_connection",
    "urllib.request.urlopen", "requests.get", "requests.post",
    "pickle.loads", "pickle.load", "marshal.loads",
    "pathlib.Path.write_text", "pathlib.Path.write_bytes",
    "pathlib.Path.unlink", "pathlib.Path.rmdir",
}

# 允许的顶层导入。
#
# 注意这里**故意不含 os**：os 能列出、删除、改名文件，
# 哪怕只是 os.listdir 也等于给了用户整个磁盘的目录结构。
# 沙箱里也没有 __import__，所以就算写了 import os 也跑不起来，
# 这里是第二道防线。
_ALLOWED_IMPORTS = {
    "re", "json", "math", "random", "collections", "itertools",
    "functools", "statistics", "string", "textwrap", "typing", "dataclasses",
}

_FORBIDDEN_IMPORTS = {
    "subprocess", "socket", "shutil", "requests", "urllib", "http",
    "ftplib", "smtplib", "telnetlib", "pickle", "marshal", "ctypes",
    "importlib", "builtins", "multiprocessing", "threading", "asyncio",
    "tempfile", "sqlite3", "webbrowser", "winreg", "win32api", "msvcrt",
}

# 名字格式：小写字母开头，只允许小写/数字/下划线，2~24 字符
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,23}$")


class Rejected(Exception):
    pass


def _scan_code(code):
    """静态检查。返回违规原因列表，空表示通过。"""
    problems = []
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"语法错误：{exc.msg}（第 {exc.lineno} 行）"]

    for node in ast.walk(tree):
        # 导入检查
        if isinstance(node, ast.Import):
            for a in node.names:
                root = a.name.split(".")[0]
                if root in _FORBIDDEN_IMPORTS:
                    problems.append(f"禁止导入 {a.name}")
                elif root not in _ALLOWED_IMPORTS:
                    problems.append(f"未在白名单里的模块 {a.name}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in _FORBIDDEN_IMPORTS:
                problems.append(f"禁止导入 {node.module}")
            elif root and root not in _ALLOWED_IMPORTS:
                problems.append(f"未在白名单里的模块 {node.module}")

        # 危险调用检查
        elif isinstance(node, ast.Call):
            name = _call_name(node.func)
            if name in _FORBIDDEN_CALLS:
                problems.append(f"禁止调用 {name}")

        # 属性访问：挡 obj.system / obj.popen 这类绕过
        elif isinstance(node, ast.Attribute):
            full = _attr_name(node)
            if full in _FORBIDDEN_CALLS:
                problems.append(f"禁止访问 {full}")

    return problems


def _call_name(func):
    """把 ast 的调用目标还原成 'os.system' 这种形式。"""
    parts = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        parts.append(func.id)
    return ".".join(reversed(parts))


def _attr_name(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _load():
    try:
        d = json.loads(PENDING_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d):
    PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PENDING_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(PENDING_FILE)


def _safe_builtins(collector=None):
    """受限的 builtins。

    只给计算需要的：类型转换、容器、聚合。
    刻意**不给** open / eval / exec / __import__ / getattr / setattr /
    globals / locals / vars / dir / compile / input——
    这些要么直接能读写文件，要么能绕过属性白名单拿到任意对象。
    """
    b = {
        "len": len, "str": str, "int": int, "float": float, "bool": bool,
        "list": list, "dict": dict, "set": set, "tuple": tuple,
        "min": min, "max": max, "sum": sum, "sorted": sorted, "range": range,
        "enumerate": enumerate, "zip": zip, "abs": abs, "round": round,
        "any": any, "all": all, "map": map, "filter": filter, "repr": repr,
        "isinstance": isinstance, "pow": pow, "divmod": divmod,
        "Exception": Exception, "ValueError": ValueError,
        "TypeError": TypeError, "KeyError": KeyError, "IndexError": IndexError,
        "ZeroDivisionError": ZeroDivisionError, "AttributeError": AttributeError,
        "NameError": NameError, "RuntimeError": RuntimeError,
        "StopIteration": StopIteration, "NotImplementedError": NotImplementedError,
        "True": True, "False": False, "None": None,
    }
    if collector is not None:
        b["print"] = lambda *a, **k: collector.append(" ".join(map(str, a)))
    else:
        b["print"] = lambda *a, **k: None
    # 注意：这里不给 __import__。工具代码里写 import os 会在 exec 时
    # 因为找不到 __import__ 直接报错——这是有意的，
    # 需要 os 之类的能力请用我们内置的【查】操作，不要自造。
    b["__build_class__"] = __build_class__
    return b


# 属性黑名单：这些属性一旦被访问就能拿到底层对象、进而逃逸沙箱
_FORBIDDEN_ATTRS = {
    "__class__", "__bases__", "__subclasses__", "__mro__", "__globals__",
    "__code__", "__closure__", "__func__", "__self__", "__dict__",
    "__getattribute__", "__setattr__", "__delattr__", "__loader__",
    "__spec__", "__import__", "__builtins__", "__reduce__", "__reduce_ex__",
    "gi_frame", "cr_frame", "f_globals", "f_locals", "func_globals",
}


def _check_attrs(code):
    """扫代码里有没有访问逃逸用的属性。"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_ATTRS:
            bad.append(f"禁止访问属性 .{node.attr}")
    return bad


def _run_isolated(code, arg, timeout_s=8):
    """在子线程里跑工具，超时就放弃。

    为什么要超时：模型写的循环可能不终止（`while True`），
    会把整个服务线程卡死。线程没法强杀，所以超时后只是不再等它——
    这也是为什么工具代码必须短小、只做查询。
    """
    result = {"out": None, "err": ""}
    collected = []
    sandbox = {}

    def _target():
        try:
            exec(  # noqa: S102
                compile(code, "<tool>", "exec"),
                {"__builtins__": _safe_builtins(collected)},
                sandbox,
            )
            fn = sandbox.get("run")
            if not callable(fn):
                result["err"] = "代码里没有 run() 函数"
                return
            out = fn(arg)
            if isinstance(out, (list, tuple)):
                out = "\n".join(map(str, out))
            elif out is None:
                out = "\n".join(collected)
            result["out"] = str(out)[:4000]
        except Exception as exc:  # noqa: BLE001
            result["err"] = f"{type(exc).__name__}: {str(exc)[:200]}"

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        return None, f"超时（>{timeout_s}s），代码可能有死循环"
    if result["err"]:
        return None, result["err"]
    return result["out"], ""


def _scan_all(code):
    """静态检查全做一遍。返回违规列表。"""
    return _scan_code(code) + _check_attrs(code)


class ToolForge:
    """提案、审批、安装。"""

    def __init__(self, cfg=None):
        self.cfg = cfg or {}
        self.lock = threading.RLock()
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)

    # ---------- 提案 ----------

    def propose(self, name, why, code):
        """模型提一个工具。返回 (提案 id, 说明)，失败返回 (None, 原因)。"""
        name = str(name or "").strip()
        code = str(code or "").strip()
        why = str(why or "").strip()

        if not _NAME_RE.match(name):
            return None, "工具名要小写字母开头、只含小写字母数字下划线，2~24 字符"

        # 已存在同名的不覆盖——覆盖等于悄悄改掉一个在用的工具
        if (TOOLS_DIR / f"{name}.py").exists():
            return None, f"已经有叫 {name} 的工具了，换个名字"
        # 待审列表里也不能重名：否则批一次会装出两个同名文件，
        # 后装的把先装的盖掉，而且两个提案都显示"安装成功"
        with self.lock:
            for existing in _load().values():
                if existing.get("name") == name:
                    return None, f"「{name}」还在等你审批，先批或先取消它"

        if not code:
            return None, "没给代码"
        if len(code) > 4000:
            return None, "代码太长了（上限 4000 字符）"

        problems = _scan_all(code)
        if problems:
            return None, "代码有安全隐患，已拒绝：\n- " + "\n- ".join(problems[:6])

        tid = f"{name}_{int(time.time())}"
        with self.lock:
            d = _load()
            d[tid] = {
                "name": name,
                "why": why,
                "code": code,
                "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
            _save(d)
        return tid, "等你批准"

    def pending(self):
        with self.lock:
            return dict(_load())

    def cancel(self, tid=""):
        with self.lock:
            d = _load()
            if not tid:
                n = len(d)
                _save({})
                return n
            if tid in d:
                d.pop(tid)
                _save(d)
                return 1
            return 0

    # ---------- 安装 ----------

    def install(self, tid):
        """安装一个已批准的提案。返回 (成功?, 说明)。"""
        with self.lock:
            d = _load()
            item = d.get(tid)
            if not item:
                return False, "找不到这个提案（可能已安装或已取消）"

            name = item["name"]
            code = item["code"]

            # 二次检查：提案存盘期间可能被人改过
            problems = _scan_all(code)
            if problems:
                return False, "代码安全检查没通过：\n- " + "\n- ".join(problems[:6])

            ok, note = self._selftest(name, code)
            if not ok:
                return False, f"自检没通过，没装：{note}"

            target = TOOLS_DIR / f"{name}.py"
            try:
                target.write_text(code, encoding="utf-8")
            except OSError as exc:
                return False, f"写文件失败：{exc}"

            d.pop(tid, None)
            _save(d)
            self._reload()
            return True, f"装好了：{name}"

    def _selftest(self, name, code):
        """在受限环境里跑一遍：能加载、有 run()、不崩、不超时。"""
        out, err = _run_isolated(code, "", timeout_s=8)
        if err:
            return False, err
        if out is None:
            return False, "run('') 没有返回内容"
        return True, ""

    def _reload(self):
        """让 engine 重新扫一遍工具目录。"""
        try:
            from .engine import reload_dynamic_tools

            reload_dynamic_tools()
        except Exception:  # noqa: BLE001
            pass

    # ---------- 使用 ----------

    def tools(self):
        """已装好的工具：名字 → 说明。"""
        out = {}
        for p in sorted(TOOLS_DIR.glob("*.py")):
            if p.name.startswith("_"):
                continue
            out[p.stem] = ""
        return out

    def run(self, name, arg=""):
        """跑一个已装工具。失败返回 None。"""
        path = TOOLS_DIR / f"{name}.py"
        if not path.exists():
            return None
        try:
            code = path.read_text(encoding="utf-8")
        except OSError:
            return None
        out, err = _run_isolated(code, arg, timeout_s=10)
        return out if not err else f"（工具出错：{err}）"
