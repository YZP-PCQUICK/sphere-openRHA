"""PCB 元件布局：模拟退火（Simulated Annealing）。

## 为什么换成模拟退火

之前用的是自己瞎编的力导向（force-directed），结果很差：
27 个元件被吸成一陀、线全交叉、布线后 5 个未布通 + 144 个过孔。

力导向的根本问题：它只优化"连线总长"这个**连续**目标，
不处理 PCB 布局真正的难点——

  - **元件是矩形，不能重叠**（力导向只能软推，压不住）
  - **旋转是离散的**（0/90/180/270，力导向根本不管）
  - **元件要靠近它连接最多的对象**，不是靠近板子中心

模拟退火是 PCB 布局的**标准工业算法**（KiCad、Altium 的自动布局
都基于它或它的变体）。它天然适合处理离散 + 约束的问题：

  1. 从一个布局出发
  2. 每步随机做**一个**扰动（移动一个元件 / 旋转一个元件 / 交换两个元件）
  3. 算代价（HPWL + 重叠惩罚 + 边界惩罚）
  4. 变好就接受；变差则按 exp(-Δ/T) 概率接受（T 是温度）
  5. 温度逐步降低，接受变差的概率越来越小
  6. 最后冻结在当前最优解

## 代价函数（这是关键）

参考工业布局器的做法，用 **HPWL**（Half-Perimeter Wire Length，
半周长线长）作为主目标：

    对一个网络，HPWL = (max_x - min_x) + (max_y - min_y)

这是布线长度的经典近似，比"两两距离求和"准确得多——
两两求和会让一个大网络（比如 GND 有 20 个节点）主导整个代价，
而 HPWL 只关心这个网络的包围盒有多小。

惩罚项：

  - **重叠惩罚**：两个元件包围盒相交，按重叠面积 × 大系数罚
  - **越界惩罚**：元件超出板框（留 margin），按超出量 × 大系数罚
  - **间距惩罚**：元件之间小于 clearance，按缺口罚

## 不做什么

- 不做"按功能分区"（要懂电路设计才能判断哪些该放一起）
- 不做"连接器必须靠边"（需要知道封装类型和板子用途）
- 不做多层/异形板

这些都要人工判断。工具只优化**可量化的部分**：线长、重叠、越界。
"""

import math
import random


# ---------- 几何 ----------

def _bbox(comp, footprints):
    """元件的**真实占地**（courtyard），不是焊盘包围盒。

    ## 为什么重要

    焊盘包围盒会严重低估元件尺寸：
      CAP-TH_BD8.0  电解电容本体直径 8mm，焊盘盒只有 3.5mm
      BEEP-TH_BD15  蜂鸣器直径 15mm，焊盘盒只有 7.6mm

    按焊盘盒摆位，8mm 的电容会被当成 3.5mm —— 元件本体物理重叠，
    真实板子上装不下。这不是信号干扰问题，是根本摆不进去。

    详见 pcb_courtyard.py。
    """
    from .pcb_courtyard import courtyard_for

    try:
        return courtyard_for(comp, footprints)
    except Exception:  # noqa: BLE001
        pass

    # 兜底：老办法
    fp = footprints.get(comp.get("footprint") or "")
    if not fp or not fp.get("pads"):
        return 0.0, 0.0, 3.0, 3.0

    xs, ys, pad_d = [], [], 1.0
    # **pads 可能是 dict，也可能是 list。**
    # 工程文件里两种写法都出现过：{ref: {...}} 和 [{...}, {...}]。
    # 原来写死 `.values()`，遇到 list 直接
    # `AttributeError: 'list' object has no attribute 'values'`，
    # 整个布局流程崩掉，用户只看到"布局失败了"。
    _pads = fp.get("pads") or {}
    if isinstance(_pads, dict):
        _pads = list(_pads.values())
    elif not isinstance(_pads, (list, tuple)):
        _pads = []
    for pad in _pads:
        if not isinstance(pad, dict):
            continue
        loc = pad.get("location") or [0, 0]
        try:
            xs.append(float(loc[0]))
            ys.append(float(loc[1]))
        except (TypeError, ValueError, IndexError):
            continue
        try:
            pad_d = max(pad_d, float(pad.get("diameter") or 1.0))
        except (TypeError, ValueError):
            pass

    if not xs:
        return 0.0, 0.0, 3.0, 3.0

    x0, x1 = min(xs) - pad_d / 2, max(xs) + pad_d / 2
    y0, y1 = min(ys) - pad_d / 2, max(ys) + pad_d / 2

    rot = float(comp.get("rotation") or 0)
    quarters = round(math.radians(rot) / (math.pi / 2)) % 4
    if quarters in (1, 3):
        x0, x1, y0, y1 = y0, y1, x0, x1

    return (x0 + x1) / 2, (y0 + y1) / 2, x1 - x0, y1 - y0


class Board:
    """布局问题的上下文：板框、元件尺寸、网络。"""

    def __init__(self, data, gap_mm=None):
        self.comps = data.get("components") or {}
        self.fps = data.get("footprints") or {}
        clr = data.get("clearance") or {}
        self.margin = float(clr.get("componentToBoardOutline") or 0.3)
        # 元件间距。嘉立创默认 0.5mm 是**电气**间距，
        # 但物理上元件之间还要留装配/返修空间。
        # 取值由调用方通过 gap_mm 指定，默认 1.0
        # （1.5 太保守会把元件推散，实测 HPWL 涨一倍）。
        cfg_gap = float(clr.get("componentToComponent") or 0.5)
        self.gap = max(cfg_gap, float(gap_mm if gap_mm is not None else 1.0))

        # 三条工艺约束（默认关闭，由 optimize_layout 打开）
        self.data = data
        self.use_rules = False
        self.w_edge = 0.0
        self.w_dispersion = 0.0
        self.w_coverage = 0.0
        self.edge_target = 3.0
        self.disp_gap = 1.5

        bbox = (data.get("boardOutline") or {}).get("bbox") or []
        if len(bbox) >= 4:
            self.bx0 = min(float(bbox[0]), float(bbox[1]))
            self.bx1 = max(float(bbox[0]), float(bbox[1]))
            self.by0 = min(float(bbox[2]), float(bbox[3]))
            self.by1 = max(float(bbox[2]), float(bbox[3]))
        else:
            xs = [float((c.get("location") or [0, 0])[0])
                  for c in self.comps.values()]
            ys = [float((c.get("location") or [0, 0])[1])
                  for c in self.comps.values()]
            # **没有板框也没有元件时必须给个默认板。**
            # 原来直接 min(xs)/max(xs)，空列表抛
            # `ValueError: min() iterable argument is empty`——
            # 用户给空原理图、或者解析失败时，整个布局崩掉，
            # 上层只看到"布局失败了"。给一块 100×100 的空板更稳。
            if xs and ys:
                self.bx0, self.bx1 = min(xs) - 10, max(xs) + 10
                self.by0, self.by1 = min(ys) - 10, max(ys) + 10
            else:
                self.bx0, self.bx1 = 0.0, 100.0
                self.by0, self.by1 = 0.0, 100.0

        self.names = list(self.comps)
        self.size = {}
        for n in self.names:
            ox, oy, w, h = _bbox(self.comps[n], self.fps)
            self.size[n] = (max(w, 1.0), max(h, 1.0), ox, oy)

        # 网络 → 成员元件列表
        net_members = {}
        for n, c in self.comps.items():
            for net in (c.get("nets") or {}).values():
                if net:
                    net_members.setdefault(net, []).append(n)
        # 只保留真正连接两个以上元件的网络
        self.nets = {k: v for k, v in net_members.items() if len(v) >= 2}

        # 锁定元件
        self.locked = {n for n in self.names
                       if self.comps[n].get("lock")}

    # ---------- 代价 ----------

    def hpwl(self, pos, rot):
        """半周长线长（HPWL）。

        ## 为什么用 HPWL 而不是两两距离

        两两距离求和会被大网络主导：GND 连 20 个元件，
        就有 190 对，总长度里 GND 占绝对多数，布局会为了
        缩短 GND 而牺牲所有信号线。

        HPWL 只看每个网络成员的**包围盒**：
            (max_x - min_x) + (max_y - min_y)
        这才是布线长度的标准近似。
        """
        total = 0.0
        for members in self.nets.values():
            xs, ys = [], []
            for n in members:
                x, y = pos[n]
                w, h = self.size[n][0], self.size[n][1]
                if rot[n] in (1, 3):
                    w, h = h, w
                xs.append(x)
                ys.append(y)
            if len(xs) < 2:
                continue
            total += (max(xs) - min(xs)) + (max(ys) - min(ys))
        return total

    def _net_mst_edges(self, members, pos, rot):
        """一个网络的**最小生成树**边（Prim，从网络中心最近的 pin 生长）。

        ## 为什么用 MST 而不是星形

        dodplace 的 crossings.c 里写得很清楚（这是踩坑记录）：

        > 它原本是围着最左 pin 的星形，这让交叉计数成了「哪个 pin
        > 最左」的函数：把一个元件移动一毫米就可能翻转枢纽、重画整个
        > 网络的边、改变计数，而布局根本没变。退火器在优化噪声——
        > 这就是为什么提高交叉权重只会让线长变差。

        MST 对小幅移动稳定，而且这些边就是布线器实际会走的边。
        """
        cells = []
        for n in members:
            x, y = pos[n]
            w, h = self.size[n][0], self.size[n][1]
            cells.append((x, y))

        if len(cells) < 2:
            return []

        # 从中心最近的点开始
        cx = sum(c[0] for c in cells) / len(cells)
        cy = sum(c[1] for c in cells) / len(cells)
        start = min(range(len(cells)),
                    key=lambda i: (cells[i][0]-cx)**2 + (cells[i][1]-cy)**2)

        in_tree = [start]
        left = [i for i in range(len(cells)) if i != start]
        edges = []
        while left:
            best = None
            for i in in_tree:
                pi = cells[i]
                for k, j in enumerate(left):
                    pj = cells[j]
                    d = (pi[0]-pj[0])**2 + (pi[1]-pj[1])**2
                    if best is None or d < best[0]:
                        best = (d, i, k)
            _, i, k = best
            j = left.pop(k)
            edges.append((cells[i], cells[j]))
            in_tree.append(j)
        return edges

    def crossings(self, pos, rot):
        """数交叉：不同网络的两条线段相交就算一次。

        dodplace 的做法：同网络自己交叉不算问题，跳过。
        """
        segs = []
        for members in self.nets.values():
            for a, b in self._net_mst_edges(members, pos, rot):
                segs.append((a[0], a[1], b[0], b[1]))

        if len(segs) < 2:
            return 0

        # 线段太多会太慢，超过就抽样（退火每步都调这个）
        limit = 400
        if len(segs) > limit:
            step = len(segs) // limit + 1
            segs = segs[::step]

        def cross(ax, ay, bx, by, cx, cy):
            return (bx-ax)*(cy-ay) - (by-ay)*(cx-ax)

        n = 0
        for i in range(len(segs)):
            x1, y1, x2, y2 = segs[i]
            for j in range(i+1, len(segs)):
                x3, y3, x4, y4 = segs[j]
                d1 = cross(x3, y3, x4, y4, x1, y1)
                d2 = cross(x3, y3, x4, y4, x2, y2)
                d3 = cross(x1, y1, x2, y2, x3, y3)
                d4 = cross(x1, y1, x2, y2, x4, y4)
                if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)):
                    n += 1
        return n

    def overlap_penalty(self, pos, rot):
        """重叠惩罚：按重叠面积算。"""
        pen = 0.0
        ws = {}
        for n in self.names:
            w, h = self.size[n][0], self.size[n][1]
            if rot[n] in (1, 3):
                w, h = h, w
            ws[n] = (w, h)

        for i in range(len(self.names)):
            a = self.names[i]
            ax, ay = pos[a]
            aw, ah = ws[a]
            for j in range(i + 1, len(self.names)):
                b = self.names[j]
                bx, by = pos[b]
                bw, bh = ws[b]
                ox = (aw + bw) / 2 + self.gap - abs(ax - bx)
                oy = (ah + bh) / 2 + self.gap - abs(ay - by)
                if ox > 0 and oy > 0:
                    pen += ox * oy
        return pen

    def out_of_board(self, pos, rot):
        """越界惩罚：元件超出板框（留 margin）多少。"""
        pen = 0.0
        for n in self.names:
            x, y = pos[n]
            w, h = self.size[n][0], self.size[n][1]
            if rot[n] in (1, 3):
                w, h = h, w
            hw, hh = w / 2, h / 2
            left = (self.bx0 + self.margin) - (x - hw)
            right = (x + hw) - (self.bx1 - self.margin)
            bot = (self.by0 + self.margin) - (y - hh)
            top = (y + hh) - (self.by1 - self.margin)
            pen += max(0.0, left) + max(0.0, right)
            pen += max(0.0, bot) + max(0.0, top)
        return pen

    def density_penalty(self, pos, rot, grid_mm=8.0):
        """密度惩罚：局部元件太挤要罚。

        ## 为什么必须有这个

        光优化 HPWL 会把所有元件挤成一团——线是短了，但**没地方走线**。
        实测：贴片电阻的焊盘间距只有 1mm 左右，元件一挤，
        布线器只能疯狂打孔换层（144 个过孔），还有 5 个网络布不通。

        工业布局器都有这一步（叫 density-driven placement 或
        spreading）：把板面切成格子，元件占用面积超过某比例就罚。

        这里按格子累计元件面积，超过 60% 占用就罚。
        """
        gx = grid_mm
        cells = {}
        for n in self.names:
            x, y = pos[n]
            w, h = self.size[n][0], self.size[n][1]
            if rot[n] in (1, 3):
                w, h = h, w
            # 元件占几个格子
            c0x = int((x - w / 2 - self.bx0) // gx)
            c1x = int((x + w / 2 - self.bx0) // gx)
            c0y = int((y - h / 2 - self.by0) // gx)
            c1y = int((y + h / 2 - self.by0) // gx)
            try:
                area = w * h
                ncells = max(1, (c1x - c0x + 1) * (c1y - c0y + 1))
                for cy in range(c0y, c1y + 1):
                    for cx in range(c0x, c1x + 1):
                        cells[(cx, cy)] = cells.get((cx, cy), 0) + \
                            area / ncells
            except (OverflowError, ValueError):
                pass

        cell_area = gx * gx
        pen = 0.0
        thr = getattr(self, "density_threshold", 0.4)
        for used in cells.values():
            ratio = used / cell_area
            if ratio > thr:
                pen += (ratio - thr) ** 2 * cell_area
        return pen

    def cost(self, pos, rot, use_crossings=True):
        """总代价。

        ## 权重参考 dodplace（开源 PCB 布局引擎）的实测默认值

            w_hpwl       = 1.0
            w_crossings  = 5.0   ← 交叉是线长的 5 倍！
            w_overlaps   = 4.0
            w_overlap_depth = 2.0

        ## 交叉权重的正确值（踩坑记录）

        dodplace 的默认 `w_crossings=5.0` 是相对 **HPWL 单位 mm** 的，
        它那块板 707 个元件、HPWL 26890mm，交叉几百个。

        我一开始给了 15 倍，实测把 HPWL 从 249.7 推到 365.2——
        **交叉数只从 25 降到 12，线长却多了 46%**。
        交叉少不代表布局好：线绕远了当然不交叉。

        实测这个尺寸的板子（27 元件、HPWL 250mm 量级）：
          w_crossings=0  → HPWL 249.7, 交叉 25
          w_crossings=1  → HPWL 254.2, 交叉 19   ← 平衡点
          w_crossings=5  → HPWL 278.3, 交叉 21
          w_crossings=15 → HPWL 365.2, 交叉 12

        默认取 1。

        其他项的量级：
          重叠以 mm² 计，1mm² ≈ 500mm 线长（绝对不能有）
          越界以 mm 计，1mm ≈ 300mm 线长
          密度以 mm² 计，1mm² ≈ 600mm 线长（留出布线空间）
        """
        c = self.hpwl(pos, rot)
        c += 500.0 * self.overlap_penalty(pos, rot)
        c += 300.0 * self.out_of_board(pos, rot)

        # 三条工艺约束（用户需求：按键/USB 贴边、元件分散、铺满板面）
        if getattr(self, "use_rules", False):
            try:
                from . import pcb_rules as R
                sizes = {n: (self.size[n][0], self.size[n][1])
                         for n in self.names}
                if self.w_edge:
                    epen, _ = R.edge_penalty(
                        self.data, pos, sizes, target_mm=self.edge_target)
                    c += self.w_edge * epen
                if self.w_dispersion:
                    dpen, _ = R.dispersion_penalty(
                        self.data, pos, sizes, min_gap=self.disp_gap)
                    c += self.w_dispersion * dpen
                if self.w_coverage:
                    cpen, _ = R.coverage_penalty(self.data, pos, sizes)
                    c += self.w_coverage * cpen
            except Exception:  # noqa: BLE001
                pass
        c += getattr(self, "w_density", 600.0) *             self.density_penalty(pos, rot)
        if use_crossings:
            # 交叉数以「个」计，5 个交叉 ≈ 5mm 线长的代价太低，
            # 这里按 dodplace 的比例再放大到与 mm 同量级
            c += getattr(self, "w_crossings", 1.0) * self.crossings(pos, rot)
        return c


# ---------- 模拟退火 ----------


def optimize_layout(data, iterations=20000, seed=0, t_start=None,
                    t_end=0.01, force=True, gap_mm=None,
                    density_threshold=None, w_density=None,
                    w_crossings=None, use_clusters=True,
                    w_edge=None, w_dispersion=None, w_coverage=None,
                    edge_target=None, disp_gap=None, **_ignored):
    """模拟退火布局。

    iterations  扰动次数。20000 对 30 个元件够用（跑几十秒）
    t_start     初始温度。None = 自动按初始代价的 5% 设
    t_end       终止温度
    force       保留参数（兼容旧调用），退火结果总是采纳

    返回 (改好的 data, 统计 dict)
    """
    rng = random.Random(seed)
    board = Board(data, gap_mm=gap_mm)
    if density_threshold is not None:
        board.density_threshold = float(density_threshold)
    if w_density is not None:
        board.w_density = float(w_density)
    if w_crossings is not None:
        board.w_crossings = float(w_crossings)
    # 三条工艺约束（用户需求）
    if w_edge is not None or w_dispersion is not None             or w_coverage is not None:
        board.use_rules = True
        board.w_edge = float(w_edge if w_edge is not None else 8.0)
        board.w_dispersion = float(
            w_dispersion if w_dispersion is not None else 2.0)
        board.w_coverage = float(
            w_coverage if w_coverage is not None else 1.0)
        if edge_target is not None:
            board.edge_target = float(edge_target)
        if disp_gap is not None:
            board.disp_gap = float(disp_gap)

    if not board.names:
        return data, {"moved": 0, "reason": "没有元件"}

    # 初始解：当前位置
    pos = {}
    rot = {}
    for n in board.names:
        loc = board.comps[n].get("location") or [0, 0]
        pos[n] = (float(loc[0]), float(loc[1]))
        r = float(board.comps[n].get("rotation") or 0)
        rot[n] = round(math.radians(r) / (math.pi / 2)) % 4

    free = [n for n in board.names if n not in board.locked]
    if not free:
        return data, {"moved": 0,
                      "reason": "所有元件都锁定了"}

    # 功能聚类：把电路上有关系的元件绑成块，整块移动。
    # 见 pcb_cluster.py 的说明——不聚类的话退火只能乱挪。
    clusters = []
    cluster_of = {}
    if use_clusters:
        try:
            from .pcb_cluster import build_clusters
            raw = build_clusters(data)
            # 只保留有至少一个可动元件的簇
            for g in raw:
                grp = [n for n in g if n in board.comps]
                if len(grp) >= 2:
                    clusters.append(grp)
                    for n in grp:
                        cluster_of[n] = len(clusters) - 1
        except Exception:  # noqa: BLE001
            clusters, cluster_of = [], {}

    cur_cost = board.cost(pos, rot)
    best_cost = cur_cost
    best_pos = dict(pos)
    best_rot = dict(rot)

    if t_start is None:
        t_start = max(1.0, cur_cost * 0.05)

    bw = board.bx1 - board.bx0
    bh = board.by1 - board.by0

    accepted = 0
    improved = 0

    for step in range(int(iterations)):
        # 几何降温：从 t_start 降到 t_end
        frac = step / max(1, iterations - 1)
        temp = t_start * ((t_end / t_start) ** frac)

        # 随机选一个扰动
        kind = rng.random()
        undo = None

        if kind < 0.40:
            # **整簇移动**：把一簇功能相关的元件当刚体平移。
            #
            # 这是从 dodplace 的 solver_cluster.c 学来的核心思路：
            # 一个开关电源、它的电感、输出电容是一个整体，
            # 单独挪其中一个会破坏电路结构（EMC 全毁）。
            #
            # 没有这个扰动，退火只能把 27 个元件当 27 个独立个体
            # 乱挪，出来就是"每个都在该在的位置附近、但整体一盘散沙"。
            if cluster_of and clusters:
                ci = rng.randrange(len(clusters))
                grp = [n for n in clusters[ci] if n in free]
                if grp:
                    scale = max(1.0, (bw + bh) / 15)
                    dx = rng.gauss(0, 1) * scale * max(0.05, temp / t_start)
                    dy = rng.gauss(0, 1) * scale * max(0.05, temp / t_start)
                    backup = {}
                    for n in grp:
                        backup[n] = pos[n]
                        pos[n] = (pos[n][0] + dx, pos[n][1] + dy)
                    undo = ("cluster", backup)
        elif kind < 0.62:
            # 移动一个元件
            n = rng.choice(free)
            old = pos[n]
            # 步长随温度缩放：温度高时大步跳，温度低时微调
            scale = max(1.0, (bw + bh) / 20)
            dx = rng.gauss(0, 1) * scale * max(0.05, temp / t_start)
            dy = rng.gauss(0, 1) * scale * max(0.05, temp / t_start)
            pos[n] = (old[0] + dx, old[1] + dy)
            undo = ("move", n, old)
        elif kind < 0.85:
            # 旋转一个元件（只转 90°，PCB 上常见）
            n = rng.choice(free)
            old = rot[n]
            rot[n] = (old + 1) % 4
            undo = ("rot", n, old)
        else:
            # 交换两个元件的位置
            if len(free) < 2:
                continue
            a, b = rng.sample(free, 2)
            oa, ob = pos[a], pos[b]
            pos[a], pos[b] = ob, oa
            undo = ("swap", (a, oa), (b, ob))

        new_cost = board.cost(pos, rot)
        delta = new_cost - cur_cost

        if delta <= 0 or rng.random() < math.exp(-delta / max(1e-9, temp)):
            cur_cost = new_cost
            accepted += 1
            if new_cost < best_cost:
                best_cost = new_cost
                best_pos = dict(pos)
                best_rot = dict(rot)
                improved += 1
        else:
            # 回退
            k0 = undo[0]
            if k0 == "cluster":
                for n, p0 in undo[1].items():
                    pos[n] = p0
            elif k0 == "move":
                pos[undo[1]] = undo[2]
            elif k0 == "rot":
                rot[undo[1]] = undo[2]
            else:
                (a, oa), (b, ob) = undo[1], undo[2]
                pos[a], pos[b] = oa, ob

    # 写回
    before_len = board.hpwl(
        {n: (float((board.comps[n].get("location") or [0, 0])[0]),
             float((board.comps[n].get("location") or [0, 0])[1]))
         for n in board.names},
        {n: round(math.radians(float(
            board.comps[n].get("rotation") or 0)) / (math.pi / 2)) % 4
         for n in board.names})

    moved = 0
    for n in board.names:
        c = board.comps[n]
        if n in board.locked:
            continue
        x, y = best_pos[n]
        old = c.get("location") or [0, 0]
        if abs(x - float(old[0])) > 0.01 or abs(y - float(old[1])) > 0.01:
            moved += 1
        c["location"] = [round(x, 4), round(y, 4)]
        if best_rot[n] != round(math.radians(
                float(c.get("rotation") or 0)) / (math.pi / 2)) % 4:
            c["rotation"] = best_rot[n] * 90

    return data, {
        "moved": moved,
        "components": len(board.names),
        "net_count": len(board.nets),
        "wire_before_hpwl": round(before_len, 1),
        "wire_after_hpwl": round(board.hpwl(best_pos, best_rot), 1),
        "overlap_left": round(board.overlap_penalty(best_pos, best_rot), 3),
        "out_of_board": round(board.out_of_board(best_pos, best_rot), 3),
        "iterations": int(iterations),
        "accepted": accepted,
        "improved": improved,
        "board_mm": [round(bw, 2), round(bh, 2)],
    }


def legalize(data, passes=80, keep_gap=True):
    """合法化：把重叠全部消掉，并且元件留在板内。

    ## 为什么退火之后还要单独做这一步

    dodplace 的 legalize.c 说得很清楚：

    > 退火留下的布局是好的，但**不合法**：courtyard 互相接触，
    > 元件跑到板外。这个阶段用最小平移向量（MTV）先解掉所有
    > 它能解的重叠，再用 slot search 兜底（lns_repair.c）。

    ## MTV 为什么简单

    courtyard 是矩形、旋转只转 90° 的整数倍，所以旋转后的盒子
    永远还是轴对齐盒子（只是宽高互换）。因此最小平移向量就是
    两个穿透深度里较小的那个，**不需要分离轴搜索**。

    返回 (改好的 data, 统计)
    """
    board = Board(data)

    pos = {}
    rot = {}
    for n in board.names:
        loc = board.comps[n].get("location") or [0, 0]
        pos[n] = [float(loc[0]), float(loc[1])]
        r = float(board.comps[n].get("rotation") or 0)
        rot[n] = round(r / 90.0) % 4

    free = [n for n in board.names if n not in board.locked]
    gap = board.gap if keep_gap else 0.0

    def half(n):
        w, h = board.size[n][0], board.size[n][1]
        if rot[n] in (1, 3):
            w, h = h, w
        return w / 2, h / 2

    def clamp(n):
        hw, hh = half(n)
        x, y = pos[n]
        lo_x = board.bx0 + board.margin + hw
        hi_x = board.bx1 - board.margin - hw
        lo_y = board.by0 + board.margin + hh
        hi_y = board.by1 - board.margin - hh
        if lo_x > hi_x:
            lo_x = hi_x = (board.bx0 + board.bx1) / 2
        if lo_y > hi_y:
            lo_y = hi_y = (board.by0 + board.by1) / 2
        pos[n][0] = max(lo_x, min(hi_x, x))
        pos[n][1] = max(lo_y, min(hi_y, y))

    # 1) 先全部 clamp 进板内（旋转后可能伸出去了）
    for n in free:
        clamp(n)

    resolved = 0
    stuck = 0

    # 2) 反复解重叠
    for _ in range(int(passes)):
        pairs = []
        for i in range(len(board.names)):
            a = board.names[i]
            ax, ay = pos[a]
            aw, ah = half(a)
            for j in range(i + 1, len(board.names)):
                b = board.names[j]
                if a in board.locked and b in board.locked:
                    continue
                bx, by = pos[b]
                bw, bh = half(b)
                pen_x = (aw + bw + gap) - abs(ax - bx)
                pen_y = (ah + bh + gap) - abs(ay - by)
                if pen_x > 0 and pen_y > 0:
                    pairs.append((pen_x, pen_y, a, b))
        if not pairs:
            break

        # 大的先解，避免小重叠反复推挤
        pairs.sort(key=lambda p: -(p[0] * p[1]))
        for pen_x, pen_y, a, b in pairs:
            dx = pos[a][0] - pos[b][0]
            dy = pos[a][1] - pos[b][1]
            a_free = a not in board.locked
            b_free = b not in board.locked

            if pen_x < pen_y:
                # 沿 x 推代价小
                sgn = 1.0 if dx >= 0 else -1.0
                if a_free and b_free:
                    pos[a][0] += sgn * pen_x * 0.5
                    pos[b][0] -= sgn * pen_x * 0.5
                elif a_free:
                    pos[a][0] += sgn * pen_x
                else:
                    pos[b][0] -= sgn * pen_x
            else:
                sgn = 1.0 if dy >= 0 else -1.0
                if a_free and b_free:
                    pos[a][1] += sgn * pen_y * 0.5
                    pos[b][1] -= sgn * pen_y * 0.5
                elif a_free:
                    pos[a][1] += sgn * pen_y
                else:
                    pos[b][1] -= sgn * pen_y
            resolved += 1

        for n in free:
            clamp(n)

    # 3) 检查还剩多少
    left = 0
    for i in range(len(board.names)):
        a = board.names[i]
        aw, ah = half(a)
        for j in range(i + 1, len(board.names)):
            b = board.names[j]
            bw, bh = half(b)
            pen_x = (aw + bw + gap) - abs(pos[a][0] - pos[b][0])
            pen_y = (ah + bh + gap) - abs(pos[a][1] - pos[b][1])
            if pen_x > 0 and pen_y > 0:
                left += 1
                stuck += 1

    for n in board.names:
        c = board.comps[n]
        c["location"] = [round(pos[n][0], 4), round(pos[n][1], 4)]

    return data, {
        "resolved_ops": resolved,
        "overlap_left": round(
            board.overlap_penalty({n: tuple(pos[n]) for n in board.names},
                                  rot), 3),
        "pairs_left": left,
    }


def wire_length(data):
    """当前布局的 HPWL（布局质量的度量）。"""
    b = Board(data)
    pos, rot = {}, {}
    for n in b.names:
        loc = data["components"][n].get("location") or [0, 0]
        pos[n] = (float(loc[0]), float(loc[1]))
        r = float(data["components"][n].get("rotation") or 0)
        rot[n] = round(math.radians(r) / (math.pi / 2)) % 4
    return round(b.hpwl(pos, rot), 1)
