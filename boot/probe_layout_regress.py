"""离线回归：拿全部历史 spec 跑布局三件套，看有没有误伤场景。

不需要 Blender，也不需要大模型 —— 只验证 `is_figure` / `separate` /
`fix_face` / `add_joint_spheres` 在 127 个历史作业上的行为。

    python boot/probe_layout_regress.py
    python boot/probe_layout_regress.py --big     # 只看大场景
"""
import glob
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from bot.senses.blender_layout import (      # noqa: E402
    _extent, is_figure, add_joint_spheres, fix_face, separate,
)


def load_specs():
    out = []
    for p in glob.glob("data/blender/*/build.py"):
        s = open(p, encoding="utf-8").read()
        m = re.search(r'SPEC = json\.loads\(r"""(.*?)"""\)', s, re.S)
        if not m:
            continue
        try:
            sp = json.loads(m.group(1))
        except Exception:
            continue
        sp["_id"] = Path(p).parent.name
        out.append(sp)
    return out


def biggest_full(shapes):
    """最大件的全长。**不含平面**——地面永远是 60×60，会把每个作业
    都算成"大场景"。"""
    exts = [_extent(s) for s in shapes]
    exts = [e for e in exts if e]
    return max((max(2 * v for v in e) for e in exts), default=0.0)


def snapshot(shapes):
    return [(s.get("type"), tuple(s.get("location") or (0, 0, 0)))
            for s in shapes]


def main():
    only_big = "--big" in sys.argv
    specs = load_specs()
    print(f"{len(specs)} 个历史 spec\n")

    fig = 0
    big_total = 0
    big_fig = 0
    moved_big = 0
    errs = 0
    rows = []
    for sp in specs:
        shapes = [dict(s) for s in (sp.get("shapes") or [])]
        if len(shapes) < 3:
            continue
        bf = biggest_full(shapes)
        try:
            isf = is_figure(shapes)
            n_face = fix_face(shapes)
            n_joint = add_joint_spheres(shapes)
            before = snapshot(shapes)
            moved = separate(shapes)
            after = snapshot(shapes)
            # separate 不该在判定为"人"的模型上动任何东西
            if isf and moved:
                rows.append((sp["_id"], "图" if isf else "景", bf,
                             n_face, n_joint, moved, "!! 人被推开"))
            if isf:
                fig += 1
            if bf > 5.0:
                big_total += 1
                if isf:
                    big_fig += 1
                    rows.append((sp["_id"], "大场景判成人", bf,
                                 n_face, n_joint, moved, "!! 误判"))
                if moved:
                    moved_big += 1
            if "--big" in sys.argv and bf > 5.0:
                rows.append((sp["_id"], "大场景", bf, n_face, n_joint,
                             moved, ""))
        except Exception as exc:  # noqa: BLE001
            errs += 1
            rows.append((sp["_id"], "异常", bf, 0, 0, 0, repr(exc)[:80]))

    if not only_big:
        print(f"判成人：{fig}")
    print(f"大场景（最大件 > 5m）：{big_total} 个，其中误判成人 "
          f"{big_fig} 个，被 separate 推开 {moved_big} 个")
    print(f"异常：{errs}\n")
    for r in rows:
        print(f"  {r[0]} {r[1]:12s} 最大件={r[2]:6.2f} 五官={r[3]:2d} "
              f"关节={r[4]:2d} 推开={r[5]:2d} {r[6]}")


if __name__ == "__main__":
    main()
