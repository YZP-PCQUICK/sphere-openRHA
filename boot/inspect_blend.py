"""从一个 .blend 里读出所有物体的世界包围盒，看看真实尺寸和位置。

用法：
    blender --background model_92.blend --python boot/inspect_blend.py
"""

import sys

import bpy
from mathutils import Vector

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

rows = []
for o in bpy.context.scene.objects:
    if o.type not in ("MESH", "CURVE", "FONT"):
        continue
    bb = [o.matrix_world @ Vector(c) for c in o.bound_box]
    mn = Vector((min(v.x for v in bb), min(v.y for v in bb), min(v.z for v in bb)))
    mx = Vector((max(v.x for v in bb), max(v.y for v in bb), max(v.z for v in bb)))
    size = mx - mn
    rows.append((size.x * size.y * size.z, o.name, tuple(round(v, 2) for v in mn),
                 tuple(round(v, 2) for v in size),
                 bool(o.hide_render)))

rows.sort(reverse=True)
print(f"OBJCOUNT {len(rows)}")
print(f"{'name':28s} {'min':24s} {'size':24s} hide")
for vol, name, mn, size, hid in rows:
    print(f"{name[:28]:28s} {str(mn):24s} {str(size):24s} {'H' if hid else ''}")
