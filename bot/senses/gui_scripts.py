"""特定软件的操作脚本库。

有些软件没有 API，只能点界面。这里把常见操作预置成脚本，
比让模型临场想坐标可靠得多。

每个脚本都是一个函数，返回 steps 列表给 Gui.run_steps()。
坐标全部用「窗口内相对坐标」，并且优先用 click_text（控件名），
这样换分辨率、换语言版本都不容易失效。

已验证的软件：
- 记事本：确定可用（DocumentControl 读内容）

未验证（按官方 UI 布局推测，需要实测调整）：
- MeshLab / SPSS / Cinema 4D / FinalMesh
"""

# 各软件的窗口标题关键词
WINDOWS = {
    "meshlab": "MeshLab",
    "spss": "IBM SPSS Statistics",
    "cinema4d": "Cinema 4D",
    "finalmesh": "FinalMesh",
    "notepad": "Notepad",
}


def notepad_write(text):
    """记事本：输入文字。已验证。"""
    return [
        {"act": "click", "x": 300, "y": 150},
        {"act": "key", "keys": "ctrl+end"},
        {"act": "type", "text": text},
    ]


def meshlab_open_file(path):
    """MeshLab：导入一个模型文件。

    实测确认：MeshLab 工具栏按钮有明确控件名 "Import Mesh"，
    比走菜单 File → Open 可靠得多（实测菜单项在 UI 树里看不到）。
    """
    return [
        {"act": "wait", "seconds": 2},           # 等启动完成
        {"act": "click_text", "text": "Import Mesh"},
        {"act": "wait", "seconds": 1.5},         # 等文件对话框
        {"act": "type", "text": path},
        {"act": "key", "keys": "enter"},
        {"act": "wait", "seconds": 4},           # 等模型加载
        {"act": "screenshot"},
    ]


def meshlab_export(path):
    """MeshLab：导出当前模型。

    工具栏 "Export Mesh" 按钮，实测有明确控件名。
    """
    return [
        {"act": "click_text", "text": "Export Mesh"},
        {"act": "wait", "seconds": 1.5},
        {"act": "type", "text": path},
        {"act": "key", "keys": "enter"},
        {"act": "wait", "seconds": 2},
        {"act": "screenshot"},
    ]


def meshlab_snapshot():
    """MeshLab：存一张当前视图截图（工具栏 Save snapshot）。"""
    return [
        {"act": "click_text", "text": "Save snapshot"},
        {"act": "wait", "seconds": 1.5},
        {"act": "screenshot"},
    ]


def meshlab_filters():
    """MeshLab：打开 Filters 菜单（用于后续选滤镜）。"""
    return [
        {"act": "click_text", "text": "Filters"},
        {"act": "wait", "seconds": 0.5},
        {"act": "screenshot"},
    ]


def spss_open_data(path):
    """SPSS：打开一个数据文件。

    菜单：File → Open → Data...
    """
    return [
        {"act": "wait", "seconds": 3},           # SPSS 启动很慢
        {"act": "click_text", "text": "File"},
        {"act": "wait", "seconds": 0.5},
        {"act": "click_text", "text": "Open"},
        {"act": "wait", "seconds": 0.5},
        {"act": "click_text", "text": "Data"},
        {"act": "wait", "seconds": 1.5},
        {"act": "type", "text": path},
        {"act": "key", "keys": "enter"},
        {"act": "wait", "seconds": 3},
        {"act": "screenshot"},
    ]


def spss_run_analysis(menu, submenu):
    """SPSS：跑一个分析。

    例：spss_run_analysis("Analyze", "Descriptive Statistics")
    """
    return [
        {"act": "click_text", "text": menu},
        {"act": "wait", "seconds": 0.6},
        {"act": "click_text", "text": submenu},
        {"act": "wait", "seconds": 1.5},
        {"act": "screenshot"},
    ]


def cinema4d_new_scene():
    """Cinema 4D：新建场景。"""
    return [
        {"act": "wait", "seconds": 5},           # C4D 启动很慢
        {"act": "key", "keys": "ctrl+n"},
        {"act": "wait", "seconds": 1},
        {"act": "screenshot"},
    ]


def cinema4d_add_object(kind):
    """Cinema 4D：加一个基础物体。

    kind 例："Cube" / "Sphere" / "Cylinder"
    菜单：创建 → 对象 → 具体类型（中文版）
    """
    return [
        {"act": "click_text", "text": "创建"},
        {"act": "wait", "seconds": 0.5},
        {"act": "click_text", "text": kind},
        {"act": "wait", "seconds": 1},
        {"act": "screenshot"},
    ]


def cinema4d_render():
    """Cinema 4D：渲染当前场景。"""
    return [
        {"act": "key", "keys": "ctrl+r"},
        {"act": "wait", "seconds": 3},
        {"act": "screenshot"},
    ]


def finalmesh_open(path):
    """FinalMesh：打开文件。"""
    return [
        {"act": "wait", "seconds": 3},
        {"act": "key", "keys": "ctrl+o"},
        {"act": "wait", "seconds": 1.5},
        {"act": "type", "text": path},
        {"act": "key", "keys": "enter"},
        {"act": "wait", "seconds": 3},
        {"act": "screenshot"},
    ]


# 脚本注册表：模型可以用这些名字
SCRIPTS = {
    "notepad_write": (notepad_write, "记事本：输入文字（已验证）"),
    "meshlab_open": (meshlab_open_file, "MeshLab：打开模型"),
    "meshlab_export": (meshlab_export, "MeshLab：导出模型"),
    "meshlab_snapshot": (meshlab_snapshot, "MeshLab：存视图截图"),
    "meshlab_filters": (meshlab_filters, "MeshLab：打开滤镜菜单"),
    "spss_open": (spss_open_data, "SPSS：打开数据文件"),
    "spss_analyze": (spss_run_analysis, "SPSS：跑分析"),
    "c4d_new": (cinema4d_new_scene, "Cinema 4D：新建场景"),
    "c4d_add": (cinema4d_add_object, "Cinema 4D：加基础物体"),
    "c4d_render": (cinema4d_render, "Cinema 4D：渲染"),
    "finalmesh_open": (finalmesh_open, "FinalMesh：打开文件"),
}


def get_script(name, *args):
    """取一个预置脚本并填参数。"""
    entry = SCRIPTS.get(str(name))
    if not entry:
        return None
    fn, _desc = entry
    try:
        return fn(*args)
    except TypeError:
        return fn()


def list_scripts():
    return [
        {"name": k, "desc": v[1]}
        for k, v in SCRIPTS.items()
    ]


def window_for(script_name):
    """脚本对应哪个窗口关键词。"""
    if script_name.startswith("meshlab"):
        return WINDOWS["meshlab"]
    if script_name.startswith("spss"):
        return WINDOWS["spss"]
    if script_name.startswith("c4d"):
        return WINDOWS["cinema4d"]
    if script_name.startswith("finalmesh"):
        return WINDOWS["finalmesh"]
    if script_name.startswith("notepad"):
        return WINDOWS["notepad"]
    return ""
