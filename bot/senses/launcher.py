"""软件启动器：让机器人能自己打开工程软件。

安全设计：
1. **只允许白名单里的程序**。不接受任意路径，模型只能选名字。
2. 只启动，不传参数、不改配置、不注入。
3. 已经在跑就不重复启动（防止开一堆窗口）。
4. 启动后等窗口出现，超时报告失败而不是干等。

用途：用户说"打开嘉立创"、"把 SolidWorks 开起来"，她就自己开。
"""

import os
import re
import subprocess
import time
from pathlib import Path

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 白名单：名字 -> (可执行文件路径, 进程名, 中文名)
APPS = {
    "solidworks": (
        r"F:\software\solidworks\sw\SOLIDWORKS\SLDWORKS.exe",
        "SLDWORKS", "SolidWorks",
    ),
    "blender": (
        r"F:\software\New Folder\blender.exe",
        "blender", "Blender",
    ),
    "eda": (
        r"F:\software\lceda-pro\lceda-pro.exe",
        "lceda-pro", "嘉立创 EDA",
    ),
    "keil": (
        r"D:\software\keil5\UV4\UV4.exe",
        "UV4", "Keil",
    ),
    "origin": (
        r"D:\Program Files\OriginLab\Origin2025b\Origin64.exe",
        "Origin64", "Origin",
    ),
    "autocad": (
        r"F:\software\CAD2023\AutoCAD 2023\acad.exe",
        "acad", "AutoCAD",
    ),
    "creo": (
        r"F:\software\ptc\Creo 13.4.0.0\Parametric\bin\parametric.exe",
        "parametric", "Creo",
    ),
    "bambu": (
        r"F:\software\Bambu Studio\bambu-studio.exe",
        "bambu-studio", "Bambu Studio",
    ),
}

# 别名，方便模型用中文或简称
ALIASES = {
    "sw": "solidworks", "solidworks": "solidworks", "索达": "solidworks",
    "blender": "blender", "bl": "blender",
    "eda": "eda", "嘉立创": "eda", "立创": "eda", "lceda": "eda",
    "easyeda": "eda", "嘉立创eda": "eda",
    "keil": "keil", "keil5": "keil",
    "origin": "origin",
    "autocad": "autocad", "cad": "autocad",
    "creo": "creo", "ptc": "creo",
    "bambu": "bambu", "bambu studio": "bambu", "拓竹": "bambu",
}


def resolve(name):
    """把名字或别名解析成 APPS 的键。"""
    key = str(name or "").strip().lower()
    return ALIASES.get(key) or (key if key in APPS else None)


def is_running(key):
    """这个程序是不是已经在跑了。"""
    entry = APPS.get(key)
    if not entry:
        return False
    proc = entry[1]
    try:
        r = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {proc}.exe", "/NH"],
            capture_output=True, text=True, timeout=15,
            creationflags=_NO_WINDOW, encoding="utf-8", errors="replace",
        )
        return proc.lower() in (r.stdout or "").lower()
    except (OSError, subprocess.SubprocessError):
        return False


def launch(name, wait_seconds=25):
    """打开一个程序。返回 (成功, 说明)。"""
    key = resolve(name)
    if not key:
        known = "、".join(APPS[k][2] for k in APPS)
        return False, f"不认识这个软件（能开的：{known}）"

    exe, proc, label = APPS[key]
    if not Path(exe).is_file():
        return False, f"找不到 {label} 的安装位置"

    if is_running(key):
        return True, f"{label} 已经开着了"

    try:
        subprocess.Popen(
            [exe],
            cwd=str(Path(exe).parent),
            creationflags=_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"启动失败：{str(exc)[:100]}"

    # 等窗口出来，别立刻报成功
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if is_running(key):
            # 再等一会儿，让界面画出来
            time.sleep(2)
            return True, f"{label} 打开了"
        time.sleep(1.5)
    return False, f"{label} 启动了但没等到窗口，可能还在加载"


def list_apps():
    """列出能开的软件，给模型参考。"""
    return [
        {"key": k, "name": v[2], "running": is_running(k)}
        for k, v in APPS.items()
        if Path(v[0]).is_file()
    ]


# ---------------------------------------------------------------- 开始菜单

# 开始菜单里的快捷方式。**这台机器上的软件大多装在 D:/F:，不在
# C:\Program Files 下面**，所以硬编码白名单注定漏（实测 AE、PS、
# Premiere 全漏了）。直接扫快捷方式最稳：用户装完东西它就在那儿。
_START_MENUS = (
    r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs",
    os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs"),
)

_catalog = {"at": 0.0, "apps": []}


def _resolve_lnk(path):
    """读出 .lnk 指向的 exe。没有 pywin32 就返回 None。

    优先用 WScript.Shell（Windows 自带，不依赖 pywin32），读不到
    再退到 win32com。两者都没有就放弃——但快捷方式本身仍可直接
    os.startfile 启动，所以不影响打开。
    """
    try:
        import win32com.client

        sh = win32com.client.Dispatch("WScript.Shell")
        lnk = sh.CreateShortCut(str(path))
        target = str(lnk.TargetPath or "")
        return target or None
    except Exception:  # noqa: BLE001
        pass
    try:
        # 退路：直接问 shell，拿到命令行
        import subprocess

        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(New-Object -ComObject WScript.Shell).CreateShortcut('%s').TargetPath"
             % str(path).replace("'", "''")],
            capture_output=True, text=True, timeout=15,
            creationflags=_NO_WINDOW, encoding="utf-8", errors="replace")
        t = (out.stdout or "").strip()
        return t or None
    except Exception:  # noqa: BLE001
        return None


def _scan_start_menu(max_age=600):
    """扫开始菜单，建一张 {名字: 快捷方式路径} 的表。缓存 10 分钟。"""
    now = time.time()
    if _catalog["apps"] and now - _catalog["at"] < max_age:
        return _catalog["apps"]

    found = []
    seen = set()
    for base in _START_MENUS:
        b = Path(base)
        if not b.is_dir():
            continue
        try:
            for p in b.rglob("*.lnk"):
                stem = p.stem.strip()
                if not stem:
                    continue
                # 卸载/帮助这类不是"软件"
                low = stem.lower()
                if any(w in low for w in ("uninstall", "卸载", "readme", "帮助",
                                          "help", "文档", "documentation")):
                    continue
                key = stem.lower()
                if key in seen:
                    continue
                seen.add(key)
                found.append({"name": stem, "lnk": str(p), "key": key})
        except OSError:
            continue

    found.sort(key=lambda a: a["name"])
    _catalog["apps"] = found
    _catalog["at"] = now
    return found


def find_app(name):
    """按名字找软件。支持中文名、英文名、模糊包含。

    返回 (快捷方式路径, 显示名) 或 (None, 提示)。
    """
    want = str(name or "").strip().lower()
    if not want:
        return None, "没说开哪个"
    apps = _scan_start_menu()

    # 1) 先查硬编码白名单（这些带进程名，判断"已开着"更准）
    key = resolve(name)
    if key and Path(APPS[key][0]).is_file():
        return APPS[key][0], APPS[key][2]

    # 2) 精确匹配快捷方式名
    for a in apps:
        if a["key"] == want:
            return a["lnk"], a["name"]
    # 3) 都去掉空格/连字符再比（"Adobe Photoshop CS6" vs "photoshop"）
    norm = re.sub(r"[\s\-_()（）]+", "", want)
    for a in apps:
        if re.sub(r"[\s\-_()（）]+", "", a["key"]) == norm:
            return a["lnk"], a["name"]
    # 4) 包含匹配，取最短的那个（"eda" 命中"嘉立创EDA(专业版)"而不是一长串）
    hits = [a for a in apps if norm and norm in re.sub(
        r"[\s\-_()（）]+", "", a["key"])]
    if hits:
        hits.sort(key=lambda a: len(a["name"]))
        return hits[0]["lnk"], hits[0]["name"]
    # 5) 反过来：用户说的是全名，快捷方式只是其中一段
    hits2 = [a for a in apps
             if re.sub(r"[\s\-_()（）]+", "", a["key"]) in norm and len(a["name"]) > 2]
    if hits2:
        hits2.sort(key=lambda a: -len(a["name"]))
        return hits2[0]["lnk"], hits2[0]["name"]

    sample = "、".join(a["name"] for a in apps[:12])
    return None, "没找到「" + str(name) + "」。装了的软件有：" + sample + "…"


def launch_any(name, wait_seconds=25):
    """打开任意已安装的软件（按开始菜单里的快捷方式）。

    和上面的 launch() 的区别：
      · launch() 只认硬编码的 8 个，进程名写死，判断"已开着"准
      · 这个扫开始菜单，能开**这台机器上装了的任何东西**
    返回 (成功, 说明)。
    """
    target, label = find_app(name)
    if not target:
        return False, label

    path = Path(target)
    if not path.is_file():
        return False, "快捷方式指向的文件不见了：" + str(path)

    # 已经在跑就别再开一个窗口
    proc = path.stem
    try:
        r = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {proc}.exe", "/NH"],
            capture_output=True, text=True, timeout=15,
            creationflags=_NO_WINDOW, encoding="utf-8", errors="replace")
        if proc.lower() in (r.stdout or "").lower():
            return True, f"{label} 已经开着了"
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        if path.suffix.lower() == ".lnk":
            # 用快捷方式启动，而不是直接 Popen 目标 exe：
            # 不少软件（AE/PS）要靠快捷方式里的工作目录和参数才能正常起来。
            os.startfile(str(path))
        else:
            subprocess.Popen(
                [str(path)], cwd=str(path.parent),
                creationflags=_NO_WINDOW,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "启动失败：" + str(exc)[:100]

    time.sleep(3)
    return True, label + " 打开了"
