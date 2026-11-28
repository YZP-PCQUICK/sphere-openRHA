"""全模块导入体检：把 bot/ 下每个模块都 import 一遍。

导入失败是最基础也最致命的错误（语法错、循环导入、缺依赖），
而且往往只在某条代码路径上才触发。这个脚本一次性全试，
不依赖任何具体功能。

用法：
    python boot/probe_import_all.py
"""

import importlib
import sys
import traceback
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BOT = ROOT / "bot"


def modules():
    out = []
    for p in sorted(BOT.rglob("*.py")):
        if "__pycache__" in str(p):
            continue
        rel = p.relative_to(ROOT).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        out.append(".".join(parts))
    return out


def main():
    mods = modules()
    print(f"共 {len(mods)} 个模块\n")
    ok = 0
    failed = []
    for name in mods:
        try:
            importlib.import_module(name)
            ok += 1
        except Exception as exc:  # noqa: BLE001
            failed.append((name, exc))
            tb = traceback.format_exc().strip().splitlines()
            print(f"❌ {name}")
            for ln in tb[-4:]:
                print(f"     {ln}")

    print(f"\n{'='*60}")
    print(f"导入成功 {ok}/{len(mods)}")
    if failed:
        print("\n失败清单：")
        for name, exc in failed:
            print(f"  {name}: {type(exc).__name__}: {exc}")
        return 1
    print("✅ 全部模块可导入")
    return 0


if __name__ == "__main__":
    sys.exit(main())
