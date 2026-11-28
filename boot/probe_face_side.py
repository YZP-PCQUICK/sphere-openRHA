"""离线回归：face_side 判据在全部历史 spec 上的表现。

模拟 `blender.py` 里 main() 的投票逻辑（不含 Blender 依赖），
统计"有多少作业会把相机翻到 +Y"，并打印每个作业的依据。

    python boot/probe_face_side.py
    python boot/probe_face_side.py --detail 0f5965f7
"""
import glob
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")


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


def half(x):
    """半宽（x, y, z），和 blender_layout._extent 同一套语义。"""
    t = x.get("type") or ""
    if t in ("plane", "circle", "disc"):
        return None
    r, w, h, d = (x.get("radius"), x.get("width"),
                  x.get("height"), x.get("depth"))
    size = x.get("size")
    if r is None and w is None and size is not None:
        try:
            v = float(size) / 2
        except (TypeError, ValueError):
            v = 0.3
        return (max(v, 0.02),) * 3
    if r is not None:
        hx = hy = float(r)
    elif w is not None:
        hx = float(w) / 2
        hy = float(h) / 2 if h is not None else hx
    else:
        hx = hy = 0.3
    hz = float(d) / 2 if d is not None else (float(h) / 2 if h is not None else hx)
    return (max(hx, 0.02), max(hy, 0.02), max(hz, 0.02))


def analyse(shapes):
    rows = []
    for s in shapes:
        e = half(s)
        if not e:
            continue
        # 关节球是我们自己补的，不是脸的一部分，不投票。
        # 实测 1a153ce8：头部带 3 票全来自关节球，相机被翻到背面。
        if str(s.get("name") or "") == "关节":
            continue
        rows.append({"e": e, "full": max(2 * v for v in e),
                     "loc": list(s.get("location") or [0, 0, 0]),
                     "name": str(s.get("name") or "")})
    if len(rows) < 5:
        return None
    fulls = sorted(r["full"] for r in rows)
    biggest = fulls[-1] or 1.0
    median = fulls[len(fulls) // 2]
    zs = ([r["loc"][2] - r["e"][2] for r in rows]
          + [r["loc"][2] + r["e"][2] for r in rows])
    zb, zt = min(zs), max(zs)
    # 分带用**中心** z 上限。实测头像包围盒上沿 1.70（眉毛中心 1.63），
    # 下限算成 1.634，整张脸一件都进不去 → 0 票。
    zc_max = max(r["loc"][2] for r in rows)
    xs = [r["loc"][0] for r in rows]
    ys = [r["loc"][1] for r in rows]
    span = max(max(xs) - min(xs), max(ys) - min(ys), zt - zb)
    tight = span <= biggest * 4.0
    fy = sum(r["loc"][1] for r in rows) / len(rows)

    # "细节件"的基准是**头**，不是中位数。
    # 中位数在头像上直接失效：12 件里 8 件是 0.04 米的五官，中位数
    # 就是 0.04，median*0.8=0.032 —— 五官全被判成"大件"排除掉，
    # 一张有完整五官的脸拿到 0 票。
    top_band = [r for r in rows if r["loc"][2] >= zb + (zc_max - zb) * 0.80]
    head_full = max((r["full"] for r in top_band), default=biggest)
    detail_max = head_full * 0.85

    def band(lo, hi):
        return [r for r in rows
                if r["full"] <= detail_max
                and zb + (zc_max - zb) * lo <= r["loc"][2] <= zc_max + 0.001]

    mid = band(0.25, 0.85)
    head = band(0.80, 1.01)
    # 头部至少 3 票才听（眼睛×2 + 鼻子/嘴/眉之一）；不够就**完全不翻**。
    # 实测跑步的人根本没建五官，退回中段带只会被四肢的随机票数带偏。
    both = head if len(head) >= 3 else []
    # 基准线：**头顶带里最大的那件**（= 头）的 y。
    # 实测三种基准都翻过车：
    #   全体均值 —— 坐姿的脚(y=-0.45)把均值拉到 -0.142，五官全判成背面
    #   最大件   —— 头像作业最大的是 torus(e=1,1,1)，y=-0.355 又跑偏
    top_band = sorted((r for r in rows
                       if r["loc"][2] >= zb + (zc_max - zb) * 0.80),
                      key=lambda r: -r["full"])
    body_y = None
    if top_band:
        # 离群大件 = **比第二名大很多**，不是"最大"。实测卡通小孩：
        # 头和头发是两个 0.64 的球，两个一起被丢掉，基准线落到刘海
        # 上（y=-0.315），比眼睛还靠前 → 眼睛耳朵全判背面，相机拍后脑勺。
        if len(top_band) >= 2 and top_band[0]["full"] > top_band[1]["full"] * 2.5:
            top_band = top_band[1:]
        dmax = top_band[0]["full"]
        grp = sorted(r["loc"][1] for r in top_band if r["full"] >= dmax * 0.75)
        body_y = grp[len(grp) // 2]
    if body_y is None:
        body_y = max(rows, key=lambda r: r["full"])["loc"][1]
    return {"tight": tight, "mid": mid, "both": both, "head": head,
            "fy": body_y, "biggest": biggest, "span": span,
            "human_scale": biggest <= 2.5}


def vote(ys, fy):
    """只有拿到**名字级**证据才翻相机。

    几何猜"有没有脸"试过三轮全部翻错（对称盆栽、树冠球）。
    翻错的代价单向：默认机位就是正面，翻了反而给用户看后脑勺。
    所以没名字就不翻。
    """
    if len(ys) < 2:
        return None
    _FACE_W = ("眼", "eye", "鼻", "nose", "嘴", "mouth", "眉",
               "brow", "耳", "ear", "瞳", "pupil", "iris")
    named = [y["loc"][1] for y in ys
             if isinstance(y, dict) and y.get("name")
             and any(w in y["name"].lower() for w in _FACE_W)]
    if len(named) < 2:
        return "FRONT"          # 没有名字证据：保持默认正面
    front = sum(1 for cy in named if cy < fy)
    back = len(named) - front
    return "BACK" if (back >= 2 and back > front * 2) else "FRONT"


def main():
    detail = None
    if "--detail" in sys.argv:
        detail = sys.argv[sys.argv.index("--detail") + 1]

    specs = load_specs()
    print(f"{len(specs)} 个历史 spec\n")
    stats = {"mid": {"BACK": 0, "FRONT": 0, None: 0},
             "both": {"BACK": 0, "FRONT": 0, None: 0},
             "gated": {"BACK": 0, "FRONT": 0, None: 0}}
    flips = []
    for sp in specs:
        a = analyse(sp.get("shapes") or [])
        if not a:
            continue
        for k in ("mid", "both"):
            v = vote(a[k], a["fy"])
            stats[k][v] += 1
        # 新判据：头部优先投票，且必须 tight 且 human_scale
        ys = a["both"]
        v = vote(ys, a["fy"]) if (a["tight"] and a["human_scale"]) else None
        stats["gated"][v] += 1
        if v == "BACK":
            flips.append((sp["_id"], len(sp["shapes"]), len(ys),
                          round(a["biggest"], 2), round(a["span"], 1)))
        if detail and sp["_id"] == detail:
            print(json.dumps({k: v for k, v in a.items()
                              if k != "both"}, ensure_ascii=False, indent=1))
    for k, name in (("mid", "旧：只有中段带"),
                    ("both", "中：中段 + 头部带（不限尺度）"),
                    ("gated", "新：中段 + 头部带 + 人体尺度")):
        d = stats[k]
        print(f"{name:30s} 翻到 +Y {d['BACK']:3d}  保持 -Y {d['FRONT']:3d}"
              f"  不投票 {d[None]:3d}")
    print(f"\n新判据翻到 +Y 的 {len(flips)} 个：")
    for f in flips:
        print(f"    {f[0]} n={f[1]:3d} 票={f[2]:2d} 最大件={f[3]:5.2f} "
              f"跨度={f[4]:5.1f}")


if __name__ == "__main__":
    main()
