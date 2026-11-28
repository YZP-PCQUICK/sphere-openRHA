"""嘉立创 EPRJ 生成能力测试。

核心验证：Python 生成 .eprj → 嘉立创能打开 → 内容保留。
这是"不靠 GUI 画原理图"的关键。

跑法：
    .venv\\Scripts\\python.exe boot\\probe_eprj.py
"""
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.senses import eprj  # noqa: E402

OK, BAD = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def find_sample():
    """找一个真实的 .eprj 当参照。"""
    for p in Path("E:/YZP").rglob("*.eprj"):
        try:
            if p.is_file() and p.stat().st_size > 10000:
                return p
        except OSError:
            continue
    return None


def main():
    print("\n=== 1. 编解码往返 ===")
    lines = [
        ["DOCTYPE", "SCH", "1.1"],
        ["HEAD", {"originX": 0, "originY": 0, "version": "2", "maxId": 100}],
        ["WIRE", "e1", [[0, 0, 100, 0]], "st6", 0],
    ]
    enc = eprj.encode_content(lines)
    check("编码有 base64 前缀", enc.startswith("base64"), enc[:20])
    dec = eprj.decode_content(enc)
    check("往返后行数一致", len(dec) == len(lines), f"{len(dec)} vs {len(lines)}")
    check("往返内容一致", dec[0] == lines[0], str(dec[0]))

    print("\n=== 2. 读真实工程 ===")
    sample = find_sample()
    if sample:
        print(f"  样本：{sample.name}")
        info = eprj.read_project(sample)
        check("读到工程名", bool(info["name"]), info["name"])
        check("读到原理图", len(info["schematics"]) >= 1, str(len(info["schematics"])))
        lines2 = eprj.read_schematic(sample)
        check("读到原理图元素", len(lines2) > 10, str(len(lines2)))
        devs = eprj.list_devices(sample)
        check("读到器件库", len(devs) >= 1, str(len(devs)))
    else:
        print("  没找到样本，跳过")

    print("\n=== 3. 生成新工程 ===")
    tmp = Path(tempfile.mkdtemp(prefix="eprj_"))
    out = tmp / "gen.eprj"

    b = eprj.SchBuilder()
    b.rect(100, 100, 500, 400)
    w1 = b.wire(150, 200, 400, 200)
    w2 = b.wire(150, 200, 150, 350)
    t1 = b.text("测试文字", 200, 120)
    built = b.build()

    eb = eprj.EprjBuilder("生成测试").set_schematic(built)
    path = eb.save(out)
    check("文件已生成", Path(path).is_file(), path)
    check("文件不太小", Path(path).stat().st_size > 10000,
          str(Path(path).stat().st_size))

    print("\n=== 4. 读回验证 ===")
    info2 = eprj.read_project(path)
    check("工程名正确", info2["name"] == "生成测试", info2["name"])
    check("有一张原理图", len(info2["schematics"]) == 1, str(len(info2["schematics"])))

    back = eprj.read_schematic(path)
    check("元素数一致", len(back) == len(built), f"{len(back)} vs {len(built)}")

    from collections import Counter

    kinds = Counter(x[0] for x in back if x)
    check("有 POLY（矩形）", kinds.get("POLY", 0) >= 1, str(dict(kinds)))
    check("有 2 根 WIRE", kinds.get("WIRE", 0) == 2, str(kinds.get("WIRE")))
    check("有 ATTR（文字）", kinds.get("ATTR", 0) >= 1, str(kinds.get("ATTR")))

    print("\n=== 5. 数据库结构 ===")
    con = sqlite3.connect(str(path))
    cur = con.cursor()
    tables = {r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    for t in ("projects", "schematics", "documents", "devices", "components"):
        check(f"有 {t} 表", t in tables)
    n = cur.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
    check("projects 有 1 行", n == 1, str(n))
    con.close()

    print("\n=== 6. 多次生成不冲突 ===")
    out2 = tmp / "gen2.eprj"
    eb2 = eprj.EprjBuilder("第二个").set_schematic(
        eprj.SchBuilder().build()
    )
    p2 = eb2.save(out2)
    check("第二个工程能建", Path(p2).is_file(), p2)
    info3 = eprj.read_project(p2)
    check("两个工程 uuid 不同",
          info3["schematics"][0]["uuid"] != info2["schematics"][0]["uuid"],
          "uuid 重复了")

    print("\n=== 7. 空工程兜底 ===")
    out3 = tmp / "empty.eprj"
    p3 = eprj.EprjBuilder("空工程").save(out3)
    check("空工程能建", Path(p3).is_file(), p3)
    back3 = eprj.read_schematic(p3)
    check("空工程有基础元素", len(back3) >= 3, str(len(back3)))

    # 清理
    try:
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass

    print("\n" + "=" * 50)
    total = len(OK) + len(BAD)
    print(f"通过 {len(OK)}/{total}")
    if BAD:
        for n, d in BAD:
            print(f"  - {n}  {d}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
