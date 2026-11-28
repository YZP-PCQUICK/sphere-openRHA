"""只读文件访问：给她"看"的能力，但物理上无法写。

安全设计（代码里不存在任何写函数）：
1. 白名单目录：只有列出的根目录下的文件可读
2. 敏感目录拒绝：.ssh / .env / 凭据 / 浏览器数据 一律拒绝
3. 符号链接解析：resolve() 后再校验，防止用 link/junction 逃逸
4. 输出截断：防止把整个代码库塞进上下文
5. 隐藏文件默认不列

这个模块**没有** write / delete / move / rename / execute 函数。
"""

import os
import re
from pathlib import Path

HOME = Path(os.path.expanduser("~"))

# 绝对禁止触碰的路径片段（小写比较）
_DENY_PARTS = {
    ".ssh", ".gnupg", ".aws", ".azure", ".kube",
    ".env", ".netrc", ".npmrc", ".pypirc",
    "credentials", "credential",
    "cookies", "login data", "local state", "web data",
    "id_rsa", "id_ed25519",
}

# 绝对禁止的目录前缀（完整路径小写）
_DENY_PREFIXES = (
    str(HOME / ".ssh").lower(),
    str(HOME / ".claude" / ".credentials.json").lower(),
    str(HOME / ".codex" / "auth.json").lower(),
    str(HOME / ".workbuddy" / "security").lower(),
)

# 单次返回的最大字符数
MAX_CHARS = 4000
# 单个目录最多列多少项
MAX_ENTRIES = 120
# 最大可读文件大小
MAX_FILE_BYTES = 20 * 1024 * 1024   # 纯文本上限，太小的值会把 EDA 工程这类直接拒掉


class Denied(Exception):
    """路径被安全策略拒绝。"""


def _norm(path):
    try:
        return Path(path).expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        raise Denied("路径无法解析")


def check_allowed(path, allowed_roots):
    """公开的白名单检查。其他模块（比如 docs）读文件前该先调它。"""
    return _check_allowed(_norm(path), allowed_roots)


def _check_allowed(p, allowed_roots):
    """三层校验：在白名单内 + 不在敏感名单 + 不是敏感前缀。"""
    text = str(p).lower()
    if any(text.startswith(pre) for pre in _DENY_PREFIXES):
        raise Denied("敏感路径")
    for part in p.parts:
        if part.lower() in _DENY_PARTS:
            raise Denied(f"敏感目录 {part}")
    for root in allowed_roots:
        try:
            if p == root or p.is_relative_to(root):
                return
        except (ValueError, OSError):
            continue
    raise Denied("不在允许范围内")


def resolve_roots(cfg):
    """从配置读出白名单目录。"""
    raw = (cfg.get("senses") or {}).get("file_roots") or []
    roots = []
    for item in raw:
        try:
            p = Path(str(item)).expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            continue
        if p.exists():
            roots.append(p)
    return roots


def list_dir(path, allowed_roots, limit=MAX_ENTRIES):
    """列目录。跳过隐藏文件和敏感项。"""
    p = _norm(path)
    _check_allowed(p, allowed_roots)
    if not p.is_dir():
        raise Denied("不是目录")
    rows = []
    try:
        entries = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
    except OSError:
        raise Denied("无法读取目录")
    for entry in entries[:limit]:
        name = entry.name
        if name.startswith("."):
            continue
        if name.lower() in _DENY_PARTS:
            continue
        try:
            if entry.is_dir():
                rows.append(f"[目录] {name}")
            else:
                size = entry.stat().st_size
                rows.append(f"{name}  ({size:,} 字节)")
        except OSError:
            continue
    if not rows:
        return "（空目录或全部被过滤）"
    return "\n".join(rows)


def read_file(path, allowed_roots, max_chars=MAX_CHARS):
    """读文本文件。大文件截断，二进制拒绝。"""
    p = _norm(path)
    _check_allowed(p, allowed_roots)
    if not p.is_file():
        raise Denied("不是文件")
    try:
        size = p.stat().st_size
    except OSError:
        raise Denied("无法读取")
    if size > MAX_FILE_BYTES:
        raise Denied(f"文件太大（{size:,} 字节，上限 {MAX_FILE_BYTES:,}）")
    try:
        data = p.read_bytes()
    except OSError:
        raise Denied("读取失败")
    if b"\x00" in data[:1024]:
        raise Denied("看起来是二进制文件")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("gbk", errors="replace")
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n…（已截断，原文件 {len(text):,} 字符）"
    return text


def search_files(pattern, allowed_roots, limit=40):
    """按文件名搜索（不读内容）。支持通配符。

    主控写【查】时**经常给通配符**（实测 `{"op":"find","pattern":"*.pdf"}`），
    原来一律按子串匹配，拿 `*.pdf` 去比文件名 —— 一个都匹配不上，
    明明有 50 个 pdf 却回"没有找到"。用户看到的是"它找不到文件"。
    所以带 * 或 ? 的按 glob 处理，其余仍按子串（`关键词` 比全名好写）。
    """
    if not pattern or len(pattern) < 2:
        raise Denied("关键词太短")
    import fnmatch

    raw = pattern.strip()
    needle = raw.lower()
    # 带通配符的按 glob 走；其余按子串（`关键词` 比全名好写）。
    if any(ch in raw for ch in "*?["):
        globpat = needle
    else:
        globpat = "*" + needle + "*"
    hits = []
    # 16 个根目录全盘 rglob 会跑几分钟（.venv/node_modules 里几十万文件），
    # 所以限深度 + 跳过这些目录，并且有时间预算。
    SKIP = {"node_modules", ".venv", "venv", "__pycache__", ".git",
            "dist", "build", ".cache", "site-packages", "$RECYCLE.BIN"}
    import time as _t

    deadline = _t.time() + 20
    for root in allowed_roots:
        if len(hits) >= limit or _t.time() > deadline:
            break
        try:
            stack = [(root, 0)]
            while stack and len(hits) < limit and _t.time() < deadline:
                cur, depth = stack.pop()
                if depth > 6:
                    continue
                try:
                    for entry in os.scandir(cur):
                        if entry.name in SKIP:
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append((entry.path, depth + 1))
                            elif entry.is_file() and fnmatch.fnmatch(
                                    entry.name.lower(), globpat):
                                hits.append(entry.path)
                                if len(hits) >= limit:
                                    break
                        except OSError:
                            continue
                except OSError:
                    continue
        except Exception:  # noqa: BLE001
            continue
    return "\n".join(hits) if hits else "没有找到"


# ---------- 给模型看的工具说明 ----------

TOOL_SPEC = """你可以查看用户电脑上的文件，但**只能读，不能改**。

可用操作（把请求写成一行 JSON）：
{"op":"list","path":"<目录>"}          列出目录内容
{"op":"read","path":"<文件>"}          读文件内容
{"op":"find","pattern":"<关键词>"}     按文件名搜索

规则：
- 路径必须是你被允许的目录下的
- 敏感目录（.ssh、.env、凭据、浏览器数据）一律拒绝
- 大文件会自动截断
- 你**没有**写入、删除、修改文件的能力，也不要假装有"""
