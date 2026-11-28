"""A/B：补关节球到底有没有用。

保存的 spec 是**后处理过**的（build.py 里嵌的 shapes 已经被
fix_face / separate / add_joint_spheres 改过），所以先剥掉上一轮
留下的 "关节" 球，再分别渲"补"和"不补"两版。

    python boot/ab_joints.py standing sitting running robot
    python boot/ab_joints.py            # 全部
"""
import json
import sys
import time
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot.senses.blender_layout as L           # noqa: E402
from bot.config import load_config              # noqa: E402
from bot.senses.blender import Blender          # noqa: E402


def strip_joints(spec):
    out = dict(spec)
    out["shapes"] = [s for s in spec.get("shapes") or []
                     if str(s.get("name") or "") != L._JOINT_TAG]
    return out


def run(bl, spec, tag):
    job, note = bl.create(spec)
    if not job:
        print(f"❌ {tag}: {note}")
        return None
    for _ in range(300):
        time.sleep(1)
        j = bl.jobs.get(job) or {}
        if j.get("status") != "running":
            r = j.get("result") or {}
            if not j.get("ok"):
                print(f"❌ {tag}: {(r.get('log') or '')[-300:]}")
                return None
            return r.get("render")
    print(f"❌ {tag}: 超时")
    return None


def main():
    only = [a for a in sys.argv[1:] if not a.startswith("--")]
    cfg = load_config()
    bl = Blender(cfg)
    files = sorted(Path("boot/_specs").glob("*.json"))
    if only:
        files = [p for p in files if p.stem in only]

    real = L.add_joint_spheres
    out = []
    for p in files:
        spec = strip_joints(json.loads(p.read_text(encoding="utf-8")))
        n = len(spec["shapes"])

        L.add_joint_spheres = real
        on = run(bl, spec, f"{p.stem}-on")
        L.add_joint_spheres = lambda s: 0        # noqa: E731
        off = run(bl, spec, f"{p.stem}-off")
        out.append((p.stem, n, on, off))

    L.add_joint_spheres = real
    print("\n" + "=" * 60)
    for name, n, on, off in out:
        print(f"  {name:10s} n={n:2d}\n     补: {on}\n     不补: {off}")


if __name__ == "__main__":
    main()
