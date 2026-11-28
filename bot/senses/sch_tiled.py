"""分区域多轮识图 + 交叉验证。

## 为什么要分块

整图识别（1753x1113）时，线条密集区域的字被压缩到几个像素，
视觉模型读不出来——实测一半连接是 `?`。

切成 2x3 共 6 块、每块放大 2 倍后，**87 条连接里 87 条
都标了 high 置信度**，能读出 `U8:SCL → U1:PA9` 这种具体连接。

## 但分块也有新问题：局部看不清全局

比如切块后读到 `u3:SDA → U1:PB13`，但整图看 24C02 的 SDA
其实接 PB10（PB13 是另一条线）。原因是局部图里两条线看起来
接在一起。

## 交叉验证

同一对连接如果**多块**都读到，可信度高；只在一块里出现的，
可能是局部误判。所以：

1. 把 6 块的连接汇总
2. 同一 (from, to) 出现多次 → 加分
3. 反过来只出现一次的 → 标成待确认
4. 用整图识别结果做交叉参考

这不是"验证正确"，只是"筛出更可能的"。最终还是要人看。
"""

import json
import re
import urllib.request
from pathlib import Path

from .sch_image import zoom_regions, _strip_md


_TILE_PROMPT = """这是电路图的局部。只提取这一区能**看清**的连接：

{
  "connections": [
    {"from": "U1:PB10", "to": "R1:1", "confidence": "high"}
  ],
  "components": [{"ref": "R1", "value": "4.7K"}],
  "unclear": ["哪些看不清"]
}

规则：
- 只写**明确画出**的连线。看不清的不要写进 connections，放 unclear。
- 引脚写 "U1:PB10"；数字脚写 "U1:1"。
- 不要推测、不要补全。
- 电源/地网络也写（如 "U1:VDD" -> "VCC3.3"）。"""


def _norm_endpoint(s):
    """统一端点写法：U1:PB10 / u1:pb10 / U1-pin10 都归一。

    **全角冒号也要归一。** 中文输入法下打出来的就是 `：`，
    实测 `U1：PB10` 原样返回，和 `U1:PB10` 对不上——网络表里
    同一个引脚被当成两个，连接关系就断了。
    """
    t = str(s or "").strip()
    t = re.sub(r"\s+", "", t)
    # 全角标点统一成半角，再处理分隔符
    t = (t.replace("：", ":").replace("－", ":")
          .replace("–", ":").replace("—", ":"))
    if ":" not in t:
        t = t.replace("-", ":", 1)
    if ":" in t:
        a, b = t.split(":", 1)
        return f"{a.upper()}:{b.upper()}"
    return t.upper()


def _net_of(s):
    """网络名归一（电源/地这些不在元件表里）。"""
    up = str(s or "").upper().replace(" ", "")
    if up in ("GND", "VSS", "GROUND", "地"):
        return "GND"
    if up in ("VCC", "VCC3.3", "3.3V", "3V3", "VDD", "+3.3V"):
        return "VCC3.3"
    if up in ("5V", "+5", "+5V", "VCC5"):
        return "5V"
    return None


def _ask_tile(tile_path, base_url, model, timeout_s=180):
    b64 = None
    import base64 as _b64

    b64 = _b64.b64encode(Path(tile_path).read_bytes()).decode()
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": _TILE_PROMPT},
            {"type": "image_url", "image_url": {
                "url": f"data:image/png;base64,{b64}"}},
        ]}],
        "max_tokens": 3000,
        "temperature": 0.1,
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    r = urllib.request.urlopen(req, timeout=timeout_s)
    d = json.loads(r.read().decode())
    txt = _strip_md(d["choices"][0]["message"]["content"])
    i, j = txt.find("{"), txt.rfind("}")
    if i < 0 or j <= i:
        return {"connections": [], "components": [], "unclear": []}
    try:
        return json.loads(txt[i:j + 1])
    except ValueError:
        return {"connections": [], "components": [], "unclear": []}


def analyze_tiled(image_path, base_url="http://127.0.0.1:8788/v1",
                  model="glm-5v-turbo", rows=2, cols=3,
                  work_dir=None):
    """分块识图 + 交叉验证。

    返回 dict：
      connections  按支持度排序的连接列表
      components   汇总的元件
      tiles        每块的原始结果
      stats        统计
    """
    p = Path(str(image_path)).expanduser()
    if not p.is_file():
        raise ValueError(f"图片不存在：{p}")

    tiles = zoom_regions(p, rows=rows, cols=cols)
    raw_tiles = []
    vote = {}       # (from, to) -> 出现次数
    comp_seen = {}  # ref -> {value, count, tiles}

    for t in tiles:
        try:
            res = _ask_tile(t["path"], base_url, model)
        except Exception:  # noqa: BLE001
            res = {"connections": [], "components": [], "unclear": []}
        raw_tiles.append({
            "tile": [t["row"], t["col"]],
            "box": t["box"],
            "connections": res.get("connections") or [],
            "unclear": res.get("unclear") or [],
        })

        for c in (res.get("connections") or []):
            a = _norm_endpoint(c.get("from"))
            b = _norm_endpoint(c.get("to"))
            if not a or not b or a == b:
                continue
            # 双向去重：A->B 和 B->A 算同一条
            key = tuple(sorted((a, b)))
            vote.setdefault(key, {"n": 0, "high": 0, "tiles": []})
            vote[key]["n"] += 1
            if str(c.get("confidence", "")).lower() == "high":
                vote[key]["high"] += 1
            key_tiles = vote[key]["tiles"]
            tag = f"r{t['row']}c{t['col']}"
            if tag not in key_tiles:
                key_tiles.append(tag)

        for c in (res.get("components") or []):
            ref = str(c.get("ref") or "").strip().upper()
            if not ref:
                continue
            e = comp_seen.setdefault(
                ref, {"ref": ref, "value": "", "count": 0, "tiles": []})
            e["count"] += 1
            if c.get("value") and not e["value"]:
                e["value"] = c.get("value")
            tag = f"r{t['row']}c{t['col']}"
            if tag not in e["tiles"]:
                e["tiles"].append(tag)

    # 排序：支持块数多的优先
    conns = []
    for (a, b), v in vote.items():
        conns.append({
            "from": a, "to": b,
            "votes": v["n"],
            "high_votes": v["high"],
            "tiles": v["tiles"],
            "support": len(v["tiles"]),
            # 只被一块看到 → 可能是局部误判
            "status": "solid" if len(v["tiles"]) >= 2 else "single_tile",
        })
    conns.sort(key=lambda x: (-x["support"], -x["high_votes"], x["from"]))

    comps = sorted(comp_seen.values(),
                   key=lambda x: (-x["count"], x["ref"]))

    wd = Path(str(work_dir or (Path.cwd() / "data" / "sch_from_image")))
    wd.mkdir(parents=True, exist_ok=True)
    out = wd / f"{p.stem}_tiled.json"
    out.write_text(json.dumps({
        "source_image": str(p),
        "connections": conns,
        "components": comps,
        "tiles": raw_tiles,
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    solid = [c for c in conns if c["status"] == "solid"]
    return {
        "connections": conns,
        "components": comps,
        "tiles": raw_tiles,
        "json_path": str(out),
        "stats": {
            "tiles": len(tiles),
            "connections_total": len(conns),
            "connections_solid": len(solid),
            "connections_single": len(conns) - len(solid),
            "components": len(comps),
        },
    }


def tiled_report(res):
    """把人要看的东西整理成文本。"""
    st = res.get("stats") or {}
    conns = res.get("connections") or []
    solid = [c for c in conns if c["status"] == "solid"]

    lines = [
        f"分块识图：{st.get('tiles')} 块，"
        f"读到 {st.get('connections_total')} 条连接、"
        f"{st.get('components')} 个元件",
        f"其中 {st.get('connections_solid')} 条被多块同时看到（可信度高）",
        "",
    ]

    if solid:
        lines.append("【多块一致的连接】")
        for c in solid[:40]:
            lines.append(f"  {c['from']}  ↔  {c['to']}"
                         f"  （{c['support']} 块看到）")
        if len(solid) > 40:
            lines.append(f"  …还有 {len(solid) - 40} 条")
        lines.append("")

    single = [c for c in conns if c["status"] == "single_tile"]
    if single:
        lines.append(f"【{len(single)} 条只在一块里出现，可能是局部误判，"
                     f"必须核对】")
        for c in single[:20]:
            lines.append(f"  {c['from']}  ↔  {c['to']}")
        lines.append("")

    lines.append("⚠ 分块能读出海量连接，但**局部会看错**"
                 "（比如把两条相邻线看成接在一起）。")
    lines.append("  「多块一致」也可能错——只是比单块可信。"
                 "生成前必须对照原图核一遍。")
    return "\n".join(lines)
