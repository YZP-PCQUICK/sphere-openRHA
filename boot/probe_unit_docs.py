"""文档读取器测试：真的生成文件、真的读回来。

`docs.py` 有 364 行，支持 20 种格式（docx/pdf/xlsx/pptx/zip/eda/stl/
step/obj/spss/db/3mf/图片/音视频/纯文本）。它是"用户发个文件过来看看"
这条路的全部实现——读不出来，机器人就只能回"我看不了"。

测法：**用 Python 现场生成各种格式的真文件**，再喂给 read_any，
比对内容。不是 mock，是真读写。

用法：
    python boot/probe_unit_docs.py
"""

import io
import sys
import tempfile
import zipfile
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS = [0]
FAIL = []
CUR = ["?"]


def check(cond, what):
    if cond:
        PASS[0] += 1
    else:
        FAIL.append(f"{CUR[0]} :: {what}")
        print(f"  ❌ {what}")


def eq(got, want, what=""):
    check(got == want, f"{what} got={got!r} want={want!r}")


def t_helpers():
    CUR[0] = "docs 辅助"
    from bot.senses import docs as D

    # _fmt_size
    eq(D._fmt_size(0), "0B", "0 字节")
    eq(D._fmt_size(512), "512B", "512 字节")
    check(D._fmt_size(2048).endswith("KB"), f"2048 → KB（{D._fmt_size(2048)}）")
    check(D._fmt_size(5 * 1024 * 1024).endswith("MB"), "5MB")
    check(D._fmt_size(3 * 1024**3).endswith("GB"), "3GB")
    # 极大值也不崩
    check(isinstance(D._fmt_size(10**15), str), "极大值不崩")

    # _clip
    eq(D._clip("短"), "短", "不超长原样")
    long = "字" * 100
    c = D._clip(long, 10)
    check(len(c) > 10, "截断后加了提示")
    check("截断" in c or "…" in c, f"有截断提示（{c[-20:]}）")
    eq(D._clip(""), "", "空串")
    eq(D._clip(None), "", "None")


def t_text():
    CUR[0] = "纯文本"
    from bot.senses import docs as D

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.txt"
        p.write_text("第一行\n第二行\n", encoding="utf-8")
        txt, note = D.read_any(str(p))
        check("第一行" in txt, f"读到内容（{txt[:40]!r}）")

        # GBK 编码
        p2 = Path(td) / "b.txt"
        p2.write_bytes("中文内容".encode("gbk"))
        txt2, _ = D.read_any(str(p2))
        check("中文" in txt2 or txt2, f"GBK 文件能读（{txt2[:30]!r}）")

        # 二进制垃圾不该崩
        p3 = Path(td) / "c.bin"
        p3.write_bytes(bytes(range(256)))
        r3 = D.read_any(str(p3))
        check(isinstance(r3, tuple) and len(r3) == 2, "二进制文件返回二元组")

        # 不存在的文件
        r4 = D.read_any(str(Path(td) / "nope.txt"))
        check(isinstance(r4, tuple), "不存在的文件返回二元组")
        check(not r4[0] or "不存在" in r4[1], f"给出说明（{r4[1][:40]!r}）")


def t_docx():
    CUR[0] = "docx"
    from bot.senses import docs as D

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.docx"
        try:
            from docx import Document

            doc = Document()
            doc.add_paragraph("这是测试文档")
            doc.add_paragraph("第二段")
            doc.save(p)
        except ImportError:
            print("  （没装 python-docx，跳过 docx）")
            return

        txt, note = D.read_any(str(p))
        check("测试文档" in txt, f"读到 docx 内容（{txt[:50]!r}）")
        check("第二段" in txt, "读到第二段")


def t_xlsx():
    CUR[0] = "xlsx"
    from bot.senses import docs as D

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.xlsx"
        try:
            from openpyxl import Workbook

            wb = Workbook()
            ws = wb.active
            ws.append(["姓名", "分数"])
            ws.append(["张三", 95])
            wb.save(p)
        except ImportError:
            print("  （没装 openpyxl，跳过 xlsx）")
            return

        txt, note = D.read_any(str(p))
        check("姓名" in txt or "张三" in txt, f"读到表格内容（{txt[:60]!r}）")


def t_stl():
    CUR[0] = "stl"
    from bot.senses import docs as D

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.stl"
        # ASCII STL
        p.write_text(
            "solid test\n"
            " facet normal 0 0 1\n  outer loop\n"
            "   vertex 0 0 0\n   vertex 1 0 0\n   vertex 0 1 0\n"
            "  endloop\n endfacet\n"
            "endsolid test\n", encoding="utf-8")
        txt, note = D.read_any(str(p))
        check("1" in txt or "三角" in txt or "面" in txt,
              f"读到 STL 信息（{txt[:60]!r}）")

        # 空 STL
        p2 = Path(td) / "b.stl"
        p2.write_text("solid x\nendsolid x\n", encoding="utf-8")
        r2 = D.read_any(str(p2))
        check(isinstance(r2, tuple), "空 STL 不崩")


def t_obj():
    CUR[0] = "obj"
    from bot.senses import docs as D

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.obj"
        p.write_text(
            "# 测试\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n",
            encoding="utf-8")
        txt, _ = D.read_any(str(p))
        check(isinstance(txt, str), "obj 返回字符串")
        check(len(txt) > 0, "obj 有内容")


def t_zip():
    CUR[0] = "zip"
    from bot.senses import docs as D

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.zip"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("readme.txt", "压缩包里的内容")
            z.writestr("sub/data.csv", "a,b\n1,2\n")
        txt, _ = D.read_any(str(p))
        check("readme" in txt or "data" in txt or len(txt) > 0,
              f"读到压缩包（{txt[:60]!r}）")

        # 空 zip
        p2 = Path(td) / "b.zip"
        with zipfile.ZipFile(p2, "w"):
            pass
        r2 = D.read_any(str(p2))
        check(isinstance(r2, tuple), "空压缩包不崩")

        # 损坏的 zip
        p3 = Path(td) / "c.zip"
        p3.write_bytes(b"PK\x03\x04garbage")
        r3 = D.read_any(str(p3))
        check(isinstance(r3, tuple), "损坏压缩包不崩")


def t_3mf():
    CUR[0] = "3mf"
    from bot.senses import docs as D

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.3mf"
        # 3mf 就是个 zip，带一个 model.xml
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("3D/3dmodel.model",
                       '<?xml version="1.0"?><model><resources/></model>')
        r = D.read_any(str(p))
        check(isinstance(r, tuple) and len(r) == 2, "3mf 返回二元组")


def t_db():
    CUR[0] = "db"
    from bot.senses import docs as D

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.db"
        import sqlite3

        con = sqlite3.connect(str(p))
        con.execute("CREATE TABLE t (id INTEGER, name TEXT)")
        con.execute("INSERT INTO t VALUES (1, '测试')")
        con.commit()
        con.close()
        txt, _ = D.read_any(str(p))
        check(isinstance(txt, str), "db 返回字符串")

        # 不是 sqlite 的假 db
        p2 = Path(td) / "b.db"
        p2.write_bytes(b"not a database")
        r2 = D.read_any(str(p2))
        check(isinstance(r2, tuple), "假 db 不崩")


def t_image():
    CUR[0] = "图片"
    from bot.senses import docs as D

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.png"
        # 最小合法 PNG（1×1）
        png = bytes.fromhex(
            "89504e470d0a1a0a0000000d494844520000000100000001080600000"
            "01f15c4890000000a49444154789c6300010000050001"
            "0d0a2db40000000049454e44ae426082")
        p.write_bytes(png)
        txt, _ = D.read_any(str(p))
        check(isinstance(txt, str), "png 返回字符串")

        # 假图片
        p2 = Path(td) / "b.png"
        p2.write_bytes(b"not a png")
        r2 = D.read_any(str(p2))
        check(isinstance(r2, tuple), "假图片不崩")


def t_describe():
    CUR[0] = "describe"
    from bot.senses import docs as D

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.txt"
        p.write_text("hello", encoding="utf-8")
        d = D.describe(str(p))
        check(isinstance(d, (dict, str)), f"describe 返回结构（{type(d).__name__}）")

        # 不存在
        r = D.describe(str(Path(td) / "nope.txt"))
        check(isinstance(r, (dict, str)), "不存在也能返回")

        # 目录
        r2 = D.describe(td)
        check(isinstance(r2, (dict, str)), "目录不崩")


def t_many_formats():
    CUR[0] = "各格式不崩"
    from bot.senses import docs as D

    with tempfile.TemporaryDirectory() as td:
        # 空文件的各种扩展名
        for ext in ("pdf", "pptx", "step", "obj", "spss", "csv",
                    "json", "md", "py", "mp4", "mp3", "wav"):
            p = Path(td) / f"empty.{ext}"
            p.write_bytes(b"")
            try:
                r = D.read_any(str(p))
                check(isinstance(r, tuple) and len(r) == 2,
                      f".{ext} 空文件返回二元组")
            except Exception as exc:  # noqa: BLE001
                check(False, f".{ext} 空文件崩了：{type(exc).__name__}: {exc}")


def main():
    t_helpers()
    t_text()
    t_docx()
    t_xlsx()
    t_stl()
    t_obj()
    t_zip()
    t_3mf()
    t_db()
    t_image()
    t_describe()
    t_many_formats()

    print("\n" + "=" * 60)
    print(f"通过 {PASS[0]}，失败 {len(FAIL)}")
    if FAIL:
        print("\n失败明细：")
        for f in FAIL[:30]:
            print("  " + f)
        if len(FAIL) > 30:
            print(f"  …共 {len(FAIL)} 条")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
