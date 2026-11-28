"""Keil 工程配置能力探底。

**在副本上测，不动原工程**——改坏了只是副本，原工程安全。

跑法：
    .venv\\Scripts\\python.exe boot/probe_keil_project.py
"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.senses import keil_project as kp  # noqa: E402

OK, BAD = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def find_test_project():
    """找一个真实的 Keil 工程当样本。"""
    for p in Path("E:/YZP").rglob("*.uvprojx"):
        try:
            if p.is_file() and p.stat().st_size > 1000:
                return p
        except OSError:
            continue
    return None


def main():
    src = find_test_project()
    if not src:
        print("找不到 .uvprojx 样本，跳过")
        return 0
    print(f"\n样本：{src}\n")

    # 拷到临时目录，原工程不碰
    tmp = Path(tempfile.mkdtemp(prefix="keilprobe_"))
    work = tmp / src.name
    shutil.copy2(src, work)

    print("=== 1. 读工程 ===")
    targets = kp.list_targets(work)
    check("能列出 target", len(targets) >= 1, str(targets))

    info = kp.read_info(work)
    check("读到器件型号", bool(info["device"]), info["device"])
    check("读到分组", len(info["groups"]) >= 1, str(list(info["groups"])))
    total_files = sum(len(v) for v in info["groups"].values())
    check("读到源文件", total_files >= 1, str(total_files))
    check("读到优化等级", info["optim"] is not None, str(info["optim"]))

    print("\n=== 2. 改宏定义 ===")
    ok, note = kp.set_options(work, defines=["USE_STDPERIPH_DRIVER", "TEST_MACRO"])
    check("改宏定义成功", ok, note)
    info2 = kp.read_info(work)
    check("宏定义生效", "TEST_MACRO" in info2["defines"], str(info2["defines"]))

    print("\n=== 3. 改包含路径 ===")
    ok, note = kp.set_options(work, includes=[".\\start", ".\\User", ".\\NewDir"])
    check("改包含路径成功", ok, note)
    info3 = kp.read_info(work)
    check("路径生效", ".\\NewDir" in info3["includes"], str(info3["includes"]))

    print("\n=== 4. 改优化等级 ===")
    ok, note = kp.set_options(work, optim=2)
    check("改优化等级成功", ok, note)
    info4 = kp.read_info(work)
    check("优化等级生效", info4["optim"] == 2, str(info4["optim"]))

    print("\n=== 5. 加源文件 ===")
    newc = work.parent / "test_added.c"
    newc.write_text("/* test */\nint test_fn(void){return 0;}\n", encoding="utf-8")
    ok, note = kp.add_file(work, newc, group="User")
    check("加源文件成功", ok, note)
    info5 = kp.read_info(work)
    names = [f["name"] for fs in info5["groups"].values() for f in fs]
    check("源文件在列表里", "test_added.c" in names, str(names))

    print("\n=== 6. 重复添加 ===")
    ok2, note2 = kp.add_file(work, newc, group="User")
    check("重复添加被拒", not ok2, note2)

    print("\n=== 7. 新建分组 ===")
    ok, note = kp.add_group(work, "TestGroup")
    check("建分组成功", ok, note)
    info7 = kp.read_info(work)
    check("分组在列表里", "TestGroup" in info7["groups"], str(list(info7["groups"])))

    print("\n=== 8. 删源文件 ===")
    ok, note = kp.remove_file(work, "test_added.c")
    check("删源文件成功", ok, note)
    info8 = kp.read_info(work)
    names8 = [f["name"] for fs in info8["groups"].values() for f in fs]
    check("源文件已删除", "test_added.c" not in names8, str(names8))

    print("\n=== 9. 生成 HEX 开关 ===")
    ok, note = kp.set_options(work, hex_file=True)
    check("开 HEX 成功", ok, note)

    print("\n=== 10. 文件完整性 ===")
    check("工程文件还能解析", bool(kp.read_info(work)))
    baks = list(work.parent.glob("*.bak_*"))
    check("产生了备份", len(baks) >= 1, str(len(baks)))

    # 清理
    try:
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
