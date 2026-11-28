"""按格式读文件内容：Word / PDF / Excel / PPT / 压缩包 / 纯文本。

为什么要单独一个模块：
原来的 files.read_file 见二进制就拒，等于所有办公文档都读不了。
用户问"这份 Word 里写了什么""这个 PDF 多少页""压缩包里有什么"，
都得靠这里。

安全：
- 只读，绝不修改原文件
- 压缩包只列清单和读小文本，不解压到磁盘（防 zip 炸弹）
- 每个格式都有大小上限
"""
import io
import os
import re
import zipfile
from pathlib import Path

MAX_BYTES = 40 * 1024 * 1024      # 单文件上限
MAX_CHARS = 20000                 # 输出正文上限
MAX_ZIP_ENTRIES = 200             # 压缩包最多列这么多条
MAX_ZIP_TEXT = 20000              # 压缩包里单个文本最多读这么多

TEXT_EXT = {".txt", ".md", ".py", ".js", ".mjs", ".ts", ".json", ".yaml", ".yml",
            ".xml", ".html", ".htm", ".css", ".c", ".h", ".cpp", ".hpp", ".java",
            ".csv", ".log", ".ini", ".cfg", ".conf", ".sh", ".bat", ".ps1", ".sql",
            ".obj", ".mtl", ".step", ".stp", ".iges", ".igs", ".gcode", ".nc",
            ".sldprt.prt", ".v", ".sv", ".vhd", ".ino", ".ld", ".hex"}
DOC_EXT = {".docx", ".pdf", ".xlsx", ".xls", ".pptx", ".ppt", ".doc"}
ZIP_EXT = {".zip", ".jar", ".apk", ".epub", ".whl", ".3mf"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
MEDIA_EXT = {".mp4", ".mp3", ".wav", ".avi", ".mkv", ".flv"}

# 工程类格式
EDA_EXT = {".eprj", ".eprj2", ".epro", ".epro2", ".elib"}   # 嘉立创 EDA（SQLite）
MESH_EXT = {".stl"}                                          # 3D 网格（二进制或 ASCII）
CAD3D_EXT = {".step", ".stp", ".iges", ".igs", ".obj"}       # 三维交换格式
PROTEL_EXT = {".sch", ".brd", ".pcbdoc", ".schdoc"}          # Altium
KICAD_EXT = {".kicad_pcb", ".kicad_sch"}
SPSS_EXT = {".sav"}
DB_EXT = {".db", ".sqlite", ".sqlite3"}


def _fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def _clip(text, limit=MAX_CHARS):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + f"\n…（已截断，共 {len(text):,} 字）"


# ---------- 各格式 ----------

def _read_docx(p):
    from docx import Document

    doc = Document(str(p))
    parts = []
    for para in doc.paragraphs:
        t = para.text.strip()
        if t:
            parts.append(t)
    # 表格里也常有内容
    for tbl in doc.tables:
        for row in tbl.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    body = "\n".join(parts)
    return f"【Word，{len(doc.paragraphs)} 段，{len(doc.tables)} 个表格】\n" + _clip(body)


def _read_pdf(p):
    from pypdf import PdfReader

    r = PdfReader(str(p))
    n = len(r.pages)
    parts = []
    for i, page in enumerate(r.pages[:50], 1):
        try:
            t = (page.extract_text() or "").strip()
        except Exception:  # noqa: BLE001 - 单页坏了不影响其他页
            t = ""
        if t:
            parts.append(f"--- 第 {i} 页 ---\n{t}")
    body = "\n".join(parts)
    head = f"【PDF，共 {n} 页"
    if n > 50:
        head += "，只读了前 50 页"
    head += "】\n"
    if not body.strip():
        return head + "（这个 PDF 是扫描件或图片版，提取不到文字）"
    return head + _clip(body)


def _read_xlsx(p):
    import openpyxl

    wb = openpyxl.load_workbook(str(p), read_only=True, data_only=True)
    parts = []
    for ws in wb.worksheets[:10]:
        rows = []
        for row in ws.iter_rows(values_only=True, max_row=100):
            cells = [str(c) for c in row if c is not None]
            if cells:
                rows.append(" | ".join(cells))
        if rows:
            parts.append(f"--- 工作表 {ws.title} ---\n" + "\n".join(rows))
    wb.close()
    return f"【Excel，{len(wb.sheetnames)} 个工作表】\n" + _clip("\n".join(parts))


def _read_pptx(p):
    try:
        from pptx import Presentation

        pr = Presentation(str(p))
        parts = []
        for i, slide in enumerate(pr.slides[:40], 1):
            texts = []
            for shape in slide.shapes:
                try:
                    if hasattr(shape, "text") and shape.text.strip():
                        texts.append(shape.text.strip())
                except Exception:  # noqa: BLE001
                    continue
            if texts:
                parts.append(f"--- 第 {i} 页 ---\n" + "\n".join(texts))
        head = f"【PPT，共 {len(pr.slides)} 页】\n"
        return head + _clip("\n".join(parts))
    except Exception:  # noqa: BLE001
        # python-pptx 对损坏的图片引用很脆弱，加载或遍历都可能抛。
        # 这时退回直接解析 XML（PPT 本质是 zip）。
        return _read_pptx_xml(p)


def _read_pptx_xml(p, err=None):
    """python-pptx 打不开时，直接读 zip 里的 slide XML 抠文字。"""
    import re

    ns = re.compile(r"<a:t>(.*?)</a:t>", re.S)
    with zipfile.ZipFile(str(p)) as z:
        slides = sorted(
            [n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)],
            key=lambda s: int(re.findall(r"\d+", s)[-1]),
        )
        parts = []
        for i, name in enumerate(slides, 1):
            try:
                xml = z.read(name).decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                continue
            texts = [t.strip() for t in ns.findall(xml) if t.strip()]
            if texts:
                parts.append(f"--- 第 {i} 页 ---\n" + "\n".join(texts))
        head = f"【PPT，共 {len(slides)} 页】（用兼容模式读取）\n"
        if not parts:
            head += "（没提取到文字，可能是纯图片版）\n"
        return head + _clip("\n".join(parts))


def _read_zip(p):
    """只列清单 + 读里面的小文本，不解压到磁盘。"""
    with zipfile.ZipFile(str(p)) as z:
        infos = z.infolist()
        lines = [f"【压缩包，{len(infos)} 个条目】"]
        total = sum(i.file_size for i in infos)
        lines.append(f"解压后共 {_fmt_size(total)}")
        for info in infos[:MAX_ZIP_ENTRIES]:
            name = info.filename
            if info.is_dir():
                lines.append(f"  [目录] {name}")
            else:
                lines.append(f"  {name}  ({_fmt_size(info.file_size)})")
        if len(infos) > MAX_ZIP_ENTRIES:
            lines.append(f"  …还有 {len(infos) - MAX_ZIP_ENTRIES} 个")

        # 挑几个小的文本文件读一下内容
        texts = []
        for info in infos:
            if info.is_dir() or info.file_size > 200 * 1024:
                continue
            ext = os.path.splitext(info.filename)[1].lower()
            if ext not in TEXT_EXT:
                continue
            try:
                raw = z.read(info)[:MAX_ZIP_TEXT]
                try:
                    t = raw.decode("utf-8")
                except UnicodeDecodeError:
                    t = raw.decode("gbk", errors="replace")
                texts.append(f"--- {info.filename} ---\n{t[:2000]}")
            except Exception:  # noqa: BLE001
                continue
            if len(texts) >= 3:
                break
        if texts:
            lines.append("\n其中几个文本文件的内容：")
            lines.append(_clip("\n".join(texts), 6000))
        return "\n".join(lines)


def _read_eda(p):
    """嘉立创 EDA 工程（.eprj/.epro 等）是 SQLite 数据库。

    直接把表名列出来意义不大，重点看里面有什么对象：
    器件、网络、图层、原理图页。
    """
    import sqlite3

    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cur.fetchall()]
        lines = [f"【嘉立创 EDA 工程，{len(tables)} 张表】"]

        hints = []
        for t in tables:
            try:
                cur.execute(f'SELECT COUNT(*) FROM "{t}"')
                n = cur.fetchone()[0]
            except Exception:  # noqa: BLE001
                continue
            if n == 0:
                continue
            # 只报像"实体"的表，跳过大量元数据表
            if any(k in t.lower() for k in ("device", "component", "part",
                                            "net", "wire", "sheet", "symbol",
                                            "footprint", "layer", "board")):
                hints.append(f"  {t}: {n} 条")

        if hints:
            lines.append("主要数据：")
            lines.extend(hints[:15])
        else:
            lines.append("表：" + "、".join(tables[:12]))
    finally:
        conn.close()
    return "\n".join(lines)


def _read_stl(p):
    """STL 分二进制和 ASCII 两种。二进制读三角面数。"""
    size = p.stat().st_size
    with open(p, "rb") as fh:
        head = fh.read(84)
    # 二进制 STL：80 字节头 + 4 字节面数 + 每面 50 字节
    if len(head) >= 84 and size > 84:
        import struct

        n = struct.unpack("<I", head[80:84])[0]
        expected = 84 + n * 50
        if abs(expected - size) < 100:
            return (f"【3D 模型（STL 二进制）】\n"
                    f"三角面 {n:,} 个，文件 {size/1048576:.1f}MB")
    # ASCII STL
    txt = head.decode("utf-8", errors="replace")
    if "solid" in txt.lower()[:100]:
        with open(p, "r", encoding="utf-8", errors="replace") as fh:
            n = sum(1 for line in fh if line.strip().lower().startswith("facet"))
        return f"【3D 模型（STL 文本）】\n三角面 {n:,} 个，文件 {size/1048576:.1f}MB"
    return f"【3D 模型（STL）】{size/1048576:.1f}MB"


def _read_step(p):
    """STEP/IGES：只取文件头里的元信息，正文是几何数据没阅读价值。"""
    lines = []
    with open(p, "r", encoding="utf-8", errors="replace") as fh:
        for _ in range(60):
            line = fh.readline()
            if not line:
                break
            lines.append(line.rstrip())
    head = "\n".join(lines)
    info = []
    for key in ("FILE_DESCRIPTION", "FILE_NAME", "FILE_SCHEMA"):
        m = re.search(rf"{key}\s*\((.*?)\)", head, re.S)
        if m:
            info.append(f"  {key}: {m.group(1).strip()[:120]}")
    return "【STEP 三维模型】\n" + ("\n".join(info) or head[:300])


def _read_obj(p):
    """OBJ：数一下顶点/面，顺带读材质名。

    三维导出动辄上百 MB，不能整体读进内存，边读边数。
    """
    verts = faces = 0
    mtl = ""
    with open(p, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("v "):
                verts += 1
            elif line.startswith("f "):
                faces += 1
            elif line.startswith("mtllib") and not mtl:
                mtl = line.strip()[7:]
    return (f"【OBJ 三维模型】\n顶点 {verts:,}，面 {faces:,}"
            + (f"，材质文件 {mtl}" if mtl else ""))


def _read_spss(p):
    """SPSS .sav：不装 pyreadstat 也能读出条目数（文件头里有）。"""
    try:
        import pyreadstat  # noqa: F401

        _, meta = pyreadstat.read_sav(str(p), metadataonly=True)
        cols = list(meta.column_names or [])
        return (f"【SPSS 数据】\n{meta.number_rows:,} 行 × {meta.number_columns} 列\n"
                f"变量：{'、'.join(cols[:20])}")
    except ImportError:
        pass
    # 退回读文件头：.sav 里 case 数在固定偏移
    with open(p, "rb") as fh:
        fh.seek(0)
        tag = fh.read(4)
    if tag == b"$FL2":
        return f"【SPSS 数据文件】{p.stat().st_size/1024:.0f}KB\n（装了 pyreadstat 才能读变量）"
    return f"【SPSS 数据文件】{p.stat().st_size/1024:.0f}KB"


def _read_db(p):
    """通用 SQLite：列出表和行数。"""
    import sqlite3

    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cur.fetchall()]
        rows = []
        for t in tables[:20]:
            try:
                cur.execute(f'SELECT COUNT(*) FROM "{t}"')
                rows.append(f"  {t}: {cur.fetchone()[0]} 行")
            except Exception:  # noqa: BLE001
                continue
        return f"【SQLite 数据库，{len(tables)} 张表】\n" + "\n".join(rows)
    finally:
        conn.close()


def _read_3mf(p):
    """3MF 是 zip 包，里面有 3D 模型和元信息。"""
    with zipfile.ZipFile(str(p)) as z:
        names = z.namelist()
        lines = [f"【3MF 三维模型，{len(names)} 个条目】"]
        for n in names[:15]:
            if n.endswith("/"):
                continue
            lines.append(f"  {n}")
        # 尝试读元信息
        for meta in ("Metadata/Slic3r_PE_model.config", "3D/3dmodel.model"):
            if meta in names:
                try:
                    t = z.read(meta).decode("utf-8", errors="replace")[:800]
                    lines.append(f"\n--- {meta} ---\n{t}")
                except Exception:  # noqa: BLE001
                    pass
                break
        return _clip("\n".join(lines))


def _read_image(p):
    """图片：只说尺寸/格式/色彩模式，内容交给视觉模型。"""
    try:
        from PIL import Image

        with Image.open(str(p)) as im:
            extra = ""
            try:
                exif = im.getexif()
                if exif:
                    shot = exif.get(36867) or exif.get(306)  # DateTimeOriginal
                    if shot:
                        extra = f"，拍摄于 {shot}"
            except Exception:  # noqa: BLE001
                pass
            return (f"【图片】{im.width}×{im.height}，{im.format}，{im.mode}{extra}\n"
                    f"（要了解画面内容，直接让我看图）")
    except Exception as exc:  # noqa: BLE001
        return f"【图片】读不出尺寸：{str(exc)[:80]}"


def _read_media(p):
    """音视频：能拿时长就拿，拿不到只说大小。"""
    size = p.stat().st_size
    info = f"{_fmt_size(size)}"
    try:
        import subprocess

        ff = None
        cands = ["ffprobe", r"F:\software\ffmpeg\bin\ffprobe.exe",
                 r"F:\software\GPT\GPT-SoVITS-beta\ffprobe.exe",
                 r"D:\software\ffmpeg\bin\ffprobe.exe"]
        # 顺带扫一遍常见安装盘
        import glob as _glob

        for base in (r"F:\software\*\bin\ffprobe.exe", r"D:\software\*\bin\ffprobe.exe"):
            cands.extend(_glob.glob(base)[:3])
        for cand in cands:
            try:
                subprocess.run([cand, "-version"], capture_output=True, timeout=5)
                ff = cand
                break
            except Exception:  # noqa: BLE001
                continue
        if ff:
            out = subprocess.run(
                [ff, "-v", "quiet", "-show_entries",
                 "format=duration:stream=width,height,codec_name",
                 "-of", "json", str(p)],
                capture_output=True, text=True, timeout=15,
            ).stdout
            import json as _json

            d = _json.loads(out or "{}")
            dur = float((d.get("format") or {}).get("duration") or 0)
            if dur:
                m, s = divmod(int(dur), 60)
                info += f"，时长 {m}分{s}秒"
            for st in (d.get("streams") or [])[:1]:
                if st.get("width"):
                    info += f"，{st['width']}×{st['height']}"
                if st.get("codec_name"):
                    info += f"，{st['codec_name']}"
    except Exception:  # noqa: BLE001
        pass
    return f"【影音文件】{info}\n（内容我看不了，只能给你这些元信息）"


def _read_text(p):
    raw = p.read_bytes()
    try:
        return _clip(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return _clip(raw.decode("gbk", errors="replace"))


# ---------- 入口 ----------

def describe(p):
    """不解内容，只说这是什么文件、多大。"""
    p = Path(str(p))
    ext = p.suffix.lower()
    kind = ("文档" if ext in DOC_EXT else "压缩包" if ext in ZIP_EXT
            else "图片" if ext in IMAGE_EXT else "影音" if ext in MEDIA_EXT
            else "文本" if ext in TEXT_EXT else "文件")
    # **文件不存在/读不到时必须给人话。**
    # 原来直接 p.stat()，抛 `FileNotFoundError: 系统找不到指定的文件`——
    # 用户发来一个已经删掉或移动过的路径，机器人直接崩在这里，
    # 回话是一整段英文 traceback。read_any 有 is_file() 保护，
    # describe 漏了。
    try:
        size = p.stat().st_size
    except OSError:
        return f"{kind}：{p.name}（读不到文件信息）"
    return f"{kind}：{p.name}（{_fmt_size(size)}）"


def read_any(path, max_chars=MAX_CHARS):
    """读任意文件。返回 (内容, 说明)。读不了就返回 (None, 原因)。"""
    p = Path(str(path or "")).expanduser()
    if not p.is_file():
        return None, "文件不存在"
    try:
        size = p.stat().st_size
    except OSError:
        return None, "读不到文件信息"
    ext = p.suffix.lower()
    # 这些格式是边读边统计的（流式），不吃内存，可以放宽体积限制
    # .jsonl 同理：会话文件动辄几十 MB，但 session_turns 是逐行扫的
    STREAM_EXT = {".obj", ".stl", ".step", ".stp", ".iges", ".igs", ".jsonl"}
    limit = MAX_BYTES if ext not in STREAM_EXT else 500 * 1024 * 1024
    if size > limit:
        return None, f"文件太大（{_fmt_size(size)}，上限 {_fmt_size(limit)}）"
    try:
        if ext == ".docx":
            body = _read_docx(p)
        elif ext == ".pdf":
            body = _read_pdf(p)
        elif ext in (".xlsx", ".xlsm"):
            body = _read_xlsx(p)
        elif ext == ".pptx":
            body = _read_pptx(p)
        elif ext in EDA_EXT:
            body = _read_eda(p)
        elif ext in MESH_EXT:
            body = _read_stl(p)
        elif ext in (".step", ".stp", ".iges", ".igs"):
            body = _read_step(p)
        elif ext == ".obj":
            body = _read_obj(p)
        elif ext == ".3mf":
            body = _read_3mf(p)
        elif ext in SPSS_EXT:
            body = _read_spss(p)
        elif ext in DB_EXT:
            body = _read_db(p)
        elif ext in ZIP_EXT:
            body = _read_zip(p)
        elif ext == ".jsonl":
            # Claude Code 的会话记录。文件很大（实测单文件 81MB）、
            # 且绝大多数行是快照/附件这类与对话无关的东西，
            # 直接当文本读会超体积上限、或者把原始 JSON 端给用户。
            from . import claude_sessions

            turns = claude_sessions.session_turns(p, limit=80)
            body = claude_sessions.render_turns(turns) or "（这个会话里没有对话正文）"
        elif ext in TEXT_EXT or ext == "":
            body = _read_text(p)
        elif ext in IMAGE_EXT:
            body = _read_image(p)
        elif ext in MEDIA_EXT:
            body = _read_media(p)
        elif ext in (".doc", ".ppt", ".xls"):
            return None, f"这是老版 {ext} 格式，存成新版（docx/pptx/xlsx）我才能读"
        else:
            # 未知格式：试着当文本读，含 \x00 就放弃
            raw = p.read_bytes()[:2048]
            if b"\x00" in raw:
                return None, f"不认识的二进制格式（{ext or '无扩展名'}）"
            body = _read_text(p)
    except ImportError as exc:
        return None, f"缺少解析库：{exc}"
    except zipfile.BadZipFile:
        return None, "压缩包已损坏"
    except Exception as exc:  # noqa: BLE001
        return None, f"读取出错：{type(exc).__name__}: {str(exc)[:100]}"

    return _clip(body, max_chars), f"{describe(p)}"
