"""原理图图片 → 嘉立创工程。

## 这条链能做到哪，先说清楚

用户想要的是：**给一张电路原理图截图，机器人直接产出嘉立创工程
（里面有原理图 + PCB）**。

我把每一环都实测过了，结论是：**能做，但视觉读连线不可靠，
需要人确认那一步。**

### 各环节实测

| 环节 | 状态 | 说明 |
|---|---|---|
| 视觉读元件清单 | ✅ 可用 | 39 个元件、型号/参数基本对，但有低级错误 |
| 视觉读引脚连线 | ⚠️ 不可靠 | 线交叉太多，一半读成 `?`，还会错位 |
| 搜嘉立创器件库 | ✅ 完整 | `lib_Device.search()` 返回符号+封装+3D uuid |
| 新建原理图 | ✅ 有 API | `sch_PrimitiveComponent.create()` |
| 画导线 | ✅ 有 API | `sch_PrimitiveWire.create()` |
| 放网络标号 | ✅ 有 API | `createNetFlag` / `createNetPort` |
| 导出 DSN 布线 | ✅ 已验证 | 见 `lceda_api.route_pcb_via_api` |

### 视觉识别的真实准确率（实测那张 STM32 板）

**读对**：39 个元件、6 个 IC（STM32F103C8T6/TB6612FNG/24C02/74HC14A…）、
晶振、按键、蜂鸣器、全部电容电阻的位号和参数、分类。

**读错**（这些错误很典型）：
- `8550` 读成 `8555`
- 电阻 `R3` 的 1K 读成 4.7K
- 电源芯片 U4 图上只写 Vin/Vout/GND，模型**自己猜**成 AMS1117
- 引脚映射错位：`OLED_SDA` 是 PB7，读成 PA3
- `KEY3: U1:PA0` 与另一个网络重复
- 连接目标一半是 `?`

**放大局部后引脚名更准**（PB12/NSS/CK 全对），但连线目标依然大量 `?`。

### 所以方案是这样

不假装全自动：

1. **视觉读元件清单** → 高置信度，直接用
2. **视觉读连接关系** → 只作参考，标成"待确认"
3. **器件库搜索** → 用型号拿真实符号和封装
4. **生成工程** → 先出元件清单 + 报告，**让人确认**
5. 确认后再画原理图（可选）和布线

宁可慢一步，也不要生成一块连错线的板子 —— 那比不做更糟。
"""

import json
import re
import time
import urllib.request
from pathlib import Path

from .lceda_api import LcedaApiError, LcedaApi  # noqa: F401


# ---------- 视觉识别 ----------

_VISION_PROMPT_FULL = """仔细看这张电路原理图，提取元件清单和网络连接。

输出 JSON（只输出 JSON，不要 markdown 代码块）：
{
  "components": [
    {"ref": "U1", "value": "STM32F103C8T6", "type": "IC",
     "package": "LQFP48", "pins": 48, "confidence": "high"}
  ],
  "nets": [
    {"name": "VCC3.3", "nodes": ["U1:1", "R1:1"], "confidence": "high"}
  ],
  "unclear": ["看不清的地方"]
}

**铁律**：
- 只写图上**印着的字**。型号看不清就写 "?"，**绝对不要猜**。
- 引脚写成 "U1:PA9"；数字脚写 "U1:1"。
- 只有**明确**看到线连在一起才写进 nets，不确定的不要写。
- confidence: high（字清清楚楚）/ low（模糊或推断）
- 电源网络（VCC3.3/VDD/5V/GND）也要列"""

_VISION_PROMPT_ZOOM = """这是电路图的局部。只提取这一区能**看清**的：

{
  "components": [{"ref":"R1","value":"4.7K","type":"Resistor"}],
  "connections": [
    {"from":"U1:PB10","to":"R1:1","confidence":"high"}
  ],
  "unclear": ["哪些看不清"]
}

只写图上印着的字和明确画出的连线。看不清写 "?"，不要猜。"""


def _strip_md(text):
    t = str(text or "").strip()
    t = re.sub(r"^```\w*\n?", "", t)
    t = re.sub(r"\n?```$", "", t)
    return t.strip()


def read_schematic_image(image_path, base_url="http://127.0.0.1:8788/v1",
                         model="glm-5v-turbo", timeout_s=300):
    """让视觉模型读原理图，返回 (dict, 原文)。

    只做提取，不做任何"补全"。看不清的地方保留在 unclear 里。
    """
    p = Path(str(image_path)).expanduser()
    if not p.is_file():
        raise ValueError(f"图片不存在：{p}")

    import base64

    raw = p.read_bytes()
    ext = p.suffix.lower().lstrip(".")
    mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png",
            "bmp": "bmp", "webp": "webp"}.get(ext, "jpeg")
    b64 = base64.b64encode(raw).decode()

    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": _VISION_PROMPT_FULL},
                {"type": "image_url", "image_url": {
                    "url": f"data:image/{mime};base64,{b64}"}},
            ],
        }],
        "max_tokens": 8000,
        "temperature": 0.1,
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        r = urllib.request.urlopen(req, timeout=timeout_s)
        d = json.loads(r.read().decode())
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"视觉模型调用失败：{str(exc)[:150]}")

    txt = d["choices"][0]["message"]["content"]
    parsed = _strip_md(txt)
    try:
        data = json.loads(parsed)
    except ValueError:
        # 模型偶尔会包一层说明文字，抠出第一个 { 到最后一个 }
        i, j = parsed.find("{"), parsed.rfind("}")
        if i >= 0 and j > i:
            try:
                data = json.loads(parsed[i:j + 1])
            except ValueError:
                data = {"components": [], "nets": [], "unclear": [],
                        "parse_error": parsed[:400]}
        else:
            data = {"components": [], "nets": [], "unclear": [],
                    "parse_error": parsed[:400]}
    return data, txt


def zoom_regions(image_path, rows=2, cols=2, overlap=0.1):
    """把大图切成几块，每块放大 —— 局部识别比整图准。"""
    from PIL import Image

    p = Path(str(image_path)).expanduser()
    img = Image.open(p)
    w, h = img.size
    out = []

    for r in range(rows):
        for c in range(cols):
            x0 = int(w * (c / cols - overlap / 2))
            x1 = int(w * ((c + 1) / cols + overlap / 2))
            y0 = int(h * (r / rows - overlap / 2))
            y1 = int(h * ((r + 1) / rows + overlap / 2))
            x0, y0 = max(0, x0), max(0, y0)
            x1, y1 = min(w, x1), min(h, y1)
            tile = img.crop((x0, y0, x1, y1))
            # 放大 2 倍，小字能看清
            tile = tile.resize((tile.width * 2, tile.height * 2),
                               Image.LANCZOS)
            name = f"{p.stem}_r{r}c{c}.png"
            dst = p.parent / name
            tile.save(dst)
            out.append({
                "path": str(dst), "row": r, "col": c,
                "box": [x0, y0, x1, y1],
            })
    return out


# ---------- 器件库 ----------

# 元件类型 → 封装名里应该出现的关键词。
#
# ## 为什么必须过滤
#
# 光用参数搜会匹配到完全不相关的东西。实测：
#   "4.7K"  → RES-ARRAY-SMD_1206-8P（8 脚排阻，不是普通电阻）
#   "1K"    → KF2EDGV 接线端子
#   "10K"   → PX9210K（BGA-96 芯片）
#   "30pF"  → LXRW19V600（DFN-4 芯片）
#
# 所以搜完必须按 `footprintName` 里的封装关键词过一遍，
# 不符合的直接丢掉——宁可标"没匹配上"，也不要塞个错的进去。
# 搜索时给搜索词加的封装限定（提高命中率）
_FP_HINT_KEY = {
    "resistor": "R0603",
    "capacitor": "C0603",
    "inductor": "L0603",
    "diode": "SOD-123",
    "led": "LED 0603",
    "transistor": "SOT-23",
    "ic": "",
    "crystal": "HC-49",
    "connector": "CONN",
    "button": "SW-SMD",
    "buzzer": "BUZ",
}

_FP_HINTS = {
    # 电阻：**必须是单个贴片电阻**。不能放 RES- 这种宽泛词，
    # 否则 RES-ARRAY（排阻）会被放行——实测 4.7K 就这样匹配到了
    # 8 脚排阻。
    # 贴片电阻：R0402 / R0603 / R0805 / R1206 / R1210 / R2010 / R2512
    "resistor": (r"^R(0402|0603|0805|1206|1210|1812|2010|2512)$",
                 r"^R[_-]?SMD", r"^RES-SMD"),
    # 电容同理：CAP-TH 是直插，板子是贴片的，不能要
    "capacitor": (r"^C0[468]0[23]$", r"^C1[02]06$",
                  r"^CAP-SMD", r"^CAPC", r"^C_", r"^C-"),
    "inductor": (r"^L0[468]0[23]$", r"^IND-SMD", r"^L_"),
    "transistor": (r"SOT-23", r"SOT-223", r"TO-92", r"SOT-89"),
    "diode": (r"SOD-", r"SMA", r"SMB", r"SMC", r"^DO-"),
    "led": (r"LED", r"SOD-"),
    # IC：要有明确的芯片封装
    "ic": (r"LQFP", r"TQFP", r"QFN", r"SOP-", r"SSOP-", r"TSSOP-",
           r"DIP-", r"SOIC-", r"BGA", r"MSOP"),
    "crystal": (r"HC-49", r"CRYSTAL", r"XTAL", r"OSC-", r"CSMD",
                r"SMD-", r"^XTAL"),
    "connector": (r"CONN", r"HDR", r"HEADER", r"P2\.54", r"P1\.27",
                  r"P2\.0", r"P1\.5", r"USB", r"MX1\.25"),
    "button": (r"^SW-", r"^KEY", r"TACT", r"^TS-"),
    "buzzer": (r"BUZ", r"SPEAKER"),
    "relay": (r"RELAY", r"SRD-", r"HK-", r"JQC-"),
    "fuse": (r"FUSE", r"^F0[468]0[23]$"),
}

# 位号前缀同时给一个兜底类型（视觉模型 type 字段常给错或给空）
_REF_KIND = {
    "R": "resistor", "C": "capacitor", "L": "inductor",
    "Q": "transistor", "D": "led", "U": "ic",
    "Y": "crystal", "X": "crystal", "S": "button", "SW": "button",
    "K": "relay", "LS": "buzzer", "P": "connector",
    "J": "connector", "CN": "connector", "H": "hole",
}

# 识别出来的 type 字段（视觉模型给的）→ 我们内部类型
_TYPE_ALIAS = {
    "resistor": "resistor", "电阻": "resistor",
    "capacitor": "capacitor", "电容": "capacitor",
    "inductor": "inductor", "电感": "inductor",
    "transistor": "transistor", "三极管": "transistor",
    "diode": "diode", "二极管": "diode",
    "led": "led", "发光二极管": "led",
    "ic": "ic", "芯片": "ic", "integrated circuit": "ic",
    "crystal": "crystal", "晶振": "crystal", "oscillator": "crystal",
    "connector": "connector", "连接器": "connector", "header": "connector",
    "button": "button", "按键": "button", "switch": "button",
    "buzzer": "buzzer", "蜂鸣器": "buzzer",
    "relay": "relay", "继电器": "relay",
    "fuse": "fuse", "保险丝": "fuse",
    "mounting hole": "hole", "固定孔": "hole",
}


def _guess_kind(comp):
    """从元件描述猜它的类型，用于过滤封装。"""
    ty = str(comp.get("type") or "").strip().lower()
    if ty in _TYPE_ALIAS:
        return _TYPE_ALIAS[ty]
    # 再从位号前缀猜（R/C/L/D/Q/U/Y/SW/S/P/J）
    ref = str(comp.get("ref") or "").upper()
    m = re.match(r"^([A-Z]+)", ref)
    if m:
        pre = m.group(1)
        return _REF_KIND.get(pre, "")
    return ""


def _fp_score(cand, kind):
    """封装名和元件类型对不对得上。

    hints 里是**正则**，用 `re.search` 匹配（不区分大小写）。
    用正则而不是子串，因为 "RES-" 这种宽泛词会把 RES-ARRAY
    （排阻）也放行。
    """
    if not kind or kind == "hole":
        return True
    hints = _FP_HINTS.get(kind)
    if not hints:
        return True
    fp = str(cand.get("footprint_name") or "").upper()
    if not fp:
        return False
    for h in hints:
        try:
            if re.search(h, fp, re.I):
                return True
        except re.error:
            if h.upper() in fp:
                return True
    return False


def search_device(api, keyword, library_uuid=None, limit=10):
    """在嘉立创器件库里搜型号，返回符号/封装/3D 的 uuid。

    这些 uuid 是**关键**：有了它们才能放元件，
    而且 PCB 封装也一起来了（原理图 PCB 一次搞定）。
    """
    page = api.connect()
    code = (
        "(async () => {\n"
        "  try {\n"
        "    const root = window._EXTAPI_ROOT_;\n"
        f"    const lib = {json.dumps(library_uuid)} || "
        "await root.lib_LibrariesList.getSystemLibraryUuid();\n"
        f"    const r = await root.lib_Device.search("
        f"{json.dumps(keyword)}, lib, null, null, {int(limit)}, 1);\n"
        "    return JSON.stringify({__ok: r || []});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"搜器件失败：{out['__err']}")

    result = []
    for d in out["__ok"]:
        result.append({
            "name": d.get("name") or "",
            "uuid": d.get("uuid") or "",
            "library_uuid": d.get("libraryUuid") or "",
            "symbol_uuid": d.get("symbolUuid") or "",
            "footprint_uuid": d.get("footprintUuid") or "",
            "footprint_name": d.get("footprintName") or "",
            "model3d_uuid": d.get("model3DUuid") or "",
            "lcsc_id": (d.get("otherProperty") or {}).get(
                "Supplier Part") or d.get("supplierId") or "",
            "manufacturer": d.get("manufacturer") or "",
            "description": (d.get("description") or "")[:120],
        })
    return result


def resolve_components(api, components, pause_s=0.15):
    """把识别出来的元件逐个去器件库搜，配上符号和封装。

    ## 匹配策略

    1. 型号/参数原文搜
    2. **按封装关键词过滤** —— 这一步必不可少。不过滤的话
       "4.7K" 会匹配到 8 脚排阻、"1K" 会匹配到接线端子。
    3. 过滤后还搜不到就标记 `missing`，**不编造 uuid**

    返回值里每个元件带 `matched` / `candidates` / `status`。
    """
    resolved = []
    for c in (components or []):
        ref = str(c.get("ref") or "").strip()
        if not ref:
            continue
        kind = _guess_kind(c)
        val = str(c.get("value") or "").strip()

        entry = dict(c)
        entry["kind"] = kind
        entry["matched"] = None
        entry["candidates"] = []
        entry["status"] = "unmatched"

        if kind == "hole":
            entry["status"] = "skip"
            resolved.append(entry)
            continue

        # 搜索词：先原值，再加「封装 + 值」的组合。
        # 实测搜 "10k" 返回的是 BGA 芯片、排阻、可调电阻，
        # 加封装限定（"R0603 10k"）才能搜到真正的贴片电阻。
        keys = []
        clean = str(val or "").replace("Ω", "").replace("ω", "").strip()
        if clean and clean not in ("?", ""):
            keys.append(clean)
        kind_hint = _FP_HINT_KEY.get(kind)
        if kind_hint and clean:
            keys.append(f"{kind_hint} {clean}")

        for key in keys[:2]:
            try:
                cands = search_device(api, key, limit=12)
            except LcedaApiError:
                cands = []
            # **关键：按封装过滤**
            good = [x for x in cands if _fp_score(x, kind)]
            if good:
                entry["candidates"] = good
                entry["matched"] = good[0]
                entry["status"] = "matched"
                break
            if cands and not entry["candidates"]:
                # 记下原始候选，方便人看为什么没匹配上
                entry["candidates"] = cands[:3]
            time.sleep(pause_s)

        if entry["status"] != "matched":
            entry["status"] = "missing"
        resolved.append(entry)
        time.sleep(pause_s)

    return resolved


# ---------- 报告 ----------

def build_report(parsed, resolved):
    """生成给人确认的报告。"""
    comps = parsed.get("components") or []
    nets = parsed.get("nets") or []
    unclear = parsed.get("unclear") or []

    matched = [r for r in resolved if r.get("status") == "matched"]
    missing = [r for r in resolved if r.get("status") != "matched"]

    lines = [
        f"识别到 {len(comps)} 个元件、{len(nets)} 个网络",
        f"器件库匹配上 {len(matched)} 个，没匹配上 {len(missing)} 个",
        "",
    ]

    if matched:
        lines.append("【已匹配】")
        for r in matched[:30]:
            # **`matched` 字段不保证存在。** 原来写 r["matched"]，
            # 只要有一条匹配结果没带这个键就 KeyError，整份报告生成失败
            # ——用户看到的是"识别失败"，其实元件都认出来了。
            m = r.get("matched") or r.get("device") or {}
            if not isinstance(m, dict):
                m = {}
            _nm = m.get("name") or "（未命名器件）"
            _lcsc = m.get("lcsc_id") or "—"
            _fp = m.get("footprint_name") or "—"
            lines.append(
                f"  {r.get('ref', '?')}  {r.get('value') or ''}  →  {_nm}"
                f"（{_lcsc}，封装 {_fp}）")
        if len(matched) > 30:
            lines.append(f"  …还有 {len(matched) - 30} 个")
        lines.append("")

    if missing:
        lines.append("【没匹配上，要人工指定】")
        for r in missing[:20]:
            lines.append(f"  {r.get('ref', '?')}  {r.get('value') or ''}")
        lines.append("")

    low = [r for r in matched if r.get("confidence") == "low"]
    if low:
        lines.append("【识别置信度低，建议核对】")
        for r in low[:10]:
            lines.append(f"  {r['ref']}  {r.get('value')}")
        lines.append("")

    if unclear:
        lines.append("【看不清的地方】")
        for u in unclear[:15]:
            lines.append(f"  {u}")
        lines.append("")

    low_nets = [n for n in nets if n.get("confidence") == "low"]
    if low_nets:
        lines.append(f"【{len(low_nets)} 个网络置信度低，务必核对】")

    lines.append("")
    lines.append("⚠ 视觉识别读**连线**不可靠（实测一半读成 ?，还会错位）。")
    lines.append("  元件清单可以用，连接关系请对照原图核一遍再往下走。")

    return "\n".join(lines)


def analyze_image(image_path, api=None, base_url="http://127.0.0.1:8788/v1",
                  model="glm-5v-turbo", work_dir=None, do_match=True):
    """完整分析：读图 → 匹配器件 → 出报告。

    返回 dict：
      parsed      视觉识别原始结果
      resolved    匹配了器件的元件列表
      report      给人看的报告文本
      json_path   完整数据存哪了
    """
    parsed, raw_text = read_schematic_image(
        image_path, base_url=base_url, model=model)

    resolved = []
    if do_match and api is not None:
        try:
            resolved = resolve_components(api, parsed.get("components"))
        except Exception:  # noqa: BLE001
            resolved = []

    report = build_report(parsed, resolved)

    wd = Path(str(work_dir or (Path.cwd() / "data" / "sch_from_image")))
    wd.mkdir(parents=True, exist_ok=True)
    stem = Path(str(image_path)).stem
    out = wd / f"{stem}_parsed.json"
    out.write_text(json.dumps({
        "source_image": str(image_path),
        "parsed": parsed,
        "resolved": resolved,
        "raw_text": raw_text,
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    return {
        "parsed": parsed,
        "resolved": resolved,
        "report": report,
        "json_path": str(out),
    }
