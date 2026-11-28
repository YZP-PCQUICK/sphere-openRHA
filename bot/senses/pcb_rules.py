"""布局约束：贴着板边、分散开、铺满板面。

## 用户提的三条硬需求

> 按键应该放在边上，USB 接口也应该放在边上，元器件要尽量分散开
> 方便焊接（在大小固定的情况下把板子大小都用上）

这三条是**互相冲突**的：

    - 贴边：按键、连接器要能用手碰到、插线
    - 分散：元件之间留出烙铁和焊锡的空间
    - 铺满：别都挤在中间，板子四周空着浪费

纯算法很难自动权衡。所以这里把每条做成**独立的可配置约束**，
由主控模型（LLM）根据具体板子和用户要求来定参数。

## 约束怎么算

三条都是**软约束**（写成代价项），不是硬性禁止：

  edge_affinity   指定元件到板边的距离应该接近某个值
  dispersion      所有元件两两之间保持最小「焊接间距」
  board_coverage  元件应该分布在整个板面上，不是挤一块

## 为什么用软约束

硬约束（比如"按键必须在板边 5mm 内"）会让退火无解——
元件太多时根本摆不下。软约束让算法在冲突时自己找平衡。

但**权重给足够大**时，软约束的效果约等于硬约束。
"""

import math


# 哪些元件该贴边（按位号前缀 + 名字关键词）
EDGE_KINDS = {
    "SW": "按键要能用手按，必须靠边",
    "KEY": "按键要能用手按，必须靠边",
    "USB": "USB 接口要能插线，必须靠边",
    "J": "连接器要能插线，必须靠边",
    "CN": "连接器要能插线，必须靠边",
    "P": "连接器要能插线，必须靠边",
    "LED": "指示灯要能看见，靠边",
    "H": "安装孔必须在板角",
    "LS": "蜂鸣器要能出声，靠边",
}


def _prefix(designator):
    import re
    m = re.match(r"^([A-Za-z]+)", str(designator or ""))
    return m.group(1).upper() if m else ""


def _is_edge_part(ref, comp=None):
    """这个元件该不该贴边。"""
    pre = _prefix(ref)
    if pre in EDGE_KINDS:
        return True
    # 名字里有特征词也算
    name = str((comp or {}).get("name") or "").upper()
    fp = str((comp or {}).get("footprint") or "").upper()
    for kw in ("USB", "TYPE-C", "CONN", "HDR", "KEY", "BUTTON",
               "BEEP", "BUZZ", "SPEAKER", "LED", "SWITCH"):
        if kw in name or kw in fp:
            return True
    return False


def edge_distance(pos, size, board, center=True):
    """元件到最近板边的距离（用元件边缘算，不是中心）。"""
    x, y = pos
    w, h = size
    hw, hh = w / 2, h / 2
    return min(
        (x - hw) - board["bx0"],
        board["bx1"] - (x + hw),
        (y - hh) - board["by0"],
        board["by1"] - (y + hh),
    )


def _board_of(data):
    bbox = (data.get("boardOutline") or {}).get("bbox") or []
    if len(bbox) < 4:
        return None
    return {
        "bx0": min(float(bbox[0]), float(bbox[1])),
        "bx1": max(float(bbox[0]), float(bbox[1])),
        "by0": min(float(bbox[2]), float(bbox[3])),
        "by1": max(float(bbox[2]), float(bbox[3])),
    }


# ---------- 三条约束的代价 ----------


def edge_penalty(data, pos, size, target_mm=3.0, weight=1.0):
    """贴边约束：该贴边的元件离板边应该接近 target_mm。

    target_mm  想要的边距。0 = 紧贴边，3 = 留一点余量
    weight     权重

    返回 (代价, 违规元件列表)
    """
    board = _board_of(data)
    if not board:
        return 0.0, []

    comps = data.get("components") or {}
    total = 0.0
    bad = []
    for ref, p in pos.items():
        if not _is_edge_part(ref, comps.get(ref)):
            continue
        d = edge_distance(p, size.get(ref, (3, 3)), board)
        # 偏离目标的平方，远离板边就重罚
        excess = d - target_mm
        if excess > 0:
            total += (excess ** 2) * weight
            bad.append((ref, round(d, 1)))
        elif excess < -target_mm:   # 压到板边外
            total += (excess ** 2) * weight * 4
            bad.append((ref, round(d, 1)))
    return total, bad


def dispersion_penalty(data, pos, size, min_gap=1.5, weight=1.0):
    """分散约束：任意两个元件之间至少留 min_gap（方便焊接）。

    和「不重叠」不同：重叠是绝对不能有（硬约束），
    分散是「尽量留出焊接空间」（软约束，权重小一些）。
    """
    refs = [r for r in pos if r in size]
    total = 0.0
    bad = 0
    for i in range(len(refs)):
        a = refs[i]
        ax, ay = pos[a]
        aw, ah = size[a]
        for j in range(i + 1, len(refs)):
            b = refs[j]
            bx, by = pos[b]
            bw, bh = size[b]
            # 边缘间隙（一个方向分开就不算挤）
            gx = abs(ax - bx) - (aw + bw) / 2
            gy = abs(ay - by) - (ah + bh) / 2
            gap = max(gx, gy)
            if gap < min_gap:
                total += ((min_gap - gap) ** 2) * weight
                bad += 1
    return total, bad


def coverage_penalty(data, pos, size, weight=1.0):
    """铺开约束：元件应该分布在整个板面上。

    做法：把板子切成 3x3 格，统计每格的元件面积占比。
    理想情况是各格都有元件；全挤在中间时惩罚最大。

    这和「密度罚」相反——密度罚是防止太挤，这个是防止太空。
    """
    board = _board_of(data)
    if not board or not pos:
        return 0.0, {}

    bw = board["bx1"] - board["bx0"]
    bh = board["by1"] - board["by0"]
    if bw <= 0 or bh <= 0:
        return 0.0, {}

    cells = [[0.0] * 3 for _ in range(3)]
    for ref, p in pos.items():
        w, h = size.get(ref, (3, 3))
        cx = int((p[0] - board["bx0"]) / bw * 3)
        cy = int((p[1] - board["by0"]) / bh * 3)
        cx = max(0, min(2, cx))
        cy = max(0, min(2, cy))
        cells[cy][cx] += w * h

    flat = [v for row in cells for v in row]
    total = sum(flat)
    if total <= 0:
        return 0.0, {}

    # 理想的均匀分布 = 每格 total/9
    ideal = total / 9.0
    pen = sum((v - ideal) ** 2 for v in flat) / max(1e-6, ideal * 9)
    return pen * weight, {
        "cells": [[round(v, 1) for v in row] for row in cells],
        "imbalance": round(pen, 3),
    }


def analyze(data, pos=None, size=None):
    """诊断当前布局违反了几条规则，给 LLM 看的报告。"""
    from .pcb_layout import Board

    board_obj = Board(data)
    if pos is None:
        pos = {}
        for n in board_obj.names:
            loc = data["components"][n].get("location") or [0, 0]
            pos[n] = (float(loc[0]), float(loc[1]))
    if size is None:
        size = {n: (board_obj.size[n][0], board_obj.size[n][1])
                for n in board_obj.names}

    e_pen, e_bad = edge_penalty(data, pos, size)
    d_pen, d_bad = dispersion_penalty(data, pos, size)
    c_pen, c_info = coverage_penalty(data, pos, size)

    return {
        "edge": {"penalty": round(e_pen, 2), "violations": e_bad},
        "dispersion": {"penalty": round(d_pen, 2), "pairs_too_close": d_bad},
        "coverage": {"penalty": round(c_pen, 2), **c_info},
        "total": round(e_pen + d_pen + c_pen, 2),
    }
