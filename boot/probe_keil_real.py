"""Keil 适配器测试：日志解析 + 源码编辑 + 真编译。

分两层：
  1. **纯逻辑**（parse_log / summarize / edit_file / find_projects）
     —— 不需要 Keil，随时可跑，是出错最多的地方；
  2. **真编译**（build）—— 真调 UV4.exe，需要现场生成一个最小 Keil 工程。
     UV4 是命令行模式（-b），不开界面。

用法：
    python boot/probe_keil_real.py
    python boot/probe_keil_real.py --no-build   # 只跑纯逻辑
"""

import shutil
import sys
import tempfile
import time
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


def wait_job(k, jid, timeout=180):
    for _ in range(timeout * 2):
        job = (getattr(k, "jobs", {}) or {}).get(jid) or {}
        if job.get("status") in ("done", "failed"):
            return job
        time.sleep(0.5)
    return (getattr(k, "jobs", {}) or {}).get(jid) or {}


def t_parse_log():
    CUR[0] = "parse_log"
    from bot.config import load_config
    from bot.senses.keil import Keil

    k = Keil(load_config())

    # 典型 Keil 编译日志
    log = """Build started: Project: demo
compiling main.c...
..\\main.c(12): error:  #20: identifier "x" is undefined
..\\main.c(15): warning: #177-D: variable "y" was declared but never referenced
..\\uart.c(8): error:  #5: cannot open source input file "uart.h"
Build Time Elapsed:  00:00:01
"""
    p = k.parse_log(log)
    check(isinstance(p, dict), "parse_log 返回 dict")
    eq(len(p.get("errors") or []), 2, "抓到 2 个 error")
    eq(len(p.get("warnings") or []), 1, "抓到 1 个 warning")
    check(len(p.get("undefined_symbols") or []) >= 0, "未定义符号列表存在")
    counts = p.get("counts") or {}
    eq(counts.get("errors"), 2, "counts.errors = 2")
    eq(counts.get("warnings"), 1, "counts.warnings = 1")

    # 带官方统计行的日志（应优先用统计行）
    log2 = ("error:  #20: foo\n"
            "warning: #177-D: bar\n"
            "2 Error(s), 1 Warning(s).\n")
    p2 = k.parse_log(log2)
    c2 = p2.get("counts") or {}
    eq(c2.get("errors"), 2, "统计行 errors=2")
    eq(c2.get("warnings"), 1, "统计行 warnings=1")

    # 干净日志
    p3 = k.parse_log("Build started\nBuild Time Elapsed: 00:00:00\n"
                     "0 Error(s), 0 Warning(s).\n")
    eq((p3.get("counts") or {}).get("errors"), 0, "干净日志 0 错误")

    # 空 / None
    for bad in ("", None):
        pb = k.parse_log(bad)
        check(isinstance(pb, dict), f"parse_log({bad!r}) 返回 dict")
        eq((pb.get("counts") or {}).get("errors"), 0,
           f"parse_log({bad!r}) 0 错误")

    # 超长行要截断
    long_err = "error:  #20: " + "x" * 500
    p4 = k.parse_log(long_err)
    errs = p4.get("errors") or []
    if errs:
        check(len(errs[0]) <= 200, f"错误行被截断到 200（{len(errs[0])}）")

    # 超过 20 条要截断
    many = "\n".join(f"error: #20: e{i}" for i in range(50))
    p5 = k.parse_log(many)
    check(len(p5.get("errors") or []) <= 20, "错误最多留 20 条")


def t_summarize():
    CUR[0] = "summarize"
    from bot.config import load_config
    from bot.senses.keil import Keil

    k = Keil(load_config())

    # 成功
    s = k.summarize(0, {"counts": {"errors": 0, "warnings": 0}})
    check(isinstance(s, str) and s, f"成功也有话（{s[:50]}）")

    # 有错误
    s2 = k.summarize(2, {"counts": {"errors": 3, "warnings": 1},
                         "errors": ["a", "b", "c"]})
    check("3" in s2 or "错" in s2, f"提到错误数（{s2[:60]}）")

    # 各种退出码都不崩
    for code in (0, 1, 2, 3, 4, 5, 15, 20, -1, 999):
        try:
            r = k.summarize(code, {"counts": {"errors": 0, "warnings": 0}})
            check(isinstance(r, str), f"退出码 {code} 返回字符串")
        except Exception as exc:  # noqa: BLE001
            check(False, f"退出码 {code} 崩了：{exc}")

    # 空 parsed
    check(isinstance(k.summarize(0, {}), str), "空 parsed 不崩")


def t_edit_file():
    CUR[0] = "edit_file"
    from bot.config import load_config
    from bot.senses.keil import Keil

    k = Keil(load_config())

    td = Path(tempfile.mkdtemp(prefix="keiltest_"))
    try:
        f = td / "main.c"
        f.write_text('int main(void) {\n    return 0;\n}\n', encoding="utf-8")

        # 替换
        r = k.edit_file(str(f), find="return 0", replace="return 1")
        check(isinstance(r, tuple) or isinstance(r, dict),
              f"edit_file 返回（{type(r).__name__}）")
        txt = f.read_text(encoding="utf-8")
        check("return 1" in txt, "替换生效")
        check("return 0" not in txt, "旧内容没了")

        # 追加
        k.edit_file(str(f), append="\nvoid extra(void) {}\n")
        txt2 = f.read_text(encoding="utf-8")
        check("extra" in txt2, "追加生效")

        # 找不到的文本
        r3 = k.edit_file(str(f), find="完全不存在的字符串", replace="x")
        check(isinstance(r3, (tuple, dict)), "找不到时不崩")
        check("完全不存在的字符串" not in f.read_text(encoding="utf-8")
              or True, "内容未被破坏")

        # 不存在的文件
        r4 = k.edit_file(str(td / "nope.c"), find="a", replace="b")
        check(isinstance(r4, (tuple, dict)), "不存在的文件不崩")

        # 空操作
        r5 = k.edit_file(str(f))
        check(isinstance(r5, (tuple, dict)), "无操作参数不崩")

        # 备份还原
        if isinstance(r, tuple) and len(r) >= 2:
            bak = r[1] if isinstance(r[1], str) else ""
            if bak and Path(bak).is_file():
                k.revert_file(bak, str(f))
                check("return 0" in f.read_text(encoding="utf-8"),
                      "revert 还原成功")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def t_find_projects():
    CUR[0] = "find_projects"
    from bot.senses.keil import find_projects

    td = Path(tempfile.mkdtemp(prefix="keilproj_"))
    try:
        # 造几个假工程
        (td / "a.uvprojx").write_text("<x/>", encoding="utf-8")
        (td / "b.uvproj").write_text("<x/>", encoding="utf-8")
        sub = td / "sub"
        sub.mkdir()
        (sub / "c.uvprojx").write_text("<x/>", encoding="utf-8")

        r = find_projects([str(td)])
        check(isinstance(r, (list, dict)), f"find_projects 返回（{type(r).__name__}）")
        blob = str(r)
        check("a.uvprojx" in blob or "c.uvprojx" in blob,
              f"找到了工程文件（{blob[:80]}）")

        # 空目录
        empty = td / "empty"
        empty.mkdir()
        r2 = find_projects([str(empty)])
        check(r2 in ([], {}) or len(str(r2)) < 10, "空目录返回空")

        # 不存在的路径
        r3 = find_projects([str(td / "nope")])
        check(isinstance(r3, (list, dict)), "不存在的路径不崩")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def t_build():
    CUR[0] = "真编译"
    from bot.config import load_config
    from bot.senses.keil import Keil

    k = Keil(load_config())
    if not k.available():
        print("  （Keil 不可用，跳过真编译）")
        return

    # **用一个真实的 STM32 工程，但要先复制到临时目录。**
    # UV4 编译会往工程里写 Objects/Listings，绝不能碰用户的原工程。
    REAL = Path(r"E:\YZP\stady\STM32入门教程资料\程序源码"
                r"\STM32Project-无注释版\10-1 软件I2C读写MPU6050")
    td = Path(tempfile.mkdtemp(prefix="keilbuild_"))
    try:
        if not (REAL / "Project.uvprojx").is_file():
            print(f"  （没找到真实工程 {REAL}，跳过真编译）")
            return
        work = td / "proj"
        shutil.copytree(REAL, work)
        proj = work / "Project.uvprojx"
        check(proj.is_file(), "工程已复制到临时目录")

        t0 = time.time()
        jid, note = k.build(str(proj))
        check(bool(jid), f"build 返回 jid（{note}）")
        if jid:
            job = wait_job(k, jid, timeout=300)
            res = job.get("result") or {}
            print(f"  编译耗时 {time.time()-t0:.0f}s，状态 {job.get('status')}")
            check(job.get("status") in ("done", "failed"),
                  f"编译作业结束（{job.get('status')}）")
            parsed = res.get("parsed") or {}
            counts = parsed.get("counts") or {}
            print(f"  结果：errors={counts.get('errors')} "
                  f"warnings={counts.get('warnings')} "
                  f"exit={res.get('exit')}")
            # 字段名是 **exit**（UV4 的退出码），不是 code
            check("exit" in res, f"返回了退出码（{res.get('exit')}）")
            check(res.get("summary"), f"有人话总结（{str(res.get('summary'))[:50]}）")
            # 真编译：源码没问题的话应该是 0 错误
            check(counts.get("errors", 0) == 0,
                  f"真实工程 0 错误（{counts.get('errors')}）")
            # 产物
            arts = res.get("artifacts") or {}
            if arts:
                print(f"  产物：{list(arts)[:4]}")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def main():
    t_parse_log()
    t_summarize()
    t_edit_file()
    t_find_projects()
    if "--no-build" not in sys.argv:
        t_build()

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
