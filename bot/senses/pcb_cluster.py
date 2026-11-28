"""PCB 布局的功能聚类（从零画板子的第一步）。

## 为什么需要这一步

参考开源项目 `enzo-tf/dodplace` 的 `solver_cluster.c`，注释写得很清楚：

> 在一块板子上，你永远不会把同一个功能的元件分开摆：一个开关电源、
> 它的电感、它的输出电容**是一个整体**，把它们散到板子各处会毁掉 EMC
> ——不管线长算出来多好。
>
> 三种模式，按可信度递减：
>   decoupling  IC/电容 配对（最强信号）
>   power loop  电感的两个网络接到 IC 引脚和电容
>   oscillator  晶振的两个网络各带一个电容

**没有聚类，退火只能把 27 个元件当 27 个独立个体乱挪**，
结果就是"每个元件都在它该在的地方附近，但整体是一盘散沙"。

## 从零布局的流程

    1. 聚类（本模块）：把功能相关的元件绑成块
    2. 初始摆放：簇按网络关系摆一圈，簇内元件按拓扑摆好
    3. 退火：簇作为**刚体**整体移动/旋转，只在最后阶段才允许簇内微调
    4. 合法化：解重叠

## 三种簇

decoupling  IC 的电源脚附近必须有去耦电容（0.1uF 最常见）
power loop  电感 + 输入/输出电容 + 开关 IC 构成一个环路
oscillator  晶振 + 两个负载电容

这三种是 PCB 设计里**必须贴着放**的组合，散开就是错的。
"""

import math
import re


def _prefix(designator):
    """位号前缀归一。

    ## 不能简单取「开头所有字母」

    实测踩坑：`CY1`、`CY2`（晶振负载电容）会得到前缀 `CY`，
    不在 `caps = {"C"}` 里，于是晶振组永远聚不起来。

    真实位号里同类的变体很多：
        R / RN / RV      电阻 / 排阻 / 电位器
        C / CY / CP / CB 电容 / 晶振负载 / 极性电容 / 旁路
        L / LF / L1      电感
        U / IC / Q       芯片 / 集成电路 / 三极管
        SW / S / BTN     按键 / 开关
        Y / X / XTAL     晶振

    归一规则：按**首字母**分类，只有少数几个需要特殊处理
    （SW/S 都是按键、U/IC 都是芯片）。
    """
    m = re.match(r"^([A-Za-z]+)", str(designator or ""))
    if not m:
        return ""
    up = m.group(1).upper()

    # 特殊组合先判
    if up.startswith("SW"):
        return "SW"
    if up.startswith("IC"):
        return "U"
    if up.startswith("XTAL") or up.startswith("X"):
        return "Y"
    if up.startswith("BTN"):
        return "SW"

    # 其余按首字母
    head = up[0]
    return {
        "R": "R", "C": "C", "L": "L", "D": "D", "U": "U",
        "Y": "Y", "Q": "Q", "K": "K", "S": "SW", "P": "P",
        "J": "J", "CN": "CN", "LS": "LS", "H": "H",
    }.get(head, head)


def _nets_of(comp):
    """元件的网络集合。"""
    return {n for n in (comp.get("nets") or {}).values() if n}


def build_clusters(data, max_cluster=4):
    """把功能相关的元件聚成簇。

    返回 list[list[ref]]，每个簇是一组应该放一起的元件位号。
    单个元件不返回（它自己就是一个"簇"）。

    ## 判定规则（按可信度）

    **decoupling**：电容的一个脚接 GND/VCC，另一个脚接某个 IC
    的网络。这是去耦电容的标准接法。

    **oscillator**：晶振的两个网络各有一个电容、两个电容的另一端
    都接 GND。

    **power loop**：电感的两个网络分别接到一个 IC 和一个电容。

    **同网络小簇**（兜底）：两个元件共享一个只有它们俩的私有网络，
    说明它们是点对点连接的（比如采样电阻、限流电阻）。
    """
    comps = data.get("components") or {}
    if not comps:
        return []

    # 位号映射：组件 key 就是位号（layout JSON 里如此）
    refs = list(comps)

    # 网络 → 元件列表
    net_of = {}
    for r in refs:
        for n in _nets_of(comps[r]):
            net_of.setdefault(n, []).append(r)

    # 位号前缀分类
    by_prefix = {}
    for r in refs:
        by_prefix.setdefault(_prefix(r), []).append(r)

    ics = set(by_prefix.get("U", []) + by_prefix.get("IC", []))
    caps = set(by_prefix.get("C", []))
    inds = set(by_prefix.get("L", []))
    crystals = set(by_prefix.get("Y", []) + by_prefix.get("X", []))

    POWER_NETS = {
        "GND", "VSS", "VCC", "VDD", "VCC3.3", "3V3", "3.3V", "5V",
        "+5V", "+5", "+3.3V", "VCC5", "VBAT", "VBUS",
    }

    clusters = []
    used = set()

    def is_power(net):
        u = str(net or "").upper().replace(" ", "")
        return u in POWER_NETS or u.startswith("VCC") or u.startswith("VDD")

    # ---------- 4. 串联/分压链 ----------
    #
    # 实测这块板有一条很长的电阻分压链：
    #   SW1 -R1- $1N49 -R2- $1N45 -R3- ... -R8- $1N29 -U2
    #
    # **注意 `$1N49` 的成员是 `[R1, R2, SW2]` 三个，不是两两相连。**
    # 所以不能用「私有网络（len==2）」当边——那样一条链会被切成
    # 七段碎片，布局时变成七个独立小簇散落各处，电路结构全毁了。
    #
    # 真正的规律：相邻的两个电阻共享一个网络，且那个网络只连
    # 这两个小件（并联到地的按键 SW2 不算「串联」）。
    small = ("R", "C", "D", "L")
    edges = {}
    for net, members in net_of.items():
        if is_power(net):
            continue
        ms = sorted({m for m in members if _prefix(m) in small})
        if len(ms) == 2:
            a, b = ms
            edges.setdefault(a, []).append(b)
            edges.setdefault(b, []).append(a)

    def walk_chain(start):
        """顺着边把整条链找出来。"""
        chain = [start]
        seen = {start}
        frontier = [start]
        while frontier:
            cur = frontier.pop()
            for nb in edges.get(cur, []):
                if nb in seen:
                    continue
                seen.add(nb)
                chain.append(nb)
                frontier.append(nb)
        return chain

    seen_chain = set()
    for r in sorted(refs):
        if r in used or r in seen_chain or r not in edges:
            continue
        chain = walk_chain(r)
        # 太长的链（>6）在布局上是负担，按 6 个一段切
        for i in range(0, len(chain), 6):
            part = chain[i:i + 6]
            if len(part) >= 2:
                seen_chain.update(part)
                used.update(part)
                clusters.append(part)

    # ---------- 1. decoupling：电容跨在电源和地之间 ----------
    #
    # **去耦电容的两个脚通常都是电源网络**（VCC 和 GND），
    # 没有"非电源网络"能连到 IC —— 我一开始按"要找非电源网络"
    # 判定，结果一个都认不出来。
    #
    # 正确判定：电容一端接 GND/地、另一端接某个电源轨，
    # 且**有 IC 也接在那条电源轨上**。这就是标准的去耦接法。
    GROUND_NETS = {"GND", "VSS", "AGND", "PGND", "DGND", "GNDA"}

    def is_ground(net):
        return str(net or "").upper().replace(" ", "") in GROUND_NETS

    for c in sorted(caps):
        if c in used:
            continue
        c_nets = _nets_of(comps[c])
        if len(c_nets) < 2:
            continue

        gnd_side = [n for n in c_nets if is_ground(n)]
        rail_side = [n for n in c_nets
                     if is_power(n) and not is_ground(n)]
        if not gnd_side or not rail_side:
            continue

        # 这条电源轨上有没有 IC？
        target_ic = None
        for rail in rail_side:
            for m in (net_of.get(rail) or []):
                if m in ics and m != c:
                    target_ic = m
                    break
            if target_ic:
                break
        if not target_ic:
            continue

        group = [c, target_ic]
        used.update(group)
        # 接在同一条轨上的其它去耦电容也并进来
        rail = rail_side[0]
        for c2 in sorted(caps):
            if c2 in used or len(group) >= max_cluster:
                continue
            n2 = _nets_of(comps[c2])
            if rail in n2 and any(is_ground(n) for n in n2):
                group.append(c2)
                used.add(c2)
        clusters.append(group)

    # ---------- 2. oscillator：晶振 + 两个负载电容 ----------
    for y in sorted(crystals):
        if y in used:
            continue
        y_nets = _nets_of(comps[y])
        partners = []
        for net in y_nets:
            for c in net_of.get(net) or []:
                if c in caps and c not in used and c != y \
                        and c not in partners:
                    # 负载电容必须一端接 GND，另一端接晶振——
                    # 否则可能只是碰巧同网络的旁路电容
                    if any(is_ground(n) for n in _nets_of(comps[c])):
                        partners.append(c)
        if len(partners) >= 2:
            group = [y] + partners[:2]
            used.update(group)
            clusters.append(group)

    # ---------- 3. power loop：电感 + 一个 IC + 一个电容 ----------
    for l in sorted(inds):
        if l in used:
            continue
        l_nets = _nets_of(comps[l])
        partner_ic = partner_cap = None
        for net in l_nets:
            for m in net_of.get(net) or []:
                if m in ics and not partner_ic:
                    partner_ic = m
                elif m in caps and not partner_cap:
                    partner_cap = m
        if partner_ic and partner_cap:
            group = [l, partner_ic, partner_cap]
            used.update(group)
            clusters.append(group)

    # ---------- 5. 剩下的一对一（兜底）----------
    for net, members in net_of.items():
        if len(members) != 2:
            continue
        a, b = members
        if a in used or b in used or a == b:
            continue
        if is_power(net):
            continue
        if _prefix(a) in ("R", "C", "D") or _prefix(b) in ("R", "C", "D"):
            used.update([a, b])
            clusters.append([a, b])

    return clusters


def cluster_summary(data, clusters):
    """给簇起个人能看懂的名字。"""
    comps = data.get("components") or {}
    out = []
    for g in clusters:
        kinds = []
        for r in g:
            pre = _prefix(r)
            kinds.append(pre or "?")
        from collections import Counter
        c = Counter(kinds)
        label = " + ".join(f"{v}×{k}" for k, v in c.items())
        out.append({"refs": g, "label": label, "size": len(g)})
    return out


def initial_placement(data, clusters):
    """给从零布局一个起点：簇按网络关系围成一圈，簇内元件排成小网格。

    ## 为什么要专门的初始摆放

    如果所有元件都堆在板子中心让退火自己找，退火要花很多步才能散开，
    而且容易卡在"全部挤在中间"的局部最优——实测就是这样。

    给一个好的起点能让退火直接进入精修阶段。
    """
    comps = data.get("components") or {}
    outline = (data.get("boardOutline") or {}).get("bbox") or []
    if len(outline) < 4:
        return data

    bx0, bx1 = min(float(outline[0]), float(outline[1])), \
        max(float(outline[0]), float(outline[1]))
    by0, by1 = min(float(outline[2]), float(outline[3])), \
        max(float(outline[2]), float(outline[3]))

    # 把簇当成"超级元件"，簇内元件按小网格排
    clustered = set()
    for g in clusters:
        clustered.update(g)

    # 剩下的元件各自成"单元素簇"
    singles = [[r] for r in comps if r not in clustered]
    all_groups = clusters + singles

    # 按簇大小排序，大的先放（平衡）
    all_groups.sort(key=lambda g: -len(g))

    # 蛇形排布 —— 按元件实际尺寸决定网格大小
    #
    # 这里刻意排得**紧凑**：退火从紧凑起点出发比从松散起点出发
    # 收敛快得多。实测起点 HPWL 1118 时，60 秒只能降到 485；
    # 起点紧凑的话能直接进精修阶段。
    from .pcb_courtyard import courtyard_for
    fps = data.get("footprints") or {}

    def comp_size(r):
        w, h = 3.0, 3.0
        try:
            _, _, w, h = courtyard_for(comps[r], fps)
        except Exception:  # noqa: BLE001
            pass
        return max(w, 1.0), max(h, 1.0)

    margin = 3.0
    x = bx0 + margin
    y = by1 - margin
    row_h = 0.0
    gap = 0.8

    for g in all_groups:
        n = len(g)
        cols = max(1, int(math.ceil(math.sqrt(n))))
        # 这个簇的格子尺寸 = 最大元件尺寸 + 间隙
        mw = mh = 3.0
        for r in g:
            w, h = comp_size(r)
            mw = max(mw, w)
            mh = max(mh, h)
        cell_w = mw + gap
        cell_h = mh + gap
        gw = cols * cell_w
        gh = math.ceil(n / cols) * cell_h

        if x + gw > bx1 - margin:
            x = bx0 + margin
            y -= row_h + gap
            row_h = 0.0

        for i in range(n):
            r = g[i]
            if r not in comps:
                continue
            cx = x + (i % cols) * cell_w + cell_w / 2
            cy = y - (i // cols) * cell_h - cell_h / 2
            comps[r]["location"] = [round(cx, 3), round(cy, 3)]

        x += gw + gap * 2
        row_h = max(row_h, gh)

    return data
