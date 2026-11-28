"""抓取嘉立创 DRC 的完整错误列表并分类。

## 为什么要自己抓

`pcb_Drc` 这个 API 有 `check()` 和 `getRealTimeDrcStatus()`，
但**没有"读取当前错误列表"的接口**，而且 `check()` 返回 false
语义不明（可能是"没跑"也可能是"没错误"）。

DRC 结果只能在界面左下角的「DRC」标签页里看。那是个虚拟滚动表格，
能看到的行才在 DOM 里。所以按屏幕坐标抓可见区域，
再翻页把 9 页全抓下来。

## DRC 表格的列（实测）

    错误类型 | 具体类型 | 规则名 | 对象1 | 对象2 | 图层 | 解释 | 序号 | 图层2

举例：
    间距错误 | 钻孔 到 钻孔 | otherClearance |
    钻孔 ($1N11): e24 | 钻孔 ($1N11): e5 | 多层 |
    对象 1到对象 2距离为0mil，应该>= 11.8mil
"""
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.senses.lceda_api import LcedaApi  # noqa: E402

# DRC 面板在页面底部的屏幕范围
_Y_MIN, _Y_MAX, _X_MIN = 750, 960, 260

_READ_JS = """(() => {
  const out = [];
  document.querySelectorAll('*').forEach(el => {
    if (el.children.length > 0) return;
    const r = el.getBoundingClientRect();
    const t = (el.innerText || '').trim();
    if (!t || t.length < 2) return;
    if (r.top > %d && r.top < %d && r.left > %d) {
      out.push({y: Math.round(r.top), x: Math.round(r.left), t: t});
    }
  });
  out.sort((a, b) => a.y - b.y || a.x - b.x);
  const rows = {};
  out.forEach(o => {
    const k = Math.round(o.y / 4) * 4;
    (rows[k] = rows[k] || []).push(o.t);
  });
  return JSON.stringify(
    Object.keys(rows).sort((a, b) => a - b).map(k => rows[k].join(' | ')));
})()"""


def _parse_row(line):
    """把一行 DRC 文本拆成字段。看不懂的返回 None。"""
    parts = [p.strip() for p in line.split("|")]
    if len(parts) < 5:
        return None
    # 错误类型必须是我们认识的
    if not any(k in parts[0] for k in (
            "间距", "线宽", "环宽", "钻孔", "短", "开路", "阻焊",
            "丝印", "铜", "标注", "其他")):
        return None
    return {
        "kind": parts[0],
        "sub": parts[1] if len(parts) > 1 else "",
        "rule": parts[2] if len(parts) > 2 else "",
        "obj1": parts[3] if len(parts) > 3 else "",
        "obj2": parts[4] if len(parts) > 4 else "",
        "layer": parts[5] if len(parts) > 5 else "",
        "why": parts[6] if len(parts) > 6 else "",
    }


def _extract_net(s):
    m = re.search(r"\$1N\d+", str(s or ""))
    return m.group(0) if m else ""


def _extract_id(s):
    m = re.search(r":\s*(e\d+)", str(s or ""))
    return m.group(1) if m else ""


def grab_drc(api, max_pages=20):
    """抓 DRC 面板的全部错误。返回 (items, summary)。"""
    page = api.connect()
    # 点开 DRC 标签
    tabs = page.get_by_text("DRC", exact=True).all()
    if tabs:
        try:
            tabs[-1].click()
            time.sleep(2)
        except Exception:  # noqa: BLE001
            pass

    read = _READ_JS % (_Y_MIN, _Y_MAX, _X_MIN)
    items, seen = [], set()
    total = None

    for pagei in range(max_pages):
        raw = page.evaluate(read)
        try:
            lines = json.loads(raw)
        except ValueError:
            break

        for line in lines:
            m = re.search(r"总计\s*(\d+)\s*条", line)
            if m and total is None:
                total = int(m.group(1))
            it = _parse_row(line)
            if not it:
                continue
            key = (it["obj1"], it["obj2"], it["sub"])
            if key in seen:
                continue
            seen.add(key)
            it["net"] = _extract_net(it["obj1"]) or _extract_net(it["obj2"])
            it["id1"] = _extract_id(it["obj1"])
            it["id2"] = _extract_id(it["obj2"])
            items.append(it)

        # 翻下一页
        try:
            nxt = page.locator('[class*="page"] button, [class*="pagination"] button')
            n = nxt.count()
            clicked = False
            for i in range(n):
                b = nxt.nth(i)
                txt = (b.inner_text() or "").strip()
                if txt in ("下一页", ">", "›") or txt == str(pagei + 2):
                    b.click(timeout=3000)
                    clicked = True
                    break
            if not clicked:
                break
            time.sleep(2)
        except Exception:  # noqa: BLE001
            break

    # 分类统计
    summary = {
        "total_reported": total,
        "grabbed": len(items),
        "by_kind": dict(Counter(x["kind"] for x in items).most_common()),
        "by_sub": dict(Counter(x["sub"] for x in items).most_common(12)),
        "by_layer": dict(Counter(x["layer"] for x in items).most_common(8)),
        "by_rule": dict(Counter(x["rule"] for x in items).most_common(8)),
    }
    # 零距离的（严重：完全重合）
    zero = [x for x in items if "距离为0" in x["why"]]
    summary["zero_distance"] = len(zero)
    return items, summary


def main():
    a = LcedaApi()
    a.ensure_started()
    a.connect()
    print("抓 DRC 中…")
    items, summary = grab_drc(a)
    a.close()

    print("\n=== 汇总 ===")
    for k, v in summary.items():
        print(f"  {k}: {v}")

    print("\n=== 前 20 条 ===")
    for x in items[:20]:
        print(f"  [{x['kind']}/{x['sub']}] {x['obj1']} <-> {x['obj2']}"
              f"  ({x['layer']})  {x['why'][:40]}")

    out = Path(__file__).parent / "drc_dump.json"
    out.write_text(json.dumps({"summary": summary, "items": items},
                              ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(f"\n明细已存：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
