"""成果归档：把各工具产出的文件按项目归到一个固定位置。

背景：
- 各工具（CAD/Blender/Origin/GUI）的产物原本落在 data/ 下，那是**临时目录**，
  清理器 7 天就删。用户真正要的 DXF、模型、图，会连同临时文件一起消失。
- 而且平铺在 data/cad/ 里，项目一多就分不清哪个文件属于哪个活。

规则：
    有项目名  -> <归档根>/<项目名>/<工具>/<文件>
    没项目名  -> <归档根>/_临时/<工具>/<日期>/<文件>

归档根目录默认是 `data/output`，可在 config.local.json 里覆盖：

    "archive": {"root": "D:/code/output"}

项目名来自对话里认出的话题（见 project_scope），认不出就进 _临时。
"""
import os
import re
import shutil
from datetime import datetime
from pathlib import Path


def _default_root():
    """没配置时的默认归档位置：项目自带的 data/output。"""
    env = os.environ.get("BOT_OUTPUT_ROOT")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "data" / "output"


# 归档根目录。configure() 会用配置里的值覆盖它。
OUTPUT_ROOT = _default_root()


def configure(cfg=None):
    """从配置里读归档根目录。启动时调用一次。"""
    global OUTPUT_ROOT
    root = ((cfg or {}).get("archive") or {}).get("root") \
        or os.environ.get("BOT_OUTPUT_ROOT") or ""
    if root:
        OUTPUT_ROOT = Path(str(root))
    return OUTPUT_ROOT

# 工具名 -> 子目录名
_TOOL_DIR = {
    "cad": "CAD",
    "solidworks": "SolidWorks",
    "blender": "Blender",
    "origin": "Origin",
    "keil": "Keil",
    "gui": "GUI",
    "images": "图片",
    "word": "文档",
    "browser": "网页",
    "code": "代码",
}

_BAD = re.compile(r'[\\/:*?"<>|\s]+')


def _safe(name, fallback="未命名"):
    s = _BAD.sub("_", str(name or "")).strip("_")
    return (s[:40] or fallback)


def archive(src_path, tool="other", project="", name=None):
    """把产物挪到归档目录。返回 (新路径, 说明)。

    挪不动（文件不存在/被占用）就返回原路径，不阻断主流程。
    """
    src = Path(str(src_path or "")).expanduser()
    if not src.is_file():
        return str(src), "源文件不存在"

    tool_dir = _TOOL_DIR.get(str(tool or "").lower(), _safe(tool, "其他"))
    if project:
        folder = OUTPUT_ROOT / _safe(project) / tool_dir
    else:
        folder = (OUTPUT_ROOT / "_临时" / tool_dir
                  / datetime.now().strftime("%m%d"))

    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return str(src), f"建目录失败：{exc}"

    dst = folder / _safe(name or src.name, src.name)
    if not dst.suffix and src.suffix:
        dst = dst.with_suffix(src.suffix)
    # 重名就加序号，别覆盖之前做的东西。
    # 原来上限 99，到了就直接跳出、**没改名**，于是文件被覆盖。
    # 实测一天之内同一个目录就堆到 render_99，之后 6 次渲染
    # 全落回 render.png 互相覆盖，只剩最后一张。
    if dst.exists():
        i = 2
        while dst.exists():
            dst = dst.with_name(f"{dst.stem.rsplit('_', 1)[0] if dst.stem.rsplit('_', 1)[-1].isdigit() else dst.stem}_{i}{dst.suffix}")
            i += 1
            if i > 9999:
                break

    try:
        shutil.move(str(src), str(dst))
        return str(dst), "已归档"
    except (OSError, shutil.Error) as exc:
        return str(src), f"挪不过去：{exc}"


def archive_many(paths, tool="other", project=""):
    """一批文件一起归档，返回 {原路径: 新路径}。"""
    out = {}
    for p in paths or []:
        new, _ = archive(p, tool, project)
        if new:
            out[str(p)] = new
    return out


def archive_fields(result, fields, tool, project=""):
    """把 result 字典里指定字段指向的文件挪进归档目录，就地改值。

    各工具的结果结构不同，用这个统一处理，省得每处写一遍。
    """
    if not isinstance(result, dict):
        return result
    for k in fields:
        v = result.get(k)
        if not v:
            continue
        try:
            new, _ = archive(v, tool=tool, project=project)
            if new:
                result[k] = new
        except Exception:  # noqa: BLE001
            continue
    return result

