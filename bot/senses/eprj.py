"""嘉立创 EDA Pro 工程文件生成（.eprj）。

## 重大发现：.eprj 是 SQLite 数据库

之前以为它是私有二进制格式、只能靠 GUI 操作。实测用 `sqlite3` 打开：

    SQLite format 3
    29 张表：projects / schematics / documents / devices / components ...

原理图的实际内容在 `documents.dataStr` 里：

    "base64" + base64(gzip(纯文本 JSON-lines))

解出来是一行一个 JSON 数组：

    ["DOCTYPE", "SCH", "1.1"]
    ["HEAD", {"originX": 0, "originY": 0, "version": "2", "maxId": 3201}]
    ["COMPONENT", "e1", "", 0, 0, 0, 0, {}, 0]
    ["WIRE", "e984", [[575, 685, 575, 690]], "st6", 0]
    ["POLY", "e399", [540, 710, 1110, 710], false, "st6", 0]
    ["ATTR", "e33", "e1", "Symbol", "uuid", ...]

**这意味着可以完全脱离 GUI 生成 PCB 工程文件**——
不用 UIA、不用点按钮、不用开软件。写 SQLite + 压缩文本就行。

## 能做什么

- 创建空白工程（projects/schematics/documents 三张表）
- 画原理图：导线（WIRE）、多边形（POLY）
- 加元件（COMPONENT + ATTR 引用器件库 uuid）
- 导出/导入 JSON 便于调试

## 限制（诚实说明）

- **生成的是原理图骨架**，不是"设计好的电路"。
  真正的电路设计要懂电气规则，这里只提供能画图的底层能力。
- **器件库 uuid 得从已有工程里抄**。器件定义在 `devices` 表，
  每个器件有固定 uuid（嘉立创官方的库），凭空编的 uuid 打开会找不到器件。
- 没验证过"生成的工程能被嘉立创正常打开"——这一步需要实机测试。
"""
import base64
import binascii
import gzip
import json
import shutil
import sqlite3
import uuid as _uuid
from datetime import datetime
from pathlib import Path

from ..config import DATA_DIR

# 原理图 docType
DOC_TYPE_SCH = "1"
DOC_TYPE_PCB = "2"

# 单位：嘉立创原理图坐标是 0.01 英寸（mil 的百分之一），
# 实测 A4 图纸范围约 0~1200。
GRID = 10          # 默认栅格


def new_uuid():
    """生成嘉立创风格的 32 位十六进制 uuid。"""
    return _uuid.uuid4().hex


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ts():
    return str(int(datetime.now().timestamp()))


# ---------- 内容编解码 ----------

def encode_content(lines):
    """把 JSON-lines 列表编码成 dataStr 格式。

    lines: [["DOCTYPE","SCH","1.1"], ["HEAD",{...}], ...]
    """
    text = "\n".join(
        json.dumps(ln, ensure_ascii=False, separators=(",", ":"))
        for ln in lines
    )
    raw = text.encode("utf-8")
    packed = gzip.compress(raw)
    return "base64" + base64.b64encode(packed).decode("ascii")


def decode_content(data_str):
    """把 dataStr 解回 JSON-lines 列表。

    **坏数据必须返回空列表，不能抛异常。**
    `base64.b64decode` 对含非 ASCII 字符的输入会抛
    `ValueError: string argument should contain only ASCII characters`。
    这个函数被 parse_footprint / read_pcb 等一堆地方调，
    只要有一个字段是坏的（工程被文本编辑器改过、编码错乱、
    或者干脆传了个中文文件名进去），整条读取链就崩。
    返回空列表 = "这段没有可用内容"，调用方自然会走兜底。
    """
    s = str(data_str or "")
    if s.startswith("base64"):
        s = s[6:]
    try:
        raw = base64.b64decode(s)
    except (ValueError, TypeError, binascii.Error):
        return []
    try:
        raw = gzip.decompress(raw)
    except (OSError, EOFError):
        pass
    out = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            arr = json.loads(line)
        except ValueError:
            continue
        if isinstance(arr, list):
            out.append(arr)
    return out


# ---------- 原理图构建器 ----------

class SchBuilder:
    """拼一张原理图。

    用法：
        b = SchBuilder()
        b.wire(100, 100, 300, 100)
        b.rect(100, 100, 300, 200)
        b.text("标题", 100, 50)
        lines = b.build()
    """

    def __init__(self):
        self._id = 1000
        self.elements = []
        self.styles = []
        self._style_added = False

    def _next(self):
        self._id += 1
        return "e%d" % self._id

    def _ensure_styles(self):
        """加基础线型和字体样式（没有它们，图元引用会失败）。"""
        if self._style_added:
            return
        self._style_added = True
        # LINESTYLE: [type, id, ?, ?, ?, ?, ?]
        self.styles.append(
            ["FONTSTYLE", "st1", None, None, None, 20, None, None, None,
             None, 1, 1]
        )
        self.styles.append(["LINESTYLE", "st6", None, None, None, None, None])

    def wire(self, x1, y1, x2, y2, style="st6"):
        """画一根导线。"""
        self._ensure_styles()
        eid = self._next()
        self.elements.append(
            ["WIRE", eid, [[x1, y1, x2, y2]], style, 0]
        )
        return eid

    def polyline(self, points, close=False, style="st6"):
        """画折线。points 是 [x1,y1,x2,y2,...] 扁平的坐标数组。"""
        self._ensure_styles()
        eid = self._next()
        self.elements.append(
            ["POLY", eid, list(points), bool(close), style, 0]
        )
        return eid

    def rect(self, x1, y1, x2, y2, style="st6"):
        """画矩形（用闭合折线实现）。"""
        return self.polyline(
            [x1, y1, x2, y1, x2, y2, x1, y2, x1, y1],
            close=False, style=style,
        )

    def text(self, content, x, y, size=20, style="st1"):
        """放一段文字。用 ATTR 挂在 COMPONENT 上实现。"""
        self._ensure_styles()
        cid = self._next()
        self.elements.append(
            ["COMPONENT", cid, "", x, y, 0, 0, {}, 0]
        )
        aid = self._next()
        self.elements.append(
            ["ATTR", aid, cid, "Text", str(content)[:200],
             None, None, None, None, None, style, 0]
        )
        return cid

    def component(self, symbol_uuid, x, y, rotation=0, mirror=0,
                  designator="", value=""):
        """放一个元件。

        symbol_uuid 是 devices 表里的器件 uuid——**必须来自真实器件库**，
        凭空编的 uuid 打开会显示"器件丢失"。
        """
        self._ensure_styles()
        cid = self._next()
        self.elements.append(
            ["COMPONENT", cid, "", x, y, rotation, mirror, {}, 0]
        )
        aid = self._next()
        self.elements.append(
            ["ATTR", aid, cid, "Symbol", symbol_uuid,
             None, None, None, None, None, "st1", 0]
        )
        if designator:
            did = self._next()
            self.elements.append(
                ["ATTR", did, cid, "Designator", designator,
                 None, None, None, None, None, "st1", 0]
            )
        if value:
            vid = self._next()
            self.elements.append(
                ["ATTR", vid, cid, "Value", value,
                 None, None, None, None, None, "st1", 0]
            )
        return cid

    def build(self):
        """生成完整的 JSON-lines 列表。"""
        self._ensure_styles()
        head = ["HEAD", {
            "originX": 0, "originY": 0,
            "version": "2", "maxId": self._id,
        }]
        return (
            [["DOCTYPE", "SCH", "1.1"], head]
            + self.styles
            + self.elements
        )


# ---------- 工程文件 ----------

class EprjBuilder:
    """创建一个 .eprj 工程（SQLite）。

    生成的库结构和嘉立创原生的一致：projects / schematics /
    documents 三张核心表，其余留空。
    """

    def __init__(self, name="新工程"):
        self.name = str(name)[:60] or "新工程"
        self.project_uuid = new_uuid()
        self.schematic_uuid = new_uuid()
        self.doc_uuid = new_uuid()
        self.owner = new_uuid()
        self.now = _now()
        self.sch_lines = None

    def set_schematic(self, lines):
        """设置原理图内容（SchBuilder.build() 的结果）。"""
        self.sch_lines = lines
        return self

    def save(self, path):
        """写到 .eprj 文件。已经存在会先备份。"""
        p = Path(str(path)).expanduser()
        if not p.suffix:
            p = p.with_suffix(".eprj")
        p.parent.mkdir(parents=True, exist_ok=True)

        if p.exists():
            bak = p.with_suffix(p.suffix + f".bak_{_ts()}")
            try:
                shutil.copy2(p, bak)
            except OSError:
                pass

        con = sqlite3.connect(str(p))
        try:
            self._create_schema(con)
            # **先清空再写。** 表是 CREATE TABLE IF NOT EXISTS，
            # 对已存在的文件不会重建；直接 INSERT 同一个 uuid 会抛
            # `sqlite3.IntegrityError: UNIQUE constraint failed:
            # projects.uuid`。实测改完工程再存一次就失败——
            # 而这正是"保存"最常见的用法（同一个工程反复存）。
            cur = con.cursor()
            for tbl in ("projects", "schematics", "documents"):
                try:
                    cur.execute("DELETE FROM " + tbl)
                except sqlite3.Error:
                    pass
            self._fill(con)
            con.commit()
        finally:
            con.close()
        return str(p)

    def _create_schema(self, con):
        """建表。结构照搬嘉立创原生工程（实测）。"""
        cur = con.cursor()
        cur.executescript("""
        CREATE TABLE IF NOT EXISTS projects (
            uuid TEXT PRIMARY KEY, archive TEXT, name TEXT, content TEXT,
            cbb_project TEXT, thumb TEXT, ticket TEXT, g_ticket TEXT,
            owner_uuid TEXT, creator_uuid TEXT, created_at TEXT,
            updated_at TEXT, modifier_uuid TEXT, boards TEXT,
            block_symbol_attrs_groups TEXT, pcb_count TEXT,
            default_sheet TEXT
        );
        CREATE TABLE IF NOT EXISTS schematics (
            uuid TEXT PRIMARY KEY, description TEXT, ticket TEXT,
            sheet_count TEXT, project_uuid TEXT, name TEXT,
            display_name TEXT, createtime TEXT, updatetime TEXT,
            created_at TEXT, updated_at TEXT, sort TEXT
        );
        CREATE TABLE IF NOT EXISTS documents (
            uuid TEXT PRIMARY KEY, title TEXT, display_title TEXT,
            description TEXT, docType TEXT, dataStr TEXT, sheet_id TEXT,
            ticket TEXT, sort_ticket TEXT, created_at TEXT, updated_at TEXT,
            creator_uuid TEXT, schematic_uuid TEXT, project_uuid TEXT,
            image TEXT, parent_uuid TEXT
        );
        CREATE TABLE IF NOT EXISTS devices (
            uuid TEXT PRIMARY KEY, description TEXT, title TEXT,
            display_title TEXT, images TEXT, source TEXT, version TEXT,
            ticket TEXT, footprint_type TEXT, symbol_type TEXT,
            created_at TEXT, updated_at TEXT, createTime TEXT,
            updateTime TEXT, modifier_uuid TEXT, creator_uuid TEXT,
            owner_uuid TEXT, project_uuid TEXT, child_tag TEXT,
            parent_tag TEXT, custom_tags TEXT
        );
        CREATE TABLE IF NOT EXISTS components (
            uuid TEXT PRIMARY KEY, title TEXT, display_title TEXT,
            description TEXT, source TEXT, version TEXT, created_at TEXT,
            updated_at TEXT, ticket TEXT, docType TEXT, dataStr TEXT,
            createTime TEXT, updateTime TEXT, modifier_uuid TEXT,
            creator_uuid TEXT, owner_uuid TEXT, project_uuid TEXT,
            child_tag TEXT, parent_tag TEXT, custom_tags TEXT
        );
        CREATE TABLE IF NOT EXISTS attributes (
            uuid TEXT PRIMARY KEY, key TEXT, value TEXT
        );
        """)

    def _fill(self, con):
        cur = con.cursor()
        boards = json.dumps([{
            "sch": self.schematic_uuid, "name": "Board1",
        }], ensure_ascii=False)

        cur.execute(
            "INSERT INTO projects VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self.project_uuid, "0", self.name, "", "0", "", "1", "38",
                self.owner, self.owner, self.now, self.now, "None",
                boards, "{}", "1", self.doc_uuid,
            ),
        )
        cur.execute(
            "INSERT INTO schematics VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self.schematic_uuid, "", "9", "1", self.project_uuid,
                "schematic1", "Schematic1", _ts(), _ts(),
                self.now, self.now, self.doc_uuid,
            ),
        )

        lines = self.sch_lines or SchBuilder().build()
        cur.execute(
            "INSERT INTO documents VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self.doc_uuid, "p1", "P1", "", DOC_TYPE_SCH,
                encode_content(lines), "1", "15", "0",
                self.now, self.now, "None", self.schematic_uuid,
                self.project_uuid, "", "None",
            ),
        )


# ---------- 读取已有工程 ----------

def read_project(path):
    """读一个 .eprj 的概览。"""
    p = Path(str(path)).expanduser()
    if not p.is_file():
        raise ValueError(f"文件不存在：{p}")

    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        out = {"path": str(p), "name": "", "schematics": [], "documents": []}
        row = cur.execute("SELECT name FROM projects LIMIT 1").fetchone()
        if row:
            out["name"] = row[0]
        for r in cur.execute(
            "SELECT uuid, name, display_name FROM schematics"
        ):
            out["schematics"].append({
                "uuid": r[0], "name": r[1], "display": r[2],
            })
        for r in cur.execute(
            "SELECT uuid, title, docType, length(dataStr) FROM documents"
        ):
            out["documents"].append({
                "uuid": r[0], "title": r[1], "type": r[2], "size": r[3],
            })
        return out
    finally:
        con.close()


def read_schematic(path, doc_uuid=None):
    """读一张原理图的元素列表。"""
    p = Path(str(path)).expanduser()
    if not p.is_file():
        raise ValueError(f"文件不存在：{p}")

    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        if doc_uuid:
            row = cur.execute(
                "SELECT dataStr FROM documents WHERE uuid=?", (doc_uuid,)
            ).fetchone()
        else:
            row = cur.execute(
                "SELECT dataStr FROM documents WHERE docType=? LIMIT 1",
                (DOC_TYPE_SCH,),
            ).fetchone()
        if not row:
            return []
        return decode_content(row[0])
    finally:
        con.close()


def list_devices(path):
    """列出工程里用到的器件（从 devices 表）。"""
    p = Path(str(path)).expanduser()
    if not p.is_file():
        return []
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        out = []
        for r in cur.execute(
            "SELECT uuid, title, display_title FROM devices"
        ):
            out.append({"uuid": r[0], "title": r[1], "display": r[2]})
        return out
    finally:
        con.close()
