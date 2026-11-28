"""让主控模型参与布局决策。

## 为什么需要模型参与

纯算法调权重是死路：实测这块板

    贴边权重 10 → 元素全被推到板边，中间空一大片
    贴边权重 0  → 按键散在板子中间，手按不到

而且不同板子的"合理布局"完全不同：

    - 量产板：按键贴边、元件分散、信号走线最短
    - 小型板：能塞进去就行，密度优先
    - 高频板：去耦电容必须紧贴电源脚，其他让位
    - 手工焊接的板：元件间距要够大，宁可板子大点

这些判断**需要看具体电路**，不是调参数能解决的。

## 方案：模型看数据 → 给权重和约束

流程：

    1. 算当前布局的各项指标（贴边/分散/铺开/HPWL/重叠）
    2. 把指标 + 元件清单 + 用户要求交给主控模型
    3. 模型输出一组权重和建议
    4. 按模型给的参数跑布局
    5. 再算指标，看是否改善
    6. 不够好就再来一轮（最多 N 轮）

模型不需要懂几何 —— 它只需要根据**数字**判断
"现在主要问题是太挤还是太空"。

## 模型能调什么

    w_edge         贴边权重（0 = 不管，20 = 强制贴边）
    w_dispersion   分散权重（焊接空间）
    w_coverage     铺开权重（用满板面）
    w_crossings    交叉权重
    edge_target    贴边距离（mm）
    disp_gap       最小焊接间距（mm）
    gap_mm         元件间距
    note           给人看的说明
"""

import json
import re


_DECIDE_PROMPT = """你是 PCB 布局参数调优助手。根据当前布局的**量化指标**，
给出一组新的布局参数。

【板子信息】
板框 {board_w:.1f} × {board_h:.1f} mm，{n_comp} 个元件

【元件清单】
{components}

【当前指标】（越小越好）
HPWL（连线总长）      {hpwl:.1f} mm
交叉数                {crossings}
重叠面积              {overlap:.2f} mm²
贴边违规              {edge_pen:.1f}   （该贴边的元件偏离板边）
  违规元件：{edge_bad}
分散不足              {disp_pen:.1f}   （{disp_bad} 对元件间距不够）
铺开不均              {cov_pen:.1f}
  九宫格占用：{cells}

【用户要求】
{requirements}

【可用参数】
w_edge        0~20   贴边权重。按键/USB/连接器贴板边的力度
w_dispersion  0~10   分散权重。元件之间留焊接空间的力度
w_coverage    0~10   铺开权重。元件分布到整个板面的力度
w_crossings   0~10   交叉权重。减少飞线交叉的力度
edge_target   1~10   贴边距离（mm）
disp_gap      0.5~5  最小焊接间距（mm）
gap_mm        0.3~3  元件间距（mm）

【判断依据】
- 贴边违规大 → 提高 w_edge，但注意别让元件全挤到边上
- 分散不足（对多）→ 提高 w_dispersion 或 disp_gap
- 九宫格有 0 → 提高 w_coverage
- 交叉多 → 适度提高 w_crossings（但给太大会让线绕远）
- HPWL 已经很大时，别再加大约束权重

输出 JSON（不要 markdown）：
{{
  "w_edge": 8.0,
  "w_dispersion": 3.0,
  "w_coverage": 2.0,
  "w_crossings": 1.0,
  "edge_target": 3.0,
  "disp_gap": 1.5,
  "gap_mm": 0.5,
  "note": "一句话说明主要调整理由"
}}"""


def build_context(data, metrics, requirements=""):
    """收集给模型看的信息。"""
    from .pcb_layout import Board

    b = Board(data)
    outline = (data.get("boardOutline") or {}).get("bbox") or [0, 100, 0, 60]
    bw = abs(float(outline[1]) - float(outline[0]))
    bh = abs(float(outline[3]) - float(outline[2]))

    # 元件清单（位号 + 值 + 尺寸）
    rows = []
    for ref in sorted(b.names):
        c = b.comps[ref]
        w, h = b.size[ref][0], b.size[ref][1]
        val = c.get("value") or c.get("name") or ""
        rows.append(f"{ref}({val[:16]}, {w:.1f}x{h:.1f}mm)")

    m = metrics or {}
    e = m.get("edge") or {}
    d = m.get("dispersion") or {}
    c = m.get("coverage") or {}

    return {
        "board_w": bw,
        "board_h": bh,
        "n_comp": len(b.names),
        "components": "、".join(rows[:40]),
        "hpwl": m.get("hpwl", 0),
        "crossings": m.get("crossings", 0),
        "overlap": m.get("overlap", 0),
        "edge_pen": e.get("penalty", 0),
        "edge_bad": "、".join(f"{r}:{v}mm" for r, v in
                             (e.get("violations") or [])[:8]) or "无",
        "disp_pen": d.get("penalty", 0),
        "disp_bad": d.get("pairs_too_close", 0),
        "cov_pen": c.get("penalty", 0),
        "cells": c.get("cells"),
        "requirements": requirements or "（用户没特别要求，按常规工艺来）",
    }


def full_metrics(data):
    """一次性算齐所有指标。"""
    from .pcb_layout import Board
    from . import pcb_rules as R

    b = Board(data)
    pos = {}
    for n in b.names:
        loc = data["components"][n].get("location") or [0, 0]
        pos[n] = (float(loc[0]), float(loc[1]))
    rot = {n: round(float(b.comps[n].get("rotation") or 0) / 90) % 4
           for n in b.names}
    sizes = {n: (b.size[n][0], b.size[n][1]) for n in b.names}

    rules = R.analyze(data, pos, sizes)
    return {
        "hpwl": round(b.hpwl(pos, rot), 1),
        "crossings": b.crossings(pos, rot),
        "overlap": round(b.overlap_penalty(pos, rot), 2),
        "edge": rules["edge"],
        "dispersion": rules["dispersion"],
        "coverage": rules["coverage"],
        "total_rules": rules["total"],
    }


def _parse_json(text):
    t = str(text or "").strip()
    t = re.sub(r"^```\w*\n?", "", t)
    t = re.sub(r"\n?```$", "", t)
    i, j = t.find("{"), t.rfind("}")
    if i >= 0 and j > i:
        try:
            return json.loads(t[i:j + 1])
        except ValueError:
            pass
    return None


DEFAULT_PARAMS = {
    "w_edge": 8.0,
    "w_dispersion": 3.0,
    "w_coverage": 2.0,
    "w_crossings": 1.0,
    "edge_target": 3.0,
    "disp_gap": 1.5,
    "gap_mm": 0.5,
    "note": "默认参数",
}

_LIMITS = {
    "w_edge": (0.0, 20.0),
    "w_dispersion": (0.0, 10.0),
    "w_coverage": (0.0, 10.0),
    "w_crossings": (0.0, 10.0),
    "edge_target": (1.0, 10.0),
    "disp_gap": (0.5, 5.0),
    "gap_mm": (0.3, 3.0),
}


def ask_model(llm, model, data, metrics, requirements="", history=None):
    """让主控模型给一组布局参数。

    llm         LLM 实例（有 .chat 方法）
    model       模型名
    data        布局数据
    metrics     当前指标
    requirements 用户的原话要求
    history     之前试过的参数和结果（用来避免重复犯错）

    返回 dict：参数字典。解析失败时返回默认值。
    """
    ctx = build_context(data, metrics, requirements)
    prompt = _DECIDE_PROMPT.format(**ctx)

    if history:
        lines = ["", "【之前试过的】"]
        for h in history[-3:]:
            lines.append(
                f"  参数 {h.get('params')} → "
                f"贴边 {h.get('edge', 0):.0f}、"
                f"分散 {h.get('dispersion', 0):.0f}、"
                f"铺开 {h.get('coverage', 0):.0f}、"
                f"HPWL {h.get('hpwl', 0):.0f}")
        lines.append("  别再给一样或更差的组合。")
        prompt += "\n".join(lines)

    # **必须 json_mode=True。**
    #
    # 实测（glm-5.3）：
    #   不开 json_mode → text 是空的或只有 1 个 `{`，JSON 全在
    #                   reasoning 里，而且 reasoning 是"思考过程"，
    #                   里面的 JSON 经常不完整
    #   开 json_mode   → text 是完整正确的 JSON
    #
    # max_tokens 给 2000：模型会先写一大段 reasoning（实测 3000~7000
    # 字符），900 的额度经常只够写出开头。
    out = None
    # **重试 2 次**：实测同样的提示词，模型偶尔会把 token 全花在
    # reasoning 上（7000+ 字符）然后 JSON 被截断。重试能稳定拿到结果。
    # max_tokens 给 4000：reasoning 长的模型需要更多额度。
    for attempt in range(2):
        for mt, jm in ((4000, True), (2500, True)):
            try:
                res = llm.chat(
                    [{"role": "user", "content": prompt}],
                    model=model, max_tokens=mt, temperature=0.3,
                    json_mode=jm) or {}
            except Exception:  # noqa: BLE001
                continue
            out = _parse_json(res.get("text"))
            if out is None:
                out = _parse_json(res.get("reasoning"))
            if out:
                break
        if out:
            break

    if not isinstance(out, dict):
        return dict(DEFAULT_PARAMS, note="模型没给出有效参数，用默认值")

    params = {}
    for k, (lo, hi) in _LIMITS.items():
        try:
            v = float(out.get(k, DEFAULT_PARAMS[k]))
        except (TypeError, ValueError):
            v = DEFAULT_PARAMS[k]
        params[k] = max(lo, min(hi, v))
    params["note"] = str(out.get("note") or "")[:120]
    return params


def score_of(metrics):
    """综合评分（越小越好），用来比较不同参数的效果。

    归一化后加权：
      贴边违规    — 该贴边的没贴边是硬伤
      分散不足    — 影响焊接
      铺开不均    — 浪费板面
      HPWL        — 影响走线长度
      交叉        — 影响布线难度
    """
    m = metrics or {}
    e = (m.get("edge") or {}).get("penalty", 0)
    d = (m.get("dispersion") or {}).get("penalty", 0)
    c = (m.get("coverage") or {}).get("penalty", 0)
    hpwl = m.get("hpwl", 0)
    cr = m.get("crossings", 0)
    ov = m.get("overlap", 0)

    return round(
        e * 0.5          # 贴边是硬需求
        + d * 2.0        # 焊接空间重要
        + c * 1.0        # 铺开
        + hpwl * 0.1     # 线长
        + cr * 1.0       # 交叉
        + ov * 50.0,     # 重叠绝对不能有
        2)


def tune(data, llm, model, requirements="", rounds=2,
         iterations=120000, log=None):
    """模型参与的布局调优。

    每轮：算指标 → 问模型要参数 → 按参数跑布局 → 算指标 → 比分数

    返回 (最好的 data, 最好分数, 调优历史)
    """
    from . import pcb_layout as PL
    from . import pcb_cluster as PC
    from . import pcb_analytic as PA
    import copy

    def say(msg):
        if log:
            try:
                log(msg)
            except Exception:  # noqa: BLE001
                pass

    # 准备起点：聚类 + 解析式
    clusters = PC.build_clusters(data)
    base = PC.initial_placement(copy.deepcopy(data), clusters)
    base, _ = PA.analytic_place(base, clusters=clusters)
    base, _ = PL.legalize(base, passes=200)

    best_data = base
    best_metrics = full_metrics(base)
    best_score = score_of(best_metrics)
    say(f"起点：贴边 {best_metrics['edge']['penalty']:.0f}、"
        f"分散 {best_metrics['dispersion']['penalty']:.0f}、"
        f"铺开 {best_metrics['coverage']['penalty']:.0f}、"
        f"HPWL {best_metrics['hpwl']:.0f}")

    history = []
    for r in range(int(rounds)):
        params = ask_model(llm, model, base, best_metrics,
                           requirements, history)
        say(f"第 {r + 1} 轮参数：贴边权重 {params['w_edge']}、"
            f"分散 {params['w_dispersion']}、铺开 {params['w_coverage']}"
            f"（{params.get('note')}）")

        try:
            cand, _ = PL.optimize_layout(
                copy.deepcopy(base), iterations=iterations,
                gap_mm=params["gap_mm"], w_density=0,
                use_clusters=True,
                w_edge=params["w_edge"],
                w_dispersion=params["w_dispersion"],
                w_coverage=params["w_coverage"],
                w_crossings=params["w_crossings"],
                edge_target=params["edge_target"],
                disp_gap=params["disp_gap"])
            cand, _ = PL.legalize(cand, passes=200)
        except Exception as exc:  # noqa: BLE001
            say(f"  这轮失败了：{str(exc)[:80]}")
            continue

        m = full_metrics(cand)
        s = score_of(m)
        history.append({
            "params": {k: params[k] for k in _LIMITS},
            "edge": m["edge"]["penalty"],
            "dispersion": m["dispersion"]["penalty"],
            "coverage": m["coverage"]["penalty"],
            "hpwl": m["hpwl"],
            "score": s,
        })
        say(f"  结果：贴边 {m['edge']['penalty']:.0f}、"
            f"分散 {m['dispersion']['penalty']:.0f}、"
            f"铺开 {m['coverage']['penalty']:.0f}、"
            f"HPWL {m['hpwl']:.0f} → 评分 {s}")

        if s < best_score:
            best_score = s
            best_data = cand
            best_metrics = m
            say(f"  比之前好，采纳")

    return best_data, best_score, history
