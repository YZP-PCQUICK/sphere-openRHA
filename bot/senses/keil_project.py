"""Keil 工程文件（.uvprojx）的读写。

为什么单独一个模块：
编译是"调 UV4 跑一下"，而改工程配置（加源文件、改宏定义、调优化等级）
是"改 XML"。两件事风险不同：改配置改错了会导致编译失败甚至工程打不开，
所以这里做得保守——每次都先备份，改完用 XML 解析验证一遍能读回来。

.uvprojx 的结构（实测）：
  Project
    Targets/Target[TargetName]
      TargetOption/TargetArmAds/...      编译器选项（宏、包含路径、优化）
      Groups/Group[GroupName]
        Files/File                          源文件列表

字段名用 Keil 自己的驼峰命名（Define / IncludePath / Optim）。
"""
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

# Keil 的优化等级
OPTIM_LEVELS = {
    0: "不优化（调试用）",
    1: "O1 轻度",
    2: "O2 中等",
    3: "O3 最大",
}


class KeilError(Exception):
    pass


def _backup(path):
    """改之前先备份。返回备份路径。"""
    p = Path(path)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = p.with_suffix(p.suffix + f".bak_{stamp}")
    shutil.copy2(p, bak)
    return bak


def _load(path):
    p = Path(str(path)).expanduser()
    if not p.is_file():
        raise KeilError(f"工程文件不存在：{p}")
    if p.suffix.lower() not in (".uvprojx", ".uvproj"):
        raise KeilError("不是 Keil 工程文件（.uvprojx）")
    try:
        tree = ET.parse(p)
    except ET.ParseError as exc:
        raise KeilError(f"工程文件解析失败：{exc}") from exc
    return p, tree


def _save(path, tree):
    """存盘并验证能读回来。

    直接写 XML 有个坑：Keil 的工程文件开头有 BOM 和特定的编码声明，
    用 ET 写会丢。所以写之前补上 XML 声明，写完再解析一遍确认没写坏。
    """
    p = Path(path)
    body = ET.tostring(tree.getroot(), encoding="unicode")
    text = '<?xml version="1.0" encoding="UTF-8" standalone="no" ?>\n' + body
    try:
        p.write_text(text, encoding="utf-8")
    except OSError as exc:
        raise KeilError(f"写不进去：{exc}") from exc
    # 验证：能重新解析才算真写好了
    try:
        ET.parse(p)
    except ET.ParseError as exc:
        raise KeilError(f"写完读不回来，工程可能坏了：{exc}") from exc


def list_targets(path):
    """列出工程的 target 名。"""
    _, tree = _load(path)
    root = tree.getroot()
    names = []
    for t in root.iter("Target"):
        n = t.findtext("TargetName")
        if n:
            names.append(n.strip())
    return names


def read_info(path, target=""):
    """读工程的配置摘要。只读，不改。"""
    p, tree = _load(path)
    root = tree.getroot()

    tgt = _pick_target(root, target)
    if tgt is None:
        raise KeilError(f"找不到 target：{target or '(默认)'}")

    info = {
        "file": p.name,
        "path": str(p),
        "target": (tgt.findtext("TargetName") or "").strip(),
        "device": "",
        "vendor": "",
        "groups": {},
        "defines": [],
        "includes": [],
        "optim": None,
        "output_name": "",
        "output_dir": "",
        "hex": False,
    }

    for tag, key in (
        ("Device", "device"),
        ("Vendor", "vendor"),
        ("OutputName", "output_name"),
        ("OutputDirectory", "output_dir"),
    ):
        v = tgt.findtext(tag)
        if not v:
            v = tgt.findtext(f"TargetOption/TargetCommonOption/{tag}")
        if v:
            info[key] = v.strip()

    # 宏定义。Keil 把 C 编译器选项放在 TargetArmAds/Cads 下，
    # 其中 Define 直接在 Cads 里，IncludePath 在 Cads/VariousControls 里
    # ——两者层级不一样，用错 XPath 会静默读到空。
    d = tgt.findtext(".//Cads/Define") or tgt.findtext(".//Define")
    if d:
        info["defines"] = [x.strip() for x in d.replace(",", " ").split() if x.strip()]

    inc = tgt.findtext(".//Cads/VariousControls/IncludePath")
    if inc is None:
        inc = tgt.findtext(".//IncludePath")
    if inc:
        info["includes"] = [x.strip() for x in inc.split(";") if x.strip()]

    # 优化等级
    opt = tgt.findtext(".//Optim")
    if opt is not None:
        try:
            info["optim"] = int(opt.strip())
        except ValueError:
            pass

    # 是否生成 hex
    hexf = tgt.findtext(".//CreateHexFile")
    info["hex"] = str(hexf or "").strip() == "1"

    # 分组和文件
    for g in tgt.iter("Group"):
        gname = (g.findtext("GroupName") or "").strip() or "(未命名)"
        files = []
        for f in g.iter("File"):
            fn = f.findtext("FileName")
            fp = f.findtext("FilePath")
            if fn:
                files.append({"name": fn.strip(), "path": (fp or "").strip()})
        info["groups"][gname] = files

    return info


def _pick_target(root, target=""):
    """选目标 target。没指定就取第一个。"""
    targets = list(root.iter("Target"))
    if not targets:
        return None
    if not target:
        return targets[0]
    for t in targets:
        name = (t.findtext("TargetName") or "").strip()
        if name.lower() == str(target).strip().lower():
            return t
    return None


def add_file(path, file_path, group="", target=""):
    """把一个源文件加进工程。

    file_path 可以是绝对路径或相对工程目录的路径。
    重复添加会被跳过（按文件名判断）。
    """
    p, tree = _load(path)
    root = tree.getroot()
    tgt = _pick_target(root, target)
    if tgt is None:
        raise KeilError("找不到 target")

    src = Path(str(file_path)).expanduser()
    if not src.is_file():
        raise KeilError(f"源文件不存在：{src}")

    try:
        rel = src.relative_to(p.parent)
        rel_str = ".\\" + str(rel).replace("/", "\\")
    except ValueError:
        rel_str = str(src)

    groups_el = tgt.find("Groups")
    if groups_el is None:
        groups_el = ET.SubElement(tgt, "Groups")

    # 找目标分组，没有就建
    gname = str(group or "User").strip() or "User"
    group_el = None
    for g in groups_el.findall("Group"):
        if (g.findtext("GroupName") or "").strip().lower() == gname.lower():
            group_el = g
            break
    if group_el is None:
        group_el = ET.SubElement(groups_el, "Group")
        ET.SubElement(group_el, "GroupName").text = gname
        ET.SubElement(group_el, "Files")

    files_el = group_el.find("Files")
    if files_el is None:
        files_el = ET.SubElement(group_el, "Files")

    # 重名跳过
    for f in files_el.findall("File"):
        if (f.findtext("FileName") or "").strip().lower() == src.name.lower():
            return False, f"工程里已经有 {src.name} 了"

    fe = ET.SubElement(files_el, "File")
    ET.SubElement(fe, "FileName").text = src.name
    ET.SubElement(fe, "FileType").text = _file_type(src.suffix)
    ET.SubElement(fe, "FilePath").text = rel_str

    bak = _backup(p)
    _save(p, tree)
    return True, f"加进 {gname} 了（备份：{bak.name}）"


def _file_type(suffix):
    """Keil 的 FileType 编码。"""
    return {
        ".c": "1", ".cpp": "8", ".s": "2", ".asm": "2",
        ".h": "5", ".lib": "4", ".a": "4",
    }.get(suffix.lower(), "1")


def remove_file(path, file_name, target=""):
    """从工程里删掉一个文件（按文件名）。"""
    p, tree = _load(path)
    root = tree.getroot()
    tgt = _pick_target(root, target)
    if tgt is None:
        raise KeilError("找不到 target")

    want = str(file_name).strip().lower()
    removed = 0
    for g in tgt.iter("Group"):
        files_el = g.find("Files")
        if files_el is None:
            continue
        for f in list(files_el.findall("File")):
            if (f.findtext("FileName") or "").strip().lower() == want:
                files_el.remove(f)
                removed += 1
    if not removed:
        return False, f"工程里没有 {file_name}"
    bak = _backup(p)
    _save(p, tree)
    return True, f"删掉了 {removed} 个（备份：{bak.name}）"


def set_options(path, defines=None, includes=None, optim=None,
                output_name=None, hex_file=None, target=""):
    """改编译选项。

    只改传进来的项，没传的保持原样。
    """
    p, tree = _load(path)
    root = tree.getroot()
    tgt = _pick_target(root, target)
    if tgt is None:
        raise KeilError("找不到 target")

    changed = []

    def _cads():
        """拿到 /TargetOption/TargetArmAds/Cads 节点，没有就建。"""
        el = tgt.find("TargetOption/TargetArmAds/Cads")
        if el is None:
            arm = tgt.find("TargetOption/TargetArmAds")
            if arm is None:
                opt = tgt.find("TargetOption")
                if opt is None:
                    opt = ET.SubElement(tgt, "TargetOption")
                arm = ET.SubElement(opt, "TargetArmAds")
            el = ET.SubElement(arm, "Cads")
        return el

    def _various():
        """拿到 Cads/VariousControls（IncludePath 在这层）。"""
        cads = _cads()
        el = cads.find("VariousControls")
        if el is None:
            el = ET.SubElement(cads, "VariousControls")
        return el

    def _set(parent, tag, value):
        el = parent.find(tag)
        if el is None:
            el = ET.SubElement(parent, tag)
        el.text = str(value)

    if defines is not None:
        if isinstance(defines, (list, tuple)):
            val = ",".join(str(d).strip() for d in defines if str(d).strip())
        else:
            val = str(defines).strip()
        _set(_cads(), "Define", val)
        changed.append("宏定义")

    if includes is not None:
        if isinstance(includes, (list, tuple)):
            val = ";".join(str(x).strip() for x in includes if str(x).strip())
        else:
            val = str(includes).strip()
        _set(_various(), "IncludePath", val)
        changed.append("包含路径")

    if optim is not None:
        try:
            o = int(optim)
        except (TypeError, ValueError):
            raise KeilError("优化等级要是 0~3")
        if not (0 <= o <= 3):
            raise KeilError("优化等级要是 0~3")
        _set(_cads(), "Optim", o)
        changed.append(f"优化等级 O{o}")

    if output_name is not None:
        common = tgt.find("TargetOption/TargetCommonOption")
        if common is not None:
            _set(common, "OutputName", str(output_name))
        else:
            _set(tgt, "OutputName", str(output_name))
        changed.append("输出名")

    if hex_file is not None:
        el = tgt.find(".//TargetArmAds/OutputFlag")
        if el is None:
            arm = tgt.find("TargetOption/TargetArmAds")
            if arm is not None:
                el = ET.SubElement(arm, "OutputFlag")
        if el is not None:
            el.text = "1" if hex_file else "0"
            changed.append("生成 HEX")

    if not changed:
        return False, "没有要改的项"

    bak = _backup(p)
    _save(p, tree)
    return True, "改了：" + "、".join(changed) + f"（备份：{bak.name}）"


def add_group(path, group_name, target=""):
    """新建一个分组。"""
    p, tree = _load(path)
    root = tree.getroot()
    tgt = _pick_target(root, target)
    if tgt is None:
        raise KeilError("找不到 target")

    gname = str(group_name).strip()
    if not gname:
        raise KeilError("分组名不能为空")

    groups_el = tgt.find("Groups")
    if groups_el is None:
        groups_el = ET.SubElement(tgt, "Groups")

    for g in groups_el.findall("Group"):
        if (g.findtext("GroupName") or "").strip().lower() == gname.lower():
            return False, f"已经有叫 {gname} 的分组了"

    group_el = ET.SubElement(groups_el, "Group")
    ET.SubElement(group_el, "GroupName").text = gname
    ET.SubElement(group_el, "Files")

    bak = _backup(p)
    _save(p, tree)
    return True, f"建好分组 {gname}（备份：{bak.name}）"
