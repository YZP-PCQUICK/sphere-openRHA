"""零件图 → 建模参数的提取。

和 llm._DESC_ENGINEERING 的区别：
那个是"看清图上有什么"，要求逐字抄尺寸，产出给人读。
这个要的是**能直接建模的结构化参数**：每个尺寸对应哪个部位。

为什么必须分开：
实测让 glm-5v-turbo 用"抄尺寸"的提示词读零件图，它返回
「尺寸：8、φ10、20、R10、33、10、30、45」——一堆散数字，
不知道 45 是底长还是总高，没法用来建模。
换个问法（明确要求"每个尺寸标注在哪个特征上"），它才能给出可用结果。

注意：模型读图一定会出错，尤其是等轴测图的斜向尺寸。
所以这里是**候选**，最终要人确认或跑一遍几何校验。
"""
import json
import re

EXTRACT_PROMPT = """这是一张机械零件图。请提取**能直接用来建模**的参数。

按下面的 JSON 结构输出，不要输出别的：

{
  "part": "零件名（从图形猜，没有就写"零件"）",
  "type": "板件 / 支架 / 轴类 / 法兰 / 块体 / 其它",
  "views": ["主视"、"俯视"、"轴测" 等，图上实际有哪几个],
  "overall": {
    "length": 数字,      // 最长方向的外形尺寸
    "width": 数字,       // 次长方向
    "height": 数字       // 高度方向（垂直于底板）
  },
  "features": [
    {
      "kind": "hole | slot | boss | pocket | step | fillet | chamfer | arc",
      "desc": "一句话描述这个特征在哪",
      "diameter": 数字,     // 圆孔/圆柱用
      "radius": 数字,       // 圆角/圆弧用
      "width": 数字,        // 槽宽/凸台宽
      "depth": 数字,        // 槽深/孔深
      "count": 数量,
      "position": "相对哪个边/哪个角，给坐标或描述"
    }
  ],
  "unclear": ["看不清或图上没标的尺寸，列出来"]
}

硬性要求：
- 尺寸单位都是毫米，只写数字不要带单位
- **每个数字必须能指出它标在图上的哪个位置**，指不出就放进 unclear
- 看不出来的写 null，不要猜一个数字填进去
- 等轴测图（斜着画的那种）里的斜向尺寸容易看错，不确定就写进 unclear
- 如果图上有多个视图，优先用正视图的尺寸，轴测图只用来理解形状
- 直接输出 JSON，不要解释

**轴类/回转体零件的额外要求（很重要）：**
- 沿轴线逐段列出，**每一段都必须是一个独立的 step**，
  哪怕两段直径相同、只是中间有个退刀槽，也要分开列
- 每段都要在 desc 里写清 `直径X，长度Y` 这两个数（能读到就写）
- position 写这段从**哪一端**开始、距离多少毫米
- **φ6 这种"中心孔/螺纹底孔"不是轴段**，不要放进 step，
  用 kind=hole 表示
- 螺纹（M16×1.5 之类）按**大径**当成一段圆柱，kind=step

图上的情况："""


_JSON_OBJ = re.compile(r"\{.*\}", re.S)


def _parse_json(text):
    """从模型输出里抠出 JSON。"""
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        pass
    m = _JSON_OBJ.search(text)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except (TypeError, ValueError):
        return None


def _num(v, lo=0.01, hi=10000):
    """把模型给的值转成靠谱的数字，转不了返回 None。"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not (lo <= f <= hi):
        return None
    return f


def extract(llm, b64, mime="image/png", model=None, hint=""):
    """读零件图，返回结构化参数。

    返回 (dict, note)：
      dict 里 overall / features 已经做过数值校验，非法值被丢掉
      note 说明哪些地方不可靠
    """
    prompt = EXTRACT_PROMPT + (hint or "（无额外说明）")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url",
                 "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ],
        }
    ]
    res = llm.chat(
        messages,
        model=model or llm.vision_model or llm.summary_model,
        temperature=0.0,
        max_tokens=3000,
    )
    text = (res.get("text") or res.get("reasoning") or "").strip()
    data = _parse_json(text)
    if not isinstance(data, dict):
        return None, f"没能解析出 JSON（模型输出前 100 字：{text[:100]}）"

    notes = []

    # 校验外形尺寸
    ov = data.get("overall") or {}
    clean_ov = {}
    for k in ("length", "width", "height"):
        v = _num(ov.get(k))
        if v:
            clean_ov[k] = v
        else:
            notes.append(f"外形.{k} 缺失或非法")
    data["overall"] = clean_ov
    if len(clean_ov) < 3:
        notes.append("外形尺寸不全，建模时可能要补问")

    # 校验特征
    clean_feats = []
    for f in (data.get("features") or [])[:20]:
        if not isinstance(f, dict):
            continue
        kind = str(f.get("kind") or "").strip().lower()
        if kind not in (
            "hole", "slot", "boss", "pocket", "step",
            "fillet", "chamfer", "arc",
        ):
            continue
        item = {"kind": kind}
        for k in ("diameter", "radius", "width", "depth"):
            v = _num(f.get(k))
            if v:
                item[k] = v
        n = _num(f.get("count"), lo=1, hi=100)
        item["count"] = int(n) if n else 1
        item["desc"] = str(f.get("desc") or "")[:80]
        item["position"] = str(f.get("position") or "")[:80]
        # 一个测量值都没有的特征没法建，只留描述当线索
        if not any(k in item for k in ("diameter", "radius", "width", "depth")):
            notes.append(f"特征「{item['desc'] or kind}」没有可用尺寸")
        clean_feats.append(item)
    data["features"] = clean_feats

    if data.get("unclear"):
        notes.append("模型自述不确定：" + "、".join(
            str(x)[:30] for x in list(data["unclear"])[:5]
        ))

    return data, "；".join(notes)


def to_blender_shaft(data, name=""):
    """把**轴类零件**的提取结果转成 Blender spec（一串同轴圆柱）。

    ## 为什么单独写一条
    `to_solidworks_spec` 只会做"矩形底板 + 圆孔"，因为它本来是给
    钣金/板件写的。实测拿它转一根轴（图三 介轮轴，Δ133、φ16/φ18/
    φ25 四段），出来是 133×25×25 的**方板**加三个同心圆孔——
    完全不是那根轴。

    轴类零件的几何本质很简单：**一串同轴圆柱**。把各段按图上标的
    直径和长度从上往下排好，再接几个径向/中心孔，就是成品。

    返回 (shapes, note)。shapes 为 None 表示这条走不通（不是轴类，
    或者读不出段）。

    ## 关于螺纹
    图纸上 M16×1.5-6g 这种螺纹，这里按**外径**做成光圆柱，
    不做螺纹牙型——Blender 里做真螺纹要几百个三角面，而且
    3D 打印/加工时也没人在模型上做牙。note 里会说明这一点。
    """
    if not isinstance(data, dict):
        return None, "没有提取结果"
    kind = str(data.get("type") or "")
    if "轴" not in kind:
        return None, f"不是轴类（识别为「{kind or '未知'}」）"

    # 各段：**只认 step/boss**（圆柱段）。注意不能把 hole 算进来——
    # 实测中心孔 φ16 "M16x1.5" 会被同一个 hole 特征带出 diameter=16，
    # 当成一段轴身，于是轴多出一截（第一版就是这样）。
    segs = []
    for f in data.get("features") or []:
        if not isinstance(f, dict):
            continue
        k = str(f.get("kind") or "").lower()
        if k not in ("step", "boss"):
            continue
        d = f.get("diameter") or (float(f["radius"]) * 2
                                  if f.get("radius") else None)
        if not d:
            continue
        desc = str(f.get("desc") or "")
        pos = str(f.get("position") or "")
        # **长度优先从描述里直接读。** 实测模型会把长度写在 desc 里：
        # "直径18，长度15（由48.50-33.50得出）"、"厚度4.5"。
        _ln = None
        for pat in (r"长度\s*([\d.]+)", r"[长为]\s*([\d.]+)",
                    r"厚度\s*([\d.]+)", r"长\s*([\d.]+)\s*(?:mm|毫米)?"):
            m = re.search(pat, desc) or re.search(pat, pos)
            if m:
                try:
                    _ln = float(m.group(1))
                    break
                except ValueError:
                    continue
        segs.append({
            "d": float(d),
            "len": _ln,
            "desc": desc,
            "pos": pos,
        })
    if len(segs) < 2:
        return None, "读出的圆柱段少于 2 段，建不成轴"

    # **剔掉被误标成 step 的中心孔。** 实测模型会把"轴最左端中心的
    # 螺纹底孔 φ6"标成 step——它不是轴身，是孔。判据：描述里带
    # "孔/底孔/螺纹底孔"，或者直径明显小于其他各段（不到第二细的 70%）。
    _by_d = sorted(s["d"] for s in segs)
    _second = _by_d[1] if len(_by_d) > 1 else _by_d[0]
    _keep = []
    for s in segs:
        _txt = s["desc"] + s["pos"]
        if any(w in _txt for w in ("孔", "底孔", "螺纹底孔")):
            continue
        if s["d"] < _second * 0.70:
            continue
        _keep.append(s)
    if len(_keep) >= 2:
        segs = _keep

    ov = data.get("overall") or {}
    total = float(ov.get("length") or 0)
    if total <= 0:
        return None, "没有总长，定不了各段比例"

    # 段长：优先用描述里直接读到的长度；读不到的按位置均分后再补。
    _have = [s for s in segs if s.get("len")]
    _miss = [s for s in segs if not s.get("len")]
    if _miss and _have:
        _used = sum(s["len"] for s in _have)
        _rest = max(0.1, total - _used)
        _per = _rest / len(_miss)
        for s in _miss:
            s["len"] = _per
        note_extra = "；%d 段长度图上没直接标，按总长均分" % len(_miss)
    elif _miss:
        for s in segs:
            s["len"] = total / len(segs)
        note_extra = "；各段长度都读不到，按总长均分"
    else:
        note_extra = ""

    # 顺序：按位置文本里的"距左端面 N"排；读不到就按直径从大到小
    def _posnum(s):
        m = re.search(r"距[^0-9]{0,8}([\d.]+)", s.get("pos") or "")
        if not m:
            m = re.search(r"距[^0-9]{0,8}([\d.]+)", s.get("desc") or "")
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                pass
        return None

    _pos = [_posnum(s) for s in segs]
    if all(v is not None for v in _pos):
        ordered = [segs[i] for i in sorted(range(len(segs)),
                                           key=lambda i: _pos[i])]
        note_extra += "；按图上「距左端面」排序"
    else:
        # **没有位置信息时的兜底：相同直径的段必须相邻。**
        # 轴是阶梯体，正常形态是 φ16→φ18→φ25→φ16，**不会**交替
        # 成 φ16→φ25→φ18→φ16。模型给的顺序常是乱的（实测三次
        # 给出三种不同顺序），这里按直径**先升后降**重排——
        # 法兰/轴肩在中间、两端细，是轴最常见的形态。
        # 做法：把直径**从小到大**排成一条链，再从最大处往回折，
        # 形成对称梯形；奇数个时会有一段落单在峰顶。
        _by = sorted(segs, key=lambda s: s["d"])
        _up = []
        _down = []
        for _i, _s in enumerate(_by):
            if _i % 2 == 0:
                _up.append(_s)
            else:
                _down.append(_s)
        ordered = _up + list(reversed(_down))
        note_extra += "；段顺序按直径梯形重排（图上位置读不出来）"

    # 长度归一：总和要和总长对上（模型的长度常有十几毫米的出入）
    _sum = sum(s["len"] for s in ordered)
    if _sum <= 0:
        return None, "各段长度算不出来"
    if abs(_sum - total) > 0.5:
        _k = total / _sum
        for s in ordered:
            s["len"] *= _k
        note_extra += "（各段长度按总长 %g 等比校正）" % total

    shapes = []
    z = 0.0
    for i, s in enumerate(ordered):
        ln = max(0.05, float(s["len"]))
        shapes.append({
            "type": "cylinder",
            "name": "段%d_φ%g" % (i + 1, round(s["d"], 1)),
            "radius": round(s["d"] / 2.0, 3),
            "depth": round(ln, 3),
            "location": [0.0, 0.0, round(z + ln / 2.0, 3)],
            "color": [0.42, 0.45, 0.50],
            "vertices": 48,
        })
        z += ln

    # 径向孔 / 中心孔：有直径就挖
    booleans = [{"op": "union", "from": 0, "to": i}
                for i in range(1, len(shapes))]
    idx = len(shapes)
    notes = []
    _seen_holes = set()
    for f in data.get("features") or []:
        if not isinstance(f, dict) or str(f.get("kind")).lower() != "hole":
            continue
        d = f.get("diameter")
        if not d:
            continue
        pos = str(f.get("position") or "") + " " + str(f.get("desc") or "")
        # **同一个孔可能被读两遍。** 实测 M16 螺纹孔被拆成
        # "螺纹底孔 φ6" 和 "M16 大径 φ16" 两条，各挖一个孔。
        # 判据：都判成中心孔的，只留第一个（后面的是同一个孔的不同直径）。
        _is_center = any(w in pos for w in ("中心", "轴心", "中间", "轴向"))
        if _is_center and "center" in _seen_holes:
            continue
        if _is_center:
            _seen_holes.add("center")
        # 中心孔：说"中心/中间/轴心"或"H9"多半是轴向孔
        if any(w in pos for w in ("中心", "轴心", "中间", "轴向", "端面")):
            depth = float(f.get("depth") or total * 0.5)
            shapes.append({
                "type": "cylinder",
                "name": "中心孔",
                "radius": round(float(d) / 2.0, 3),
                "depth": round(min(depth, total), 3),
                "location": [0.0, 0.0, round(z - min(depth, total) / 2.0, 3)],
                "color": [0.15, 0.15, 0.17],
                "vertices": 48,
            })
        else:
            # 径向孔：横穿整根轴，长度取最大直径的两倍
            _span = max(2.0 * max(s["radius"] for s in shapes),
                        4.0 * float(d))
            shapes.append({
                "type": "cylinder",
                "name": "径向孔",
                "radius": round(float(d) / 2.0, 3),
                "depth": round(_span, 3),
                "location": [0.0, 0.0, round(z * 0.45, 3)],
                "rotation": [90.0, 0.0, 0.0],
                "color": [0.15, 0.15, 0.17],
                "vertices": 48,
            })
        booleans.append({"op": "difference", "from": 0, "to": idx})
        idx += 1
        notes.append("孔 φ%g" % d)

    spec = {
        "title": name or (str(data.get("part") or "轴")[:20]),
        "shapes": shapes,
        "booleans": booleans,
        "user_text": "轴类零件，按工程图",
        "render": {"width": 900, "height": 700, "samples": 48},
    }
    note = "按 %d 段圆柱排布，总长 %g" % (len(ordered), z)
    if notes:
        note += "；挖了 " + "、".join(notes)
    if note_extra:
        note += note_extra
    note += "；螺纹按外径做成光圆柱"
    if data.get("unclear"):
        note += "；图上不确定：" + "、".join(
            str(x)[:24] for x in list(data["unclear"])[:3])
    return spec, note


def to_solidworks_spec(data, name=""):
    """把提取结果转成【实体】能用的 spec。

    只处理**能确定**的部分：一个矩形底板 + 内部的圆孔。
    复杂特征（台阶、凸台、斜槽）先不转，列在 note 里让人看。

    这样做的原因：宁可建一个粗糙但正确的基体，也不要把一堆
    猜来的参数塞进去建出一个错的东西——后者更难发现问题。
    """
    if not data:
        return None, "没有提取结果"
    ov = data.get("overall") or {}
    L = ov.get("length")
    W = ov.get("width")
    H = ov.get("height")
    if not (L and W and H):
        return None, "外形长宽高不全，建不了"

    feats = [{"type": "rect", "p1": [0, 0], "p2": [L, W]}]
    holes = 0
    skipped = []

    for f in data.get("features") or []:
        if f.get("kind") == "hole" and f.get("diameter"):
            # 只知道孔径不知道位置，暂时放在中心；位置需要人确认
            r = f["diameter"] / 2
            pos = f.get("position") or ""
            m = re.findall(r"-?\d+\.?\d*", pos)
            if len(m) >= 2:
                cx, cy = float(m[0]), float(m[1])
            else:
                cx, cy = L / 2, W / 2     # 放中心，标记为待确认
                skipped.append(f"孔 Ø{f['diameter']} 位置不明，暂放中心")
            feats.append({"type": "circle", "center": [cx, cy], "radius": r})
            holes += 1
        elif f.get("kind") in ("step", "pocket", "slot", "boss", "arc"):
            skipped.append(f"{f.get('kind')} 「{f.get('desc') or ''}」需要多步特征，暂不支持")

    spec = {
        "op": "建模",
        "name": name or (str(data.get("part") or "零件")[:20]),
        "thickness": H,
        "features": feats,
    }
    note = f"建了外形 {L}×{W}×{H} 和 {holes} 个孔"
    if skipped:
        note += "；未处理：" + "；".join(skipped[:4])
    return spec, note
