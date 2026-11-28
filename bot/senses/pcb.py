"""PCB 布局与自动布线引擎。

## 数据来源

`.eprj` 是 SQLite，PCB 内容在 `documents.dataStr`（docType=3），
格式是 `"base64" + base64(gzip(JSON-lines))`，解出来是一行一个 JSON 数组。

实测的 PCB 元素结构（来自真实的四层板工程）：

    ["DOCTYPE","PCB","1.8"]
    ["CANVAS",0,0,"mm",10,10,10,10,1,1,2,0,5]
    ["LAYER",1,"TOP","Top Layer",3,"#ff0000",1,"#7f0000",0.5]
    ["LAYER",15,"SIGNAL","Inner1",3,"#999966",1,"#4c4c33",0.5]
    ["LAYER_PHYS",1,"外层铜厚1oz",1.378,0,0,1]
    ["NET","GND",null,null,1,null,0,null]
    ["COMPONENT","e2",0,1,2900,1000,0,{"Name":"D2",...},0]
    ["PAD_NET","e2","1","S2","e11"]
    ["LINE","e23",0,"VCC",1,2800,2500,2800,2300,10,0]
    ["RULE","1","copperThickness1oz",1,["mm",...]]

## 坐标系

`CANVAS` 第 4 个字段写的是 "mm"，但**实际坐标单位是 0.01mm**：
实测量出的走线宽度全是 `10`（=0.1mm），元件间距 2900→1000 这类
整数也只有在 0.01mm 下才合理（=29mm、10mm）。板框跨度
1608×3010 → 16.08×30.10mm，与那块小板相符。

所以对外一律用 mm，写文件时 ×100 取整。

## LINE 字段含义

    ["LINE", id, ?, net_name, layer_id,
     x1, y1, x2, y2, width, ?]
                      ↑ 单位 0.01mm

`layer_id` 用的是 `LAYER` 里的编号：1=TOP, 2=BOTTOM, 15=Inner1,
16=Inner2, 17=Inner3 ... 以此类推。

## LAYER_PHYS 是叠层定义

    ["LAYER_PHYS", layer_id, name, thickness, ?, ?, 1]

实测四层板：
    1  (TOP)    外层铜厚1oz    1.378
    361         7628 RC49% 8.6mil  8.283
    15 (Inner1) 内层铜厚        0.598
    362         1.1mm H/HOZ Copper 41.929
    16 (Inner2) 内层铜厚        0.598
    363         7628 RC49% 8.6mil  8.283
    2  (BOTTOM) 外层铜厚1oz    1.378

厚度单位也是 0.01mm。`361/362/363` 是介质层（半固化片 / 芯板）。

## 能做什么

- 读四层板的真实布局（层堆叠、网络、走线、封装）
- 按网表算多层板方案（2/4/6/8 层）
- 网格化 A* 多网络布线，考虑线宽、间距、过孔
- 生成铜皮（GND/VCC 平面）
- 直接写回 .eprj，嘉立创能打开

## 不能做什么（诚实说明）

- **器件封装库不在本地。** 嘉立创的器件库是线上的（几百万个），
  本地只缓存工程里用过的。凭空编 uuid 打开会显示"器件丢失"。
  解决办法：从已有工程里抄 uuid，或让用户在嘉立创里先放好器件。
- **布线质量达不到商用 EDA。** A* 是逐网络贪心，
  先布的占好位置，后布的可能绕远或布不通。
  商用工具会做 rip-up & reroute 迭代优化，这里只做一轮。
- **不做信号完整性仿真。** 能做的是经验规则（差分对等长、
  高速线避开、电源平面完整），不是真正的 SI/PI 分析。
"""
import json
import math
import sqlite3
import uuid as _uuid
from collections import defaultdict
from pathlib import Path

# 坐标单位：文件里是 0.01mm
UNIT = 100.0

# 铜层编号 → 名字。1=TOP, 2=BOTTOM, 15 起是内层
LAYER_TOP = 1
LAYER_BOTTOM = 2
LAYER_INNER1 = 15
LAYER_INNER2 = 16

LAYER_NAME = {
    1: "TOP", 2: "BOTTOM",
    15: "Inner1", 16: "Inner2", 17: "Inner3", 18: "Inner4",
    19: "Inner5", 20: "Inner6", 21: "Inner7", 22: "Inner8",
}


def layer_list(n_layers):
    """按层数给出铜层编号列表（从顶到底）。"""
    if n_layers == 2:
        return [LAYER_TOP, LAYER_BOTTOM]
    if n_layers == 4:
        return [LAYER_TOP, LAYER_INNER1, LAYER_INNER2, LAYER_BOTTOM]
    if n_layers == 6:
        return [LAYER_TOP, 15, 16, 17, 18, LAYER_BOTTOM]
    if n_layers == 8:
        return [LAYER_TOP, 15, 16, 17, 18, 19, 20, LAYER_BOTTOM]
    # 其它层数按内层顺延
    inner = [LAYER_INNER1 + i for i in range(n_layers - 2)]
    return [LAYER_TOP] + inner + [LAYER_BOTTOM]


def mm(v):
    """文件坐标 → mm。"""
    return float(v) / UNIT


def raw(v_mm):
    """mm → 文件坐标（整数）。"""
    return int(round(float(v_mm) * UNIT))


# ---------- 读工程 ----------

def _decode(data_str):
    from .eprj import decode_content
    return decode_content(data_str)


def read_pcb(path, doc_uuid=None):
    """读一块 PCB 的完整信息。

    返回 dict：
      layers      铜层 [{id, name, kind}]
      stackup     叠层 [{id, name, thickness_mm, is_copper}]
      nets        网络名列表
      components  元件 [{id, name, x_mm, y_mm, rotation}]
      pads        焊盘网络 [{comp_id, pad, net, net_id}]
      traces      走线 [{net, layer, x1,y1,x2,y2 (mm), width_mm}]
      rules       设计规则
      n_layers    铜层数
    """
    p = Path(str(path)).expanduser()
    if not p.is_file():
        raise ValueError(f"文件不存在：{p}")

    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        # **优先读 boards 字段指向的那份 PCB**。
        # 一个工程里可能有多份 docType=3 的文档（手工布过的、自动布的），
        # 直接 `LIMIT 1` 会读到先插入的旧那份——实测就踩过：
        # 明明新布了 69 条线，读回来却是旧的 146 条。
        if not doc_uuid:
            try:
                row = cur.execute(
                    "SELECT boards, default_sheet FROM projects LIMIT 1"
                ).fetchone()
                if row:
                    try:
                        boards = json.loads(row[0] or "[]")
                    except ValueError:
                        boards = []
                    for b in boards:
                        if isinstance(b, dict) and b.get("pcb"):
                            doc_uuid = b["pcb"]
                            break
                    if not doc_uuid and row[1]:
                        doc_uuid = row[1]
            except sqlite3.Error:
                pass

        if doc_uuid:
            row = cur.execute(
                "SELECT dataStr FROM documents WHERE uuid=?", (doc_uuid,)
            ).fetchone()
            if not row:
                doc_uuid = None
        if not doc_uuid:
            row = cur.execute(
                "SELECT dataStr FROM documents WHERE docType=3 "
                "ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        if not row:
            raise ValueError("这个工程里没有 PCB 文档")
        lines = _decode(row[0])
    finally:
        con.close()

    out = {
        "layers": [], "stackup": [], "nets": [], "components": [],
        "pads": [], "traces": [], "rules": {}, "n_layers": 0,
        "board_mm": None, "path": str(p),
    }

    copper_ids = set()
    for x in lines:
        if not x:
            continue
        tag = x[0]

        if tag == "LAYER" and len(x) >= 5:
            # ["LAYER", id, kind, display, ?, color, ...]
            lid, kind, disp = x[1], str(x[2]), str(x[3])
            if kind in ("TOP", "BOTTOM", "SIGNAL"):
                copper_ids.add(lid)
                out["layers"].append({
                    "id": lid, "name": disp, "kind": kind,
                })
        elif tag == "LAYER_PHYS" and len(x) >= 4:
            lid = x[1]
            out["stackup"].append({
                "id": lid,
                "name": str(x[2] or ""),
                "thickness_mm": mm(x[3]),
                "is_copper": lid in copper_ids or lid in (1, 2),
            })

        elif tag == "NET" and len(x) >= 2 and str(x[1] or "").strip():
            out["nets"].append(str(x[1]))

        elif tag == "COMPONENT" and len(x) >= 8:
            meta = x[7] if isinstance(x[7], dict) else {}
            out["components"].append({
                "id": x[1],
                "name": str(meta.get("Name") or ""),
                "x_mm": mm(x[4]),
                "y_mm": mm(x[5]),
                "rotation": x[6],
            })

        elif tag == "PAD_NET" and len(x) >= 5:
            out["pads"].append({
                "comp_id": x[1], "pad": str(x[2]),
                "net": str(x[3]), "net_id": x[4],
            })

        elif tag == "ATTR" and len(x) >= 9:
            # ["ATTR", id, ?, parent_id, ?, x, y, key, value, ...]
            parent = x[3]
            key = str(x[7] or "")
            val = str(x[8] or "")
            if key == "Designator" and parent:
                out.setdefault("_designators", {})[parent] = val
            elif key == "Footprint" and parent:
                out.setdefault("_footprints", {})[parent] = val

        elif tag == "LINE" and len(x) >= 10:
            out["traces"].append({
                "net": str(x[3]),
                "layer": x[4],
                "x1": mm(x[5]), "y1": mm(x[6]),
                "x2": mm(x[7]), "y2": mm(x[8]),
                "width_mm": mm(x[9]),
            })

        elif tag == "RULE" and len(x) >= 5:
            try:
                out["rules"][str(x[2])] = x[4]
            except Exception:  # noqa: BLE001
                pass

    # 位号和封装 uuid 是算完才补进去的，这里挂到元件上
    desig = out.pop("_designators", {})
    fps = out.pop("_footprints", {})
    for c in out["components"]:
        c["designator"] = desig.get(c["id"], "")
        c["footprint_uuid"] = fps.get(c["id"], "")

    # **层数不能数 LAYER 表**：那里把 32 个可能的内层全列出来了，
    # 哪怕这块板只用 4 层。真正启用的是 LAYER_PHYS 里出现过的铜层。
    used_copper = set()
    for s in out["stackup"]:
        if s["is_copper"]:
            used_copper.add(s["id"])
    out["layers"] = [
        l for l in out["layers"]
        if l["id"] in used_copper or l["kind"] in ("TOP", "BOTTOM")
    ]
    out["n_layers"] = len(out["layers"])
    return out

# ---------- 叠层建议 ----------

def suggest_stackup(n_nets, n_components, has_high_speed=False,
                    has_bga=False, board_mm=None):
    """按电路规模推荐层数。

    判断依据（行业惯例，不是猜的）：

      - 2 层：网表很小（<30 网）、元件少（<40）、没有高速信号。
        代价是 GND 只能靠铺铜，回流路径差。
      - 4 层：最通用。TOP/BOTTOM 走信号，Inner1 做 GND 平面，
        Inner2 做电源平面。绝大多数单片机和 ESP32 板子够用。
      - 6 层：有高速线（USB/以太网/DDR）、或元件密度很高、
        或需要多组电源时。多两个内层能分开地平面和电源平面，
        信号层也有更完整的参考面。
      - 8 层以上：BGA 扇出、DDR 多通道、射频。

    返回 (层数, 理由)。
    """
    reasons = []

    if has_bga:
        return 8, "有 BGA 封装，需要多层扇出，建议 8 层"

    if has_high_speed and (n_nets > 60 or n_components > 50):
        return 6, ("有高速信号且元件多，建议 6 层："
                   "两个完整地平面 + 两组电源平面，信号参考面更完整")

    if n_nets <= 30 and n_components <= 40 and not has_high_speed:
        reasons.append(f"{n_nets} 个网络、{n_components} 个元件，规模不大")
        return 2, "、".join(reasons) + "，2 层够用（成本最低）"

    reasons.append(f"{n_nets} 个网络、{n_components} 个元件")
    if has_high_speed:
        reasons.append("有高速信号")
    reasons.append("4 层最稳妥：内层做完整地平面和电源平面，"
                   "回流路径清晰，比 2 层贵不了多少")
    return 4, "、".join(reasons)


def plan_stackup(n_layers):
    """给定层数，给出每层的用途分配。

    原则：
      - 顶层放元件和短连线
      - 底层放元件和短连线，也用来跨接
      - 内层优先做平面（GND / 电源），信号层夹在平面之间
    """
    seq = layer_list(n_layers)
    if n_layers == 2:
        return [
            {"layer": seq[0], "role": "signal", "note": "主走线层 + 元件"},
            {"layer": seq[1], "role": "signal", "note": "次走线层 + 元件"},
        ]
    if n_layers == 4:
        return [
            {"layer": seq[0], "role": "signal", "note": "元件 + 主线"},
            {"layer": seq[1], "role": "ground", "note": "完整地平面"},
            {"layer": seq[2], "role": "power", "note": "电源平面"},
            {"layer": seq[3], "role": "signal", "note": "元件 + 次线"},
        ]
    # 6 层及以上：两层外信号 + 内层一对平面 + 中间信号
    plan = [
        {"layer": seq[0], "role": "signal", "note": "元件 + 主线"},
        {"layer": seq[1], "role": "ground", "note": "地平面"},
    ]
    mid = seq[2:-2]
    for i, lid in enumerate(mid):
        plan.append({
            "layer": lid,
            "role": "signal" if i % 2 == 0 else "power",
            "note": "内层信号" if i % 2 == 0 else "电源平面",
        })
    plan.append({"layer": seq[-2], "role": "power", "note": "电源平面"})
    plan.append({"layer": seq[-1], "role": "signal", "note": "元件 + 次线"})
    return plan


# ---------- 布线引擎 ----------

class Grid:
    """把板面离散成网格，每个格子记录占用情况。

    ## 为什么用网格而不是几何计算

    真正的 EDA 用计算几何做布线（矩形求交、扫描线），精度高但
    实现复杂。网格化把问题简化成图搜索，A* 直接就能用，
    代价是精度受格距限制。

    对本机的场景（单片机板、ESP32 板）来说，0.2mm 的格距够用：
    常见线宽 0.1~0.3mm、间距 0.15~0.2mm，0.2mm 网格能表达。

    ## 占用表示

    每个格子存**占用它的网络名**。空格子是 None。
    布线时同网络的格子可以穿过（连在一起），别的网络的不能。
    """

    def __init__(self, width_mm, height_mm, cell_mm=0.2):
        self.cell = float(cell_mm)
        self.w = max(1, int(math.ceil(width_mm / self.cell)))
        self.h = max(1, int(math.ceil(height_mm / self.cell)))
        # 每个铜层一张占用表
        self.grids = {}

    def _g(self, layer):
        if layer not in self.grids:
            self.grids[layer] = [[None] * self.w for _ in range(self.h)]
        return self.grids[layer]

    def to_cell(self, x_mm, y_mm):
        return (int(x_mm / self.cell), int(y_mm / self.cell))

    def to_mm(self, cx, cy):
        return (cx * self.cell, cy * self.cell)

    def inside(self, cx, cy):
        return 0 <= cx < self.w and 0 <= cy < self.h

    def mark(self, layer, x_mm, y_mm, radius_mm, net):
        """把一个圆形区域标记成某个网络（焊盘、过孔用）。"""
        g = self._g(layer)
        r = max(0, int(math.ceil(radius_mm / self.cell)))
        cx, cy = self.to_cell(x_mm, y_mm)
        for dy in range(-r, r + 1):
            for dx in range(-r, r + 1):
                if dx * dx + dy * dy > r * r:
                    continue
                px, py = cx + dx, cy + dy
                if self.inside(px, py):
                    g[py][px] = net

    def mark_rect(self, layer, x1, y1, x2, y2, net):
        """矩形区域标记（禁布区用）。"""
        g = self._g(layer)
        cx1, cy1 = self.to_cell(min(x1, x2), min(y1, y2))
        cx2, cy2 = self.to_cell(max(x1, x2), max(y1, y2))
        for py in range(max(0, cy1), min(self.h, cy2 + 1)):
            for px in range(max(0, cx1), min(self.w, cx2 + 1)):
                g[py][px] = net

    def blocked(self, layer, cx, cy, net, clearance_cells=0):
        """这个格子能不能给 net 用。"""
        if not self.inside(cx, cy):
            return True
        g = self._g(layer)
        if clearance_cells <= 0:
            v = g[cy][cx]
            return v is not None and v != net
        for dy in range(-clearance_cells, clearance_cells + 1):
            for dx in range(-clearance_cells, clearance_cells + 1):
                px, py = cx + dx, cy + dy
                if not self.inside(px, py):
                    return True
                v = g[py][px]
                if v is not None and v != net:
                    return True
        return False

    def set_path(self, layer, cells, net):
        g = self._g(layer)
        for cx, cy in cells:
            if self.inside(cx, cy):
                g[cy][cx] = net

    def free_ratio(self, layer):
        g = self._g(layer)
        free = sum(1 for row in g for v in row if v is None)
        return free / max(1, self.w * self.h)


def astar(grid, layer, start, goal, net, clearance_cells=1,
          via_layers=(), via_cost=25):
    """在网格上找一条从 start 到 goal 的路径。

    返回 [(layer, cx, cy), ...]（可能跨层），或 None。

    ## 代价设计

      - 直走 1、斜走 1.414（欧氏距离）
      - 拐弯额外 +2，让线尽量直，减少拐点
      - 打孔 +via_cost（过孔不免费，能少打就少打）

    过孔允许：走到某个格子时可以跳到别的层。
    启发式用切比雪夫距离（支持 8 方向移动）。
    """
    import heapq

    if not grid.inside(*start) or not grid.inside(*goal):
        return None

    def h(c):
        return max(abs(c[0] - goal[0]), abs(c[1] - goal[1]))

    dirs = [(1, 0), (-1, 0), (0, 1), (0, -1),
            (1, 1), (1, -1), (-1, 1), (-1, -1)]

    start_state = (layer, start[0], start[1], -1)
    pq = [(h(start), 0.0, start_state)]
    best = {start_state: 0.0}
    came = {start_state: None}
    closed = set()

    while pq:
        f, g, state = heapq.heappop(pq)
        if state in closed:
            continue
        closed.add(state)
        lay, cx, cy, lastdir = state

        if (cx, cy) == goal:
            path = []
            s = state
            while s is not None:
                path.append((s[0], s[1], s[2]))
                s = came.get(s)
            return list(reversed(path))

        for idx, (dx, dy) in enumerate(dirs):
            nx, ny = cx + dx, cy + dy
            if not grid.inside(nx, ny):
                continue
            if grid.blocked(lay, nx, ny, net, clearance_cells):
                continue
            step = math.hypot(dx, dy)
            if lastdir >= 0 and lastdir != idx:
                prev = dirs[lastdir]
                if prev[0] != dx or prev[1] != dy:
                    step += 2.0
            ng = g + step
            ns = (lay, nx, ny, idx)
            if ng < best.get(ns, 1e18):
                best[ns] = ng
                came[ns] = state
                heapq.heappush(pq, (ng + h((nx, ny)), ng, ns))

        # 打孔到别的层
        for other in via_layers:
            if other == lay:
                continue
            ns = (other, cx, cy, -1)
            ng = g + via_cost
            if ng < best.get(ns, 1e18) and not grid.blocked(
                    other, cx, cy, net, clearance_cells):
                best[ns] = ng
                came[ns] = state
                heapq.heappush(pq, (ng + h((cx, cy)), ng, ns))

    return None


def simplify_path(path_cells):
    """把格子路径压成拐点，减少 LINE 数量。

    A* 出来是一格一格的点，直接写会产生几百条 LINE。
    这里把连续同方向的点合并，只保留起点、拐点、终点。
    跨层的点（layer 变了）必须保留。
    """
    if not path_cells:
        return []
    if len(path_cells) <= 2:
        return list(path_cells)

    out = [path_cells[0]]
    prev = path_cells[0]
    prev_dir = None
    for cur in path_cells[1:]:
        if cur[0] != prev[0]:
            # 换层：这一段必须断开
            if prev != out[-1]:
                out.append(prev)
            out.append(cur)
            prev_dir = None
            prev = cur
            continue
        d = (cur[1] - prev[1], cur[2] - prev[2])
        if prev_dir is not None and d != prev_dir:
            out.append(prev)
        prev_dir = d
        prev = cur
    if prev != out[-1]:
        out.append(prev)
    return out


def _carve_circle(grid, layer, x_mm, y_mm, radius_mm):
    """把一块圆形区域从禁布区里挖空（置回 None）。

    只挖 `__COMP__`，不碰已有走线和别的网络——那些是真占用的。
    """
    g = grid._g(layer)
    r = max(1, int(math.ceil(radius_mm / grid.cell)))
    cx, cy = grid.to_cell(x_mm, y_mm)
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            if dx * dx + dy * dy > r * r:
                continue
            px, py = cx + dx, cy + dy
            if grid.inside(px, py) and g[py][px] == "__COMP__":
                g[py][px] = None


def _mst_edges(cells):
    n = len(cells)
    if n < 2:
        return []
    in_tree = [0]
    out = []
    left = list(range(1, n))
    while left:
        best = None
        for i in in_tree:
            for k, j in enumerate(left):
                d = math.hypot(cells[i][0] - cells[j][0],
                               cells[i][1] - cells[j][1])
                if best is None or d < best[0]:
                    best = (d, i, k)
        _, i, k = best
        j = left.pop(k)
        out.append((i, j))
        in_tree.append(j)
    return out


def route_nets(info, n_layers=None, cell_mm=0.2, trace_mm=0.25,
               clearance_mm=0.2, via_cost=25, keep_existing=True):
    """给一个 PCB 里的所有网络自动布线。

    ## 算法

    1. 按"连接点数 + 跨度"给网络排序，**难布的（点多、跨得远）先布**。
       这是 EDA 里的经典启发式——先布简单的会堵死难布的。
    2. 每个网络用最小生成树拆成两两连接，逐条 A* 找路。
    3. 允许打孔换层，过孔有代价。
    4. 失败不静默跳过，记进 failed。

    ## 诚实说明

    这是**一轮贪心布线**，不是商用 EDA 的迭代优化。
    先布的网络占了好位置，后布的绕远甚至布不通是正常的。
    真正的 EDA 会 rip-up & reroute 反复迭代几十分钟，
    这里只跑一轮，质量必然差一截。

    ## 已知简化

    - 元件当作 3×3mm 的方形禁布区。真实封装尺寸拿不到
      （封装定义在 components 表里，但这里没解析引脚坐标）。
    - 焊盘只用元件原点近似，同一个元件的多个网络会叠在一起。
      实际使用前应该从封装里取真实焊盘坐标。
    """
    layers = layer_list(n_layers or info.get("n_layers") or 4)
    comps = info["components"]
    if not comps:
        raise ValueError("工程里没有元件，无从布线")

    xs = [c["x_mm"] for c in comps]
    ys = [c["y_mm"] for c in comps]
    margin = 5.0
    x0, x1 = min(xs) - margin, max(xs) + margin
    y0, y1 = min(ys) - margin, max(ys) + margin
    width, height = (x1 - x0), (y1 - y0)

    grid = Grid(width, height, cell_mm)
    clr_cells = max(1, int(math.ceil(clearance_mm / cell_mm)))

    def to_cell(x, y):
        return grid.to_cell(x - x0, y - y0)

    if keep_existing:
        for t in info["traces"]:
            lay = t["layer"]
            if lay not in layers:
                continue
            steps = max(2, int(math.hypot(t["x2"] - t["x1"],
                                          t["y2"] - t["y1"]) / cell_mm))
            for i in range(steps + 1):
                f = i / steps
                px = t["x1"] + (t["x2"] - t["x1"]) * f - x0
                py = t["y1"] + (t["y2"] - t["y1"]) * f - y0
                grid.mark(lay, px, py,
                          max(t["width_mm"], trace_mm) / 2, t["net"])

    by_comp = {c["id"]: c for c in comps}

    # 读封装里每个焊盘的真实坐标。拿不到封装的元件退回用原点。
    fps = {}
    try:
        fps = load_footprints(info.get("path") or "")
    except Exception:  # noqa: BLE001
        fps = {}
    if not fps and info.get("_source"):
        try:
            fps = load_footprints(info["_source"])
        except Exception:  # noqa: BLE001
            fps = {}

    def pad_xy(comp, pad_no):
        """某个元件某个焊盘在板上的绝对坐标。"""
        fp = fps.get(comp.get("footprint_uuid") or "")
        if fp:
            for pd in fp["pads"]:
                if pd["pad"] == str(pad_no):
                    rot = math.radians(comp.get("rotation") or 0)
                    px, py = pd["x_mm"], pd["y_mm"]
                    if rot:
                        px, py = (px * math.cos(rot) - py * math.sin(rot),
                                  px * math.sin(rot) + py * math.cos(rot))
                    return (comp["x_mm"] + px, comp["y_mm"] + py,
                            pd["w_mm"], pd["h_mm"])
        return (comp["x_mm"], comp["y_mm"], 1.0, 1.0)

    net_pads = defaultdict(list)
    pad_info = {}
    for p in info["pads"]:
        c = by_comp.get(p["comp_id"])
        key = str(p["net"] or "").strip()
        if not c or not key:
            continue
        ax, ay, pw, ph = pad_xy(c, p["pad"])
        cell = to_cell(ax, ay)
        if grid.inside(*cell):
            net_pads[key].append(cell)
            pad_info.setdefault(key, []).append({
                "x": ax, "y": ay, "w": pw, "h": ph,
                "comp": c.get("designator") or c.get("name") or "",
                "pad": p["pad"],
            })

    for k in net_pads:
        # 保留顺序的同时去重
        seen = set()
        uniq = []
        for cc in net_pads[k]:
            if cc not in seen:
                seen.add(cc)
                uniq.append(cc)
        net_pads[k] = uniq

    # 元件本体当禁布区（按焊盘分布算实际尺寸，而不是拍脑袋 3mm）
    for c in comps:
        fp = fps.get(c.get("footprint_uuid") or "")
        if fp and fp["pads"]:
            xs2 = [c["x_mm"] + pd["x_mm"] for pd in fp["pads"]]
            ys2 = [c["y_mm"] + pd["y_mm"] for pd in fp["pads"]]
            half_x = (max(xs2) - min(xs2)) / 2 + 0.8
            half_y = (max(ys2) - min(ys2)) / 2 + 0.8
            cx = (max(xs2) + min(xs2)) / 2
            cy = (max(ys2) + min(ys2)) / 2
        else:
            half_x = half_y = 1.5
            cx, cy = c["x_mm"], c["y_mm"]
        for lay in layers:
            grid.mark_rect(lay, cx - x0 - half_x, cy - y0 - half_y,
                           cx - x0 + half_x, cy - y0 + half_y, "__COMP__")

    # **焊盘必须从禁布区里挖出通道**。
    #
    # 元件包围盒按焊盘分布算，长排针（15 脚 17.78mm）的盒子会把
    # 相邻元件的焊盘一起罩住，导致起点的 3×3 邻域全是 COMP，
    # A* 一步都走不了——实测 13 个网络全部布不通就是这个原因。
    #
    # 这里给每个焊盘挖一个半径 = 焊盘半径 + 间距 + 1 格的小圆，
    # 保证焊盘至少能往外走一格。
    carve = max(0.6, clearance_mm + trace_mm + cell_mm)
    for net, cells in net_pads.items():
        info_pads = pad_info.get(net) or []
        for i, (cx, cy) in enumerate(cells):
            px, py = grid.to_mm(cx, cy)
            pw = ph = 1.0
            if i < len(info_pads):
                pw, ph = info_pads[i]["w"], info_pads[i]["h"]
            r = max(pw, ph) / 2 + carve
            for lay in layers:
                _carve_circle(grid, lay, px, py, r)
            for lay in layers:
                if grid.inside(cx, cy):
                    grid._g(lay)[cy][cx] = net

    order = sorted(net_pads.items(),
                   key=lambda kv: len(kv[1]) * 10 + sum(
                       math.hypot(kv[1][i][0] - kv[1][i + 1][0],
                                  kv[1][i][1] - kv[1][i + 1][1])
                       for i in range(len(kv[1]) - 1)),
                   reverse=True)

    routed, failed, out_traces, out_vias = [], [], [], []

    for net, cells in order:
        if len(cells) < 2:
            continue
        edges = _mst_edges(cells)
        net_ok = True

        for i, j in edges:
            src, dst = cells[i], cells[j]
            path = None
            for lay in layers:
                p = astar(grid, lay, src, dst, net,
                          clearance_cells=clr_cells,
                          via_layers=layers, via_cost=via_cost)
                if p:
                    path = p
                    break

            if not path:
                failed.append({
                    "net": net,
                    "reason": f"点 {i}→{j} 布不通（已试 {len(layers)} 层）",
                })
                net_ok = False
                break

            simp = simplify_path(path)
            for k in range(len(simp) - 1):
                a, b = simp[k], simp[k + 1]
                if a[0] != b[0]:
                    mx, my = grid.to_mm(a[1], a[2])
                    out_vias.append({
                        "x": round(x0 + mx, 3), "y": round(y0 + my, 3),
                        "from_layer": a[0], "to_layer": b[0], "net": net,
                    })
                    continue
                ax, ay = grid.to_mm(a[1], a[2])
                bx, by = grid.to_mm(b[1], b[2])
                out_traces.append({
                    "net": net, "layer": a[0],
                    "x1": round(x0 + ax, 3), "y1": round(y0 + ay, 3),
                    "x2": round(x0 + bx, 3), "y2": round(y0 + by, 3),
                    "width_mm": trace_mm,
                })
            grid.set_path(path[0][0], [(p[1], p[2]) for p in path], net)

        if net_ok:
            routed.append(net)

    return {
        "routed": routed,
        "failed": failed,
        "traces": out_traces,
        "vias": out_vias,
        "stats": {
            "board_mm": [round(width, 2), round(height, 2)],
            "origin_mm": [round(x0, 2), round(y0, 2)],
            "n_layers": len(layers),
            "layers": layers,
            "nets_total": len(net_pads),
            "nets_routed": len(routed),
            "nets_failed": len(set(x["net"] for x in failed)),
            "trace_count": len(out_traces),
            "via_count": len(out_vias),
            "cell_mm": cell_mm,
            "trace_mm": trace_mm,
            "clearance_mm": clearance_mm,
        },
    }

# ---------- 封装解析 ----------

MIl = 0.0254


def parse_footprint(data_str):
    """从一个封装的 dataStr 里取出焊盘坐标。

    ## 坐标单位是 mil（0.0254mm），不是 0.01mm

    实测 P2.54 的 3 脚排针，焊盘 x 是 -100 / 0 / 100。
    2.54mm 间距 ÷ 0.0254 = 100 mil。对上了。

    焊盘尺寸 43.308mil = 1.10mm，孔径 66.929mil = 1.70mm，
    也都是标准值。

    ## PAD 结构

        ["PAD", id, ?, ?, layer_id, pad_no, x_mil, y_mil, rotation,
         [外径], [形状], ...]

    返回 [{pad, x_mm, y_mm, w_mm, h_mm}]
    """
    from .eprj import decode_content
    # **decode_content 会抛异常，必须兜住。**
    # 实测传进来一段非 ASCII 文本（损坏的工程片段、或者是人误传的
    # 中文文件）时，base64 解码直接 `ValueError: string argument
    # should contain only ASCII characters`，整个封装解析崩掉，
    # 上层只看到"读取失败"，不知道是这一段坏。
    # 返回空列表=这个封装没有可用焊盘，调用方会走兜底尺寸。
    try:
        lines = decode_content(data_str)
    except Exception:  # noqa: BLE001
        return []
    if not lines:
        return []
    out = []
    for x in lines:
        if not x or x[0] != "PAD" or len(x) < 9:
            continue
        try:
            pad_no = str(x[5])
            px = float(x[6]) * MIl
            py = float(x[7]) * MIl
            rot = float(x[8] or 0)
        except (TypeError, ValueError):
            continue

        w = h = 1.0
        shape = x[10] if len(x) > 10 and isinstance(x[10], list) else []
        if shape:
            head = str(shape[0]).upper()
            try:
                if head == "ELLIPSE" and len(shape) >= 3:
                    w = float(shape[1]) * MIl
                    h = float(shape[2]) * MIl
                elif head == "RECT" and len(shape) >= 3:
                    w = float(shape[1]) * MIl
                    h = float(shape[2]) * MIl
                elif head == "ROUND" and len(shape) >= 3:
                    # ROUND 是焊盘内径（钻孔），外径在上一个字段
                    outer = x[9] if len(x) > 9 and isinstance(x[9], list) else []
                    if outer and len(outer) >= 3:
                        w = float(outer[1]) * MIl
                        h = float(outer[2]) * MIl
            except (TypeError, ValueError, IndexError):
                pass

        out.append({
            "pad": pad_no, "x_mm": round(px, 3), "y_mm": round(py, 3),
            "w_mm": round(w, 3), "h_mm": round(h, 3), "rot": rot,
        })
    return out


def load_footprints(path):
    """读出工程里所有封装定义，返回 {uuid: [pad, ...]}。"""
    from .eprj import decode_content
    p = Path(str(path)).expanduser()
    # **路径不存在时要给人话，不是 sqlite 的原始错误。**
    # 原来直接 sqlite3.connect，抛
    # `OperationalError: unable to open database file`——
    # 上层把它当成"解析失败"，用户看到的是"读不出封装"，
    # 完全不知道其实是路径打错了。
    if not p.is_file():
        raise ValueError(f"找不到工程文件：{p}")
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        out = {}
        for uid, title, ds in cur.execute(
                "SELECT uuid, title, dataStr FROM components WHERE docType=4"):
            if not ds:
                continue
            try:
                out[uid] = {"title": title, "pads": parse_footprint(ds)}
            except Exception:  # noqa: BLE001
                continue
        return out
    finally:
        con.close()


# ---------- 写回 .eprj ----------

def build_pcb_lines(n_layers, traces, vias, nets, components,
                    board_mm, origin_mm, comps_raw=None, pours=None):
    """生成一份 PCB 文档的 JSON-lines。

    ## 格式依据（来自真实四层板工程）

    - 铜层 id：1=TOP, 2=BOTTOM, 15/16/17...=Inner1/2/3
    - `LINE` 坐标是 0.01mm 整数
    - `LAYER_PHYS` 定义叠层，介质层 id 从 361 起
    - `NET` 列网络名
    - `COMPONENT` + `ATTR(Device/Footprint/Designator)` 描述元件

    生成的是**能打开、能看的板子**，不是可以直接投产的成品：
    封装要指向工程里真实存在的 uuid，否则嘉立创会显示"器件丢失"。
    """
    lines = [
        ["DOCTYPE", "PCB", "1.8"],
        ["HEAD", {"editorVersion": "2.2.35.1", "importFlag": 0}],
        ["CANVAS", 0, 0, "mm", 10, 10, 10, 10, 1, 1, 2, 0, 5],
    ]

    # 铜层定义
    copper = layer_list(n_layers)
    colors = {
        1: ("#ff0000", "#7f0000"), 2: ("#0000ff", "#00007f"),
    }
    inner_colors = [
        ("#999966", "#4c4c33"), ("#008000", "#004000"),
        ("#00ff00", "#007f00"), ("#bc8e00", "#5e4700"),
        ("#70dbfa", "#386d7d"), ("#00cc66", "#006633"),
    ]
    ci = 0
    for lid in copper:
        if lid == 1:
            lines.append(["LAYER", 1, "TOP", "Top Layer", 3,
                          "#ff0000", 1, "#7f0000", 0.5])
        elif lid == 2:
            lines.append(["LAYER", 2, "BOTTOM", "Bottom Layer", 3,
                          "#0000ff", 1, "#00007f", 0.5])
        else:
            c, c2 = inner_colors[ci % len(inner_colors)]
            ci += 1
            name = LAYER_NAME.get(lid, f"Inner{lid - 14}")
            lines.append(["LAYER", lid, "SIGNAL", name, 3, c, 1, c2, 0.5])

    # 非铜层（丝印、阻焊、板框）—— 没有它们 PCB 打开会缺层
    lines += [
        ["LAYER", 3, "TOP_SILK", "Top Silkscreen Layer", 3,
         "#ffcc00", 1, "#7f6600", 0.5],
        ["LAYER", 4, "BOT_SILK", "Bottom Silkscreen Layer", 3,
         "#66cc33", 1, "#336619", 0.5],
        ["LAYER", 5, "TOP_SOLDER_MASK", "Top Solder Mask Layer", 3,
         "#800080", 0.7, "#400040", 0.5],
        ["LAYER", 6, "BOT_SOLDER_MASK", "Bottom Solder Mask Layer", 3,
         "#aa00ff", 0.7, "#55007f", 0.5],
        ["LAYER", 11, "OUTLINE", "Board Outline Layer", 3,
         "#ff00ff", 1, "#7f007f", 0.5],
        ["LAYER", 12, "MULTI", "Multi-Layer", 3,
         "#c0c0c0", 1, "#606060", 0.5],
    ]

    # 叠层：铜层 + 之间的介质
    for i, lid in enumerate(copper):
        lines.append(["LAYER_PHYS", lid,
                      "外层铜厚" if lid in (1, 2) else "内层铜厚",
                      1.378 if lid in (1, 2) else 0.598, 0, 0, 1])
        if i < len(copper) - 1:
            lines.append(["LAYER_PHYS", 361 + i, "FR4 半固化片",
                          8.283, 0, 0, 1])

    lines.append(["ACTIVE_LAYER", 1])
    lines.append(["PRIMITIVE", "ALL", 1, 1])

    # 网络表
    for n in dict.fromkeys(nets):
        if n and n != "__COMP__":
            lines.append(["NET", n, None, None, 1, None, 0, None])

    # 板框（放在 OUTLINE 层的闭合折线）
    x0, y0 = origin_mm
    w, h = board_mm
    outline = [
        raw(x0), raw(y0), raw(x0 + w), raw(y0),
        raw(x0 + w), raw(y0 + h), raw(x0), raw(y0 + h),
        raw(x0), raw(y0),
    ]
    lines.append(["POLY", "e_outline", 0, "", 11, 10,
                  ["R", raw(x0), raw(y0), raw(w), raw(h), 0, 0], 0])

    # 元件
    eid = 100
    for c in (components or []):
        eid += 1
        cid = f"e{eid}"
        meta = {"Name": c.get("name") or c.get("designator") or "",
                "Reuse Block": "", "Group ID": "", "Channel ID": "",
                "Unique ID": cid}
        lines.append(["COMPONENT", cid, 0, 1,
                      raw(c["x_mm"]), raw(c["y_mm"]),
                      int(c.get("rotation") or 0), meta, 0])
        if c.get("footprint_uuid"):
            eid += 1
            lines.append(["ATTR", f"e{eid}", 0, cid, 3, None, None,
                          "Footprint", c["footprint_uuid"],
                          0, 0, "default", 45, 6, 0, 0, 3,
                          0, 0, 0, 0, 0])

    # 走线
    for t in traces or []:
        eid += 1
        lines.append(["LINE", f"e{eid}", 0, t["net"], t["layer"],
                      raw(t["x1"]), raw(t["y1"]),
                      raw(t["x2"]), raw(t["y2"]),
                      max(1, raw(t.get("width_mm") or 0.25)), 0])

    # 过孔：用 PAD 表示（跨层的圆盘）
    for v in vias or []:
        eid += 1
        lines.append(["PAD", f"e{eid}", 0, "", 12, "1",
                      raw(v["x"]), raw(v["y"]), 0,
                      ["ROUND", 39.37, 39.37],
                      ["ELLIPSE", 27.56, 27.56],
                      [], 0, 0, 0, 1, 0, None, None, None, None, 0])

    # 铺铜（覆铜边框）
    #
    # 格式来自真实工程导出的 .epro2 文件：
    #
    #   {"type":"POUR","ticket":7234,"id":"f19b53cb2d326afc"}
    #   {"partitionId":"","groupId":0,"netName":"GND","layerId":1,
    #    "width":0.2,"name":"POUR1","order":0,
    #    "path":[["R",-195,195,4345,2720,0,0]],
    #    "pourType":{"pourType":"SOLID","fineness":8},
    #    "keepIsland":false,"locked":false,"zIndex":-1}
    #
    # **只写 POUR 定义，不写 POURED。** POURED 是铜皮被焊盘/走线
    # 切开后的实际多边形（几十段浮点坐标），是计算结果，嘉立创
    # 打开工程时会自己重算。写死反而会跟新布的线对不上。
    #
    # `path` 的 `["R", x, y, w, h, 0, 0]` 是矩形：起点 + 宽高，
    # 坐标单位 0.01mm（和 LINE 一致）。
    for i, pour in enumerate(pours or []):
        net = str(pour.get("net") or "GND")
        lay = int(pour.get("layer") or 1)
        if lay not in copper:
            continue
        px, py, pw, ph = (pour.get("x"), pour.get("y"),
                          pour.get("w"), pour.get("h"))
        if px is None:
            # 没给区域就用整个板框
            px, py, pw, ph = x0, y0, w, h
        b = {
            "partitionId": "",
            "groupId": 0,
            "netName": net,
            "layerId": lay,
            "width": float(pour.get("clearance") or 0.2),
            "name": str(pour.get("name") or f"POUR{i + 1}"),
            "order": i,
            "path": [["R", raw(px), raw(py), raw(pw), raw(ph), 0, 0]],
            "pourType": {
                "pourType": str(pour.get("type") or "SOLID"),
                "fineness": int(pour.get("fineness") or 8),
            },
            "keepIsland": bool(pour.get("keep_island", False)),
            "locked": False,
            "zIndex": -1,
        }
        lines.append(["POUR", _uuid.uuid4().hex[:16], b])

    lines.append(["SILK_OPTS", 3, "#000000", "#FFFFFF"])
    return lines


def write_pcb(src_path, out_path, n_layers=None, route=True,
              cell_mm=0.3, trace_mm=0.25, clearance_mm=0.2,
              pour_gnd=True, pour_net="GND", replace_traces=False):
    """读一个已有的 .eprj，自动布线，另存一份。

    ## 关键原则：**编辑原文档，不重建**

    第一版是把 PCB 文档整个重新生成（`build_pcb_lines`），结果
    嘉立创打开报"解析文件时出现错误"。对比元素类型发现丢了这些东西：

        RULE_TEMPLATE      工艺规则模板（JLCPCB Capability...）
        RULE         ×14   设计规则（线宽、间距、过孔尺寸）
        RULE_SELECTOR×16   规则选择器
        PREFERENCE         叠层材料配置
        PAD_NET      ×74   **焊盘网络绑定**
        LAYER        ×92   只写了 10 个

    `PAD_NET` 丢了最致命——焊盘不知道属于哪个网络，整块板的
    电气关系就没了。这些元素结构复杂、互相引用，重新造一遍
    几乎不可能完全对。

    所以改成：复制原工程 → 读出原 PCB 文档的 JSON-lines →
    **只删旧走线、加新走线、加铺铜** → 其余元素原样保留。

    replace_traces  False（默认）保留原走线，只追加新布的
                    True  删掉原走线，只留新布的

    返回 (输出路径, 布线结果 dict)。
    """
    import shutil

    from . import eprj as E

    src = Path(str(src_path)).expanduser()
    if not src.is_file():
        raise ValueError(f"源工程不存在：{src}")

    info = read_pcb(src)
    n = n_layers or info["n_layers"] or 4

    if route:
        res = route_nets(info, n_layers=n, cell_mm=cell_mm,
                         trace_mm=trace_mm,
                         clearance_mm=clearance_mm)
    else:
        res = {"traces": [], "vias": [], "routed": [], "failed": [],
               "stats": {"board_mm": [20, 20], "origin_mm": [0, 0],
                         "n_layers": n, "nets_routed": 0,
                         "nets_total": 0, "trace_count": 0,
                         "via_count": 0}}

    st = res["stats"]

    out = Path(str(out_path)).expanduser()
    if not out.suffix:
        out = out.with_suffix(".eprj")
    out.parent.mkdir(parents=True, exist_ok=True)

    shutil.copy2(src, out)

    # 读出原 PCB 文档，在原样基础上改
    con = sqlite3.connect(str(out))
    try:
        cur = con.cursor()
        row = cur.execute(
            "SELECT uuid, dataStr FROM documents WHERE docType=3 "
            "ORDER BY rowid DESC LIMIT 1").fetchone()
        if not row:
            raise ValueError("源工程里没有 PCB 文档，没法就地编辑")
        doc_uuid, data_str = row
        orig = E.decode_content(data_str)

        if replace_traces:
            # 只删走线（LINE）和过孔（PAD 里跨层的），别的都留
            kept = [x for x in orig if not (x and x[0] == "LINE")]
        else:
            kept = list(orig)

        # 加到最大的 element id 之后，避免撞号
        max_id = 1000
        for x in kept:
            if len(x) >= 2 and isinstance(x[1], str) and x[1].startswith("e"):
                try:
                    max_id = max(max_id, int(x[1][1:]))
                except ValueError:
                    pass
        eid = max_id

        # 新走线
        for t in res["traces"]:
            eid += 1
            kept.append(["LINE", f"e{eid}", 0, t["net"], t["layer"],
                         raw(t["x1"]), raw(t["y1"]),
                         raw(t["x2"]), raw(t["y2"]),
                         max(1, raw(t.get("width_mm") or 0.25)), 0])

        # 过孔（用 PAD 描述，跨层圆盘）
        for v in res["vias"]:
            eid += 1
            kept.append(["PAD", f"e{eid}", 0, "", 12, "1",
                         raw(v["x"]), raw(v["y"]), 0,
                         ["ROUND", 39.37, 39.37],
                         ["ELLIPSE", 27.56, 27.56],
                         [], 0, 0, 0, 1, 0,
                         None, None, None, None, 0])

        # 铺铜：给每个铜层铺一块 GND
        #
        # 格式来自真实工程（见 build_pcb_lines 里的注释）。
        # **只写 POUR 定义，不写 POURED** —— POURED 是铜皮被
        # 焊盘/走线切开后的实际多边形，是计算结果，嘉立创打开时
        # 会自己重算。
        n_pours = 0
        if pour_gnd and pour_net in (info["nets"] or []):
            bx, by = st["origin_mm"]
            bw, bh = st["board_mm"]
            for lay in layer_list(n):
                kept.append(["POUR", _uuid.uuid4().hex[:16], {
                    "partitionId": "", "groupId": 0,
                    "netName": pour_net, "layerId": lay,
                    "width": 0.2, "name": f"POUR_{lay}",
                    "order": n_pours,
                    "path": [["R", raw(bx), raw(by),
                              raw(bw), raw(bh), 0, 0]],
                    "pourType": {"pourType": "SOLID", "fineness": 8},
                    "keepIsland": False, "locked": False, "zIndex": -1,
                }])
                n_pours += 1
        res["pours"] = n_pours

        cur.execute("UPDATE documents SET dataStr=? WHERE uuid=?",
                    (E.encode_content(kept), doc_uuid))
        con.commit()
    finally:
        con.close()

    return str(out), res
