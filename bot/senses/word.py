"""生成 Word 文档。

用户让写作业/报告/总结时，模型自己把内容想好，这里负责排版成 .docx。
只做真实的文件，不编造"已完成"。
"""
import re
from datetime import datetime
from pathlib import Path

try:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    _OK = True
except ImportError:  # pragma: no cover
    _OK = False

DEFAULT_DIR = Path(r"E:\YZP\Word File")

# 文件名里不能有的字符
_BAD = re.compile(r'[\\/:*?"<>|]')


def available():
    return _OK


def _safe(name):
    return _BAD.sub("_", str(name or "")).strip()[:80] or "文档"


def _set_cjk(doc):
    """中文字体：默认的 Calibri 显示中文会走回退，统一成宋体+小四。"""
    try:
        style = doc.styles["Normal"]
        style.font.name = "宋体"
        style.font.size = Pt(12)
        # 让中文字符也用宋体
        from docx.oxml.ns import qn

        style.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
    except Exception:  # noqa: BLE001
        pass


def _parse_markdown(text):
    """把模型的 Markdown 拆成 (类型, 内容) 列表。

    支持 # 标题、- 列表、空行分段。其余按正文处理。
    """
    rows = []
    for line in str(text or "").split("\n"):
        s = line.rstrip()
        if not s.strip():
            rows.append(("blank", ""))
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", s)
        if m:
            rows.append(("h" + str(len(m.group(1))), m.group(2).strip()))
            continue
        m = re.match(r"^\s*[-*+]\s+(.*)$", s)
        if m:
            rows.append(("li", m.group(1).strip()))
            continue
        m = re.match(r"^\s*(\d+)[.、)]\s+(.*)$", s)
        if m:
            rows.append(("ol", m.group(2).strip()))
            continue
        rows.append(("p", s.strip()))
    return rows


def _topic_dir(title, filename):
    """给这批文档起一个文件夹名。

    用户明确要求"别都堆在 Word File 根目录"，太乱。
    优先按"课程/主题"归并，让同一门课的几次作业进同一个文件夹；
    认不出主题时才退回到按作业号分。
    """
    blob = f"{filename or ''} {title or ''}"

    # 1) 主题优先：标题里常写"机器人专业课程作业：xxx"，取冒号前的部分
    head = str(title or "").strip()
    m = re.match(r"^[#\s]*([^：:]{2,20})[：:]", head)
    if m:
        topic = re.sub(r"[\\/:*?\"<>|#\s]", "", m.group(1)).strip()
        if topic:
            return topic[:20]

    # 2) 标题本身就是课程名（机器人专业课程作业 / 实验报告 之类）
    flat = re.sub(r"[#\s]", "", head)
    for kw in ("课程作业", "课程设计", "实验报告", "课程报告"):
        if kw in flat and len(flat) <= 20:
            return flat[:20]

    # 3) 文件名/标题里带明确课程关键词
    for kw in ("课程作业", "课程设计", "实验报告", "课程报告"):
        if kw in blob:
            return kw

    # 4) 认不出主题才按作业号分
    m = re.search(r"作业\s*([0-9]+)", blob) or re.search(r"第\s*([0-9]+)\s*次", blob)
    if m:
        return f"作业{m.group(1)}"

    # 5) 兜底：取标题里第一个像名字的片段，截短
    base = str(title or Path(str(filename or "")).stem or "文档")
    base = re.sub(r"^[#\s]+", "", base)
    m = re.match(r"^《([^》]{2,12})》", base)
    if m:
        return m.group(1)[:12]
    base = re.sub(r"[\\/:*?\"<>|]", "", base).strip()
    base = re.split(r"[，,、。：:\s]", base)[0]
    return base[:12] or "文档"


def write(content, title=None, filename=None, out_dir=None, group=True):
    """把内容写成 docx。返回 (路径, 说明)。

    group=True 时自动建一层子文件夹，避免根目录被一堆散文件铺满。
    out_dir 明确给了就按给的来，不再套子目录。
    """
    if not _OK:
        return None, "没装 python-docx（pip install python-docx）"

    body = str(content or "").strip()
    if not body:
        return None, "内容为空"

    title = str(title or "").strip()
    if not filename:
        stamp = datetime.now().strftime("%m%d_%H%M")
        filename = f"{_safe(title or '文档')}_{stamp}.docx"
    if not filename.lower().endswith(".docx"):
        filename += ".docx"

    root = Path(out_dir or DEFAULT_DIR)
    if out_dir or not group:
        folder = root
    else:
        folder = root / _safe(_topic_dir(title, filename))

    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, f"目录建不了：{exc}"

    path = folder / _safe(Path(filename).stem)
    path = path.with_suffix(".docx")

    doc = Document()
    _set_cjk(doc)

    if title:
        h = doc.add_heading(title, level=0)
        h.alignment = WD_ALIGN_PARAGRAPH.CENTER

    for kind, text in _parse_markdown(body):
        if kind == "blank":
            continue
        if kind.startswith("h"):
            lvl = min(int(kind[1:]), 4)
            doc.add_heading(text, level=lvl)
        elif kind == "li":
            doc.add_paragraph(text, style="List Bullet")
        elif kind == "ol":
            doc.add_paragraph(text, style="List Number")
        else:
            p = doc.add_paragraph(text)
            p.paragraph_format.first_line_indent = Pt(24)  # 首行缩进两字
            p.paragraph_format.line_spacing = 1.5

    try:
        doc.save(str(path))
    except OSError as exc:
        return None, f"存不了：{exc}"
    return str(path), f"写好了，{path.stat().st_size // 1024}KB"
