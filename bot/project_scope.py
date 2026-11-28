"""判断当前聊的是哪个项目。

为什么需要：用户有十几个项目，每个项目的记忆（改过什么、卡在哪、
用了什么方案）混在一起的话，一来互相干扰判断，二来白占上下文。

做法很轻：从消息里认出项目名/路径，得到一个 project 键；
记忆写入时打上项目标签，读取时只取「当前项目的」+「通用的」。

认不出来就返回空字符串，表示"通用记忆"，行为和以前一样。
"""
import os
import re
from pathlib import Path


def _default_project_root():
    env = os.environ.get("BOT_PROJECT_ROOT")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent


# 项目根目录（用户的习惯：一个文件夹一个项目）。
# 默认是项目自己所在目录，可用 config.local.json 的
# `project_scope.root` 或环境变量 BOT_PROJECT_ROOT 覆盖。
PROJECT_ROOT = _default_project_root()


def configure(cfg=None):
    """从配置里读项目根目录。启动时调用一次。"""
    global PROJECT_ROOT
    root = ((cfg or {}).get("project_scope") or {}).get("root") \
        or os.environ.get("BOT_PROJECT_ROOT") or ""
    if root:
        PROJECT_ROOT = Path(str(root))
    return PROJECT_ROOT

# 这些词太常见，不当作项目线索
_SKIP = {
    "project", "procedure", "server_backup", "github", "pcquick",
    "the", "a", "an", "test", "tmp", "temp", "node_modules", ".venv",
}

# 明确的路径片段
_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s，。；、\"']+")

_cache = {"at": 0.0, "names": []}


def known_projects(ttl=60):
    """项目名列表，缓存 1 分钟。

    缓存短一点：用户随时可能新建项目，认不出来就没法给它建分记忆。
    """
    import time

    now = time.time()
    if _cache["names"] and now - _cache["at"] < ttl:
        return _cache["names"]
    names = []
    try:
        for p in PROJECT_ROOT.iterdir():
            # 只排除隐藏目录和临时目录，_ 开头的项目名是合法的
            if not p.is_dir():
                continue
            n = p.name
            if n.startswith(".") or n in ("__pycache__", "node_modules"):
                continue
            if n.startswith(("_delegate_", "~")):
                continue
            names.append(n)
    except OSError:
        pass
    _cache.update(at=now, names=names)
    return names


def detect(text, fallback=""):
    """从消息里认出项目键。认不出返回 fallback（通常是空串）。

    只认三种明确信号，宁可不认也不乱认：
    1. 完整路径里带了项目目录名
    2. 消息里直接出现了项目名（整个词）
    3. 消息里说了"这个项目/那个项目"且有明确名字
    """
    t = str(text or "")
    if not t.strip():
        return fallback

    names = known_projects()
    if not names:
        return fallback

    # 1) 路径优先，最可靠
    for m in _PATH_RE.finditer(t):
        raw = m.group(0)
        low = raw.lower()
        for n in names:
            # 路径里出现 \项目名\ 或结尾是 \项目名
            if f"\\{n.lower()}\\" in low or low.endswith(f"\\{n.lower()}"):
                return n
        # 直接落在项目根下
        if "pcquick\\project\\" in low:
            tail = raw.split("\\")[-1]
            if tail in names:
                return tail

    # 2) 消息里出现项目名（用词边界，避免 "db" 命中 "debug"）
    low = t.lower()
    best = ""
    for n in names:
        nl = n.lower()
        if nl in _SKIP or len(nl) < 2:
            continue
        # 中文项目名直接子串；英文名要有边界
        if re.search(r"[\u4e00-\u9fff]", nl):
            hit = nl in low
        else:
            hit = re.search(rf"(?<![a-z0-9_-]){re.escape(nl)}(?![a-z0-9_-])", low) is not None
        if hit and len(nl) > len(best):
            best = n

    return best or fallback


def tag_of(project):
    """存进记忆时用的标签。空项目 -> 通用。"""
    return str(project or "").strip() or ""


def is_relevant(item_project, current_project):
    """这条记忆该不该给当前上下文看。

    - 通用记忆（没有项目标签）：永远看
    - 当前项目的：看
    - 别的项目的：不看
    - 当前认不出项目时：只给通用的，避免串味
    """
    ip = str(item_project or "").strip()
    cp = str(current_project or "").strip()
    if not ip:
        return True
    if not cp:
        return False
    return ip == cp
