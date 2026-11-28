"""自造工具的安装流程测试。

覆盖：提案 → 待审 → 批准安装 → 调用 → 卸载。
外加几个拒绝场景（危险代码、重名、缺 run）。

跑法：
    .venv\\Scripts\\python.exe boot/test_forge_install.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.toolforge import TOOLS_DIR, ToolForge  # noqa: E402

PASS, FAIL = [], []
TEST_TOOL = "zz_test_tool"


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"  PASS  {name}")
    else:
        FAIL.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def cleanup(forge):
    for tid in list(forge.pending()):
        forge.cancel(tid)
    p = TOOLS_DIR / f"{TEST_TOOL}.py"
    if p.exists():
        p.unlink()


def main():
    forge = ToolForge()
    cleanup(forge)

    print("\n=== 1. 提案阶段 ===")
    code = (
        "def run(arg):\n"
        "    n = int(arg or 5)\n"
        "    return '平方是 ' + str(n * n)\n"
    )
    tid, note = forge.propose(TEST_TOOL, "测试用：算平方", code)
    check("提案成功", bool(tid), note)
    check("进入待审", tid in forge.pending(), str(list(forge.pending())))
    check("此刻还没落盘", not (TOOLS_DIR / f"{TEST_TOOL}.py").exists())

    print("\n=== 2. 拒绝场景 ===")
    bad_tid, bad_note = forge.propose("zz_bad", "测试", "import os\ndef run(a):\n    return 1\n")
    check("危险代码被拒", not bad_tid, "")
    check("拒绝原因说明了问题", "安全隐患" in str(bad_note), str(bad_note)[:60])

    dup_tid, dup_note = forge.propose(TEST_TOOL, "重复", code)
    check("重名被拒", not dup_tid, str(dup_note)[:50])

    noname_tid, noname_note = forge.propose("Bad-Name", "x", code)
    check("非法名字被拒", not noname_tid, str(noname_note)[:50])

    print("\n=== 3. 安装 ===")
    ok, note = forge.install(tid)
    check("安装成功", ok, note)
    check("文件已落盘", (TOOLS_DIR / f"{TEST_TOOL}.py").exists())
    check("提案已清空", tid not in forge.pending())

    print("\n=== 4. 调用 ===")
    out = forge.run(TEST_TOOL, "9")
    check("调用有结果", out is not None, str(out))
    check("结果正确", "81" in str(out), str(out))

    print("\n=== 5. 卸载 ===")
    (TOOLS_DIR / f"{TEST_TOOL}.py").unlink()
    check("已卸载", not (TOOLS_DIR / f"{TEST_TOOL}.py").exists())
    check("卸载后调用返回空", forge.run(TEST_TOOL, "9") is None)

    cleanup(forge)

    total = len(PASS) + len(FAIL)
    print(f"\n{'='*50}")
    print(f"通过 {len(PASS)}/{total}")
    if FAIL:
        print("失败：")
        for name, detail in FAIL:
            print(f"  - {name}  {detail}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
