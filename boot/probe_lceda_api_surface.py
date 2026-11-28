"""校验 lceda_api.py 里调用的每个 API 在本地 api-types.d.ts 里真实存在。

## 为什么需要
实测 `pcb_Drc.runDrc` 这个调用是**凭空写的**——本地 0.2.53 的
`PCB_Drc` 类里只有 `check()` / `getRealTimeDrcStatus()` /
`startRealTimeDrc()` / `stopRealTimeDrc()`，没有 runDrc。
这种错误不会在启动时报出来，只有真的跑到那一行才抛
"没有这个方法"，而且那时候用户已经在等结果了。

## 怎么校验
`_EXTAPI_ROOT_` 的属性名是小写开头（`pcb_Drc`），而类型定义里的
类名是 `PCB_Drc`。二者的映射写在 `declare class EDA { ... }` 里，
所以要先读那张表，再去对应的类里找方法。

用法：
    python boot/probe_lceda_api_surface.py
"""

import re
import sys
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

API_DIR = Path(r"F:\software\lceda-pro\resources\app\assets\pro-api")


def find_dts():
    if not API_DIR.is_dir():
        return None
    cands = sorted(API_DIR.glob("*/api-types.d.ts"))
    return cands[-1] if cands else None


def eda_props(src):
    """读 `declare class EDA { pcb_Drc: PCB_Drc; ... }` 的属性→类型表。"""
    m = re.search(r"declare class EDA \{(.*?)\n\}", src, re.S)
    out = {}
    for line in (m.group(1) if m else "").split("\n"):
        mm = re.match(r"\s+(\w+):\s*(\w+);", line)
        if mm:
            out[mm.group(1)] = mm.group(2)
    return out


def calls_in(py_path):
    """把源码里所有 "obj.method" 形式的 API 调用抠出来。"""
    src = py_path.read_text(encoding="utf-8", errors="replace")
    found = set()
    for m in re.finditer(r'"((?:dmt|pcb|sch|sys)_\w+)\.(\w+)"', src):
        found.add((m.group(1), m.group(2), src[:m.start()].count("\n") + 1))
    return sorted(found, key=lambda t: t[2])


def main():
    dts = find_dts()
    if not dts:
        print(f"❌ 找不到 api-types.d.ts（找过 {API_DIR}）")
        return 1
    print(f"类型定义：{dts}")
    src = dts.read_text(encoding="utf-8", errors="coerce")
    props = eda_props(src)
    print(f"EDA 暴露的对象：{len(props)} 个\n")

    py = ROOT / "bot" / "senses" / "lceda_api.py"
    calls = calls_in(py)
    if not calls:
        print("没在 lceda_api.py 里找到 API 调用")
        return 1

    bad = 0
    for obj, meth, line in calls:
        cls = props.get(obj)
        if not cls:
            print(f"❌ L{line}  {obj}.{meth}  —— EDA 上没有 {obj} 这个对象")
            bad += 1
            continue
        i = src.find(f"declare class {cls} ")
        if i < 0:
            print(f"❌ L{line}  {obj}.{meth}  —— 找不到类定义 {cls}")
            bad += 1
            continue
        body = src[i:src.find("\n}", i)]
        if re.search(r"(?m)^\s{4}" + re.escape(meth) + r"\s*\(", body):
            print(f"✅ L{line}  {obj}.{meth}")
        else:
            print(f"❌ L{line}  {obj}.{meth}  —— {cls} 里没有这个方法")
            bad += 1

    print(f"\n{'全部有效' if not bad else '%d 个调用无效' % bad}"
          f"（共 {len(calls)} 个）")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
