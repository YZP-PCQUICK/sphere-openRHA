"""拿真实 spec 跑 fix_face / add_joint_spheres，直观对比前后。

    python boot/probe_layout_csv.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from bot.senses.blender_layout import (          # noqa: E402
    _extent, is_figure, add_joint_spheres, fix_face,
)


def describe(shapes, tag):
    heads = [s for s in shapes
             if (s.get("type") or "") in ("sphere", "ico_sphere")]
    if not heads:
        print(f"  [{tag}] 没有球体")
        return
    head = max(heads, key=lambda s: max(_extent(s) or (0,)))
    hr = max(_extent(head) or (0,))
    hl = list(head.get("location") or [0, 0, 0])
    print(f"  [{tag}] 头 r={hr:.3f} loc=({hl[0]:.2f},{hl[1]:.2f},{hl[2]:.2f}) "
          f"共 {len(shapes)} 件")
    for s in shapes:
        if s is head:
            continue
        e = _extent(s)
        if not e:
            continue
        loc = list(s.get("location") or [0, 0, 0])
        d = sum((loc[i] - hl[i]) ** 2 for i in range(3)) ** 0.5
        if d > hr * 1.6:
            continue
        rel = d / hr
        dia = max(e) * 2 / (hr * 2)
        print(f"      {str(s.get('type')):9s} 直径比={dia:5.2f} "
              f"距头心={rel:4.2f}r  z={loc[2]:.2f} y={loc[1]:+.2f} "
              f"{s.get('name') or ''}")
    print(f"      is_figure = {is_figure(shapes)}")


for p in sorted(Path("boot/_specs").glob("*.json")):
    spec = json.loads(p.read_text(encoding="utf-8"))
    shapes = [dict(s) for s in spec.get("shapes") or []]
    print(f"\n===== {p.stem} =====")
    describe(shapes, "改前")
    n = fix_face(shapes)
    nj = add_joint_spheres(shapes)
    print(f"  fix_face 改 {n} 个；补关节 {nj} 个；总件数 {len(shapes)}")
    describe(shapes, "改后")
