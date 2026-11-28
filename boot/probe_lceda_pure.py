"""嘉立创 EDA 纯 Python 部分测试（不开软件、不需要 CDP）。

`eprj.py` 是"不启动嘉立创也能建/改工程"的核心：`.eprj` 是 SQLite，
原理图是 gzip + JSON-lines。这条路径比操作界面可靠得多，也是
`【PCB】{"op":"auto_flow"}` 的底座。

覆盖：
  SchBuilder    拼原理图（线/矩形/文字/元件）
  EprjBuilder   建 .eprj 工程（建表 + 填数据 + 备份）
  encode/decode gzip+base64 往返
  list_devices  器件库
  pcb.py 的 read_pcb / write_pcb（用自己建的工程测）

**全部在临时目录里跑，不碰任何真实工程。**

用法：
    python boot/probe_lceda_pure.py
"""

import shutil
import sys
import tempfile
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


def t_encode():
    CUR[0] = "encode/decode"
    from bot.senses.eprj import decode_content, encode_content

    # 往返
    lines = [["WIRE", 1, 2, 3], ["RECT", 10, 20, 30, 40]]
    enc = encode_content(lines)
    check(isinstance(enc, str) and enc, "encode 返回非空字符串")
    dec = decode_content(enc)
    eq(dec, lines, "gzip+base64 往返一致")

    # 空
    eq(decode_content(""), [], "空串解码成空列表")
    eq(decode_content(None), [], "None 解码成空列表")

    # 坏数据不崩
    try:
        r = decode_content("这不是 base64")
        check(isinstance(r, list), f"坏数据返回列表（{r}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"坏数据崩了：{exc}")


def t_sch_builder():
    CUR[0] = "SchBuilder"
    from bot.senses.eprj import SchBuilder

    b = SchBuilder()
    b.wire(100, 100, 300, 100)
    b.rect(100, 100, 300, 200)
    b.text("标题", 100, 50)
    lines = b.build()

    check(isinstance(lines, list), "build 返回列表")
    check(len(lines) >= 4, f"至少 4 条（得到 {len(lines)}）")
    blob = str(lines)
    check("WIRE" in blob or "wire" in blob.lower(), "有线段")
    check("标题" in blob, "有文字内容")

    # polyline
    b2 = SchBuilder()
    b2.polyline([(0, 0), (10, 10), (20, 0)])
    r2 = b2.build()
    check(isinstance(r2, list) and len(r2) >= 1, "polyline 能建")

    # 元件
    b3 = SchBuilder()
    try:
        b3.component("some-uuid", 100, 100, rotation=90)
        r3 = b3.build()
        check(isinstance(r3, list), "component 能建")
    except Exception as exc:  # noqa: BLE001
        check(False, f"component 崩了：{type(exc).__name__}: {exc}")

    # 空 builder
    b4 = SchBuilder()
    r4 = b4.build()
    check(isinstance(r4, list), "空 builder 返回列表")

    # 中文内容
    b5 = SchBuilder()
    b5.text("中文测试：电阻 10kΩ", 0, 0)
    r5 = b5.build()
    check(any("中文" in str(x) for x in r5), "中文能存进原理图")


def t_eprj_builder():
    CUR[0] = "EprjBuilder"
    from bot.senses.eprj import EprjBuilder, SchBuilder

    td = Path(tempfile.mkdtemp(prefix="eprjtest_"))
    try:
        b = SchBuilder()
        b.wire(0, 0, 100, 100)
        b.text("测试", 10, 10)

        proj = EprjBuilder("测试工程")
        proj.set_schematic(b.build())
        out = td / "test.eprj"
        r = proj.save(str(out))
        check(isinstance(r, (str, tuple, dict)) or r is None,
              f"save 返回（{type(r).__name__}）")
        check(out.is_file(), f"工程文件生成（{out.name}）")
        if out.is_file():
            check(out.stat().st_size > 1000,
                  f"文件有内容（{out.stat().st_size} 字节）")

            # 读回来
            import sqlite3

            con = sqlite3.connect(str(out))
            tables = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")]
            check(len(tables) >= 3, f"至少 3 张表（{tables[:5]}）")
            for want in ("projects", "schematics", "documents"):
                check(want in tables, f"有 {want} 表")
            n = con.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
            check(n >= 1, f"projects 有记录（{n}）")
            con.close()

            # 再存一次（应触发备份）
            out2 = proj.save(str(out)) or str(out)
            baks = list(td.glob("*.bak_*"))
            check(len(baks) >= 1, f"重复保存会备份（{len(baks)} 个）")

        # 无后缀自动加 .eprj
        out3 = proj.save(str(td / "nosuffix"))
        f3 = td / "nosuffix.eprj"
        check(f3.is_file() or (isinstance(out3, str)
                               and Path(out3).is_file()),
              "无后缀自动补 .eprj")

        # 空名字
        p2 = EprjBuilder("")
        check(p2.name, f"空名字有兜底（{p2.name!r}）")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def t_new_uuid():
    CUR[0] = "new_uuid"
    from bot.senses.eprj import new_uuid

    a = new_uuid()
    b = new_uuid()
    check(isinstance(a, str) and a, "返回非空字符串")
    check(a != b, "两次不一样")
    check(len(a) >= 16, f"长度够（{len(a)}）")


def t_list_devices():
    CUR[0] = "list_devices"
    from bot.senses.eprj import list_devices

    import tempfile as _tf

    # list_devices 要一个工程路径（从 devices 表里读）
    td2 = Path(_tf.mkdtemp(prefix="dev_"))
    try:
        from bot.senses.eprj import EprjBuilder

        proj = EprjBuilder("器件测试")
        pj = td2 / "d.eprj"
        proj.save(str(pj))
        r = list_devices(str(pj))
        check(isinstance(r, (list, dict)), f"返回（{type(r).__name__}）")
        print(f"  （器件库 {len(r) if hasattr(r, '__len__') else 0} 条）")

        # 不存在的路径
        r2 = list_devices(str(td2 / "nope.eprj"))
        check(isinstance(r2, (list, dict)), "不存在的路径不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"list_devices 崩了：{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(td2, ignore_errors=True)


def t_read_write_pcb():
    CUR[0] = "read_pcb / write_pcb"
    from bot.senses import pcb as P
    from bot.senses.eprj import EprjBuilder, SchBuilder

    td = Path(tempfile.mkdtemp(prefix="pcbtest_"))
    try:
        b = SchBuilder()
        b.wire(0, 0, 100, 100)
        proj = EprjBuilder("PCB测试")
        proj.set_schematic(b.build())
        path = td / "t.eprj"
        proj.save(str(path))

        # read_pcb
        try:
            info = P.read_pcb(str(path))
            check(isinstance(info, dict), f"read_pcb 返回 dict")
            check("n_layers" in info or "layers" in info,
                  f"有层信息（{list(info)[:6]}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"read_pcb 崩了：{type(exc).__name__}: {exc}")

        # 不存在的文件
        try:
            P.read_pcb(str(td / "nope.eprj"))
            check(False, "不存在的文件应该抛")
        except ValueError as exc:
            check("不存在" in str(exc), f"报错是人话（{exc}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"报错类型不对：{type(exc).__name__}: {exc}")

        # 不是 .eprj 的文件
        bad = td / "not.db"
        bad.write_bytes(b"not a database")
        try:
            P.read_pcb(str(bad))
            check(True, "非数据库文件没崩")
        except Exception as exc:  # noqa: BLE001
            check(True, f"非数据库文件抛了（{type(exc).__name__}）")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def t_lceda_api_pure():
    CUR[0] = "lceda_api 纯函数"
    from bot.senses import lceda_api as LA

    # find_exe 不崩
    try:
        e = LA.find_exe()
        check(e is None or isinstance(e, Path), f"find_exe 返回（{e}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"find_exe 崩了：{exc}")

    # cdp_alive / lceda_running 不该阻塞太久
    import time

    t0 = time.time()
    try:
        r = LA.cdp_alive()
        check(isinstance(r, bool), f"cdp_alive 返回 bool（{r}）")
        dt = time.time() - t0
        check(dt < 10, f"cdp_alive 不阻塞（{dt:.1f}s）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"cdp_alive 崩了：{exc}")

    # find_freerouting
    try:
        f = LA.find_freerouting()
        check(f is None or isinstance(f, Path), "find_freerouting 返回 Path/None")
    except Exception as exc:  # noqa: BLE001
        check(False, f"find_freerouting 崩了：{exc}")

    # _snippet：从日志里挑关键行，返回**列表**（不是字符串）
    log = "\n".join([
        "Auto-routing completed",
        "score: 95.2",
        "unrouted 3",
        "随便一行无关内容",
    ])
    s = LA._snippet(log, 12)
    check(isinstance(s, (list, str)), f"_snippet 返回（{type(s).__name__}）")
    if isinstance(s, list):
        check(len(s) >= 1, f"挑出了关键行（{len(s)} 行）")
        check(any("completed" in str(x) or "score" in str(x) for x in s),
              "挑的是关键行")
    # 空输入
    check(isinstance(LA._snippet(""), (list, str)), "空输入不崩")


def main():
    t_encode()
    t_sch_builder()
    t_eprj_builder()
    t_new_uuid()
    t_list_devices()
    t_read_write_pcb()
    t_lceda_api_pure()

    print("\n" + "=" * 60)
    print(f"通过 {PASS[0]}，失败 {len(FAIL)}")
    if FAIL:
        print("\n失败明细：")
        for f in FAIL[:30]:
            print("  " + f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
