"""拿本地保存的 spec 直接重渲，不走大模型。

    python boot/rerender_specs.py standing sitting cartoon
    python boot/rerender_specs.py            # 全部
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

from bot.config import load_config      # noqa: E402
from bot.senses.blender import Blender  # noqa: E402


def main():
    only = [a for a in sys.argv[1:] if not a.startswith("--")]
    cfg = load_config()
    bl = Blender(cfg)
    files = sorted(Path("boot/_specs").glob("*.json"))
    if only:
        files = [p for p in files if p.stem in only]
    out = []
    for p in files:
        spec = json.loads(p.read_text(encoding="utf-8"))
        t0 = time.time()
        job, note = bl.create(spec)
        if not job:
            print(f"❌ {p.stem}: {note}")
            continue
        for _ in range(300):
            time.sleep(2)
            j = bl.jobs.get(job) or {}
            if j.get("status") != "running":
                r = j.get("result") or {}
                if not j.get("ok"):
                    print(f"❌ {p.stem}: {(r.get('log') or '')[-400:]}")
                else:
                    print(f"✅ {p.stem}  {round(time.time()-t0,1)}s  "
                          f"{r.get('render')}")
                    out.append((p.stem, r.get("render")))
                break
        else:
            print(f"❌ {p.stem}: 超时")
    print("\n" + "=" * 50)
    for name, r in out:
        print(f"  {name}: {r}")


if __name__ == "__main__":
    main()
