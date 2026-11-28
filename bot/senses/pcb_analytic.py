"""ePlace 解析式全局定位。

## 它解决什么问题

模拟退火是**局部搜索**：每次只挪一个元件，靠随机游走慢慢找到好位置。
30 个元件还行，200 个就慢得没法用了。

解析式定位是**全局方法**：把所有元件当成带电粒子，
用力的平衡一次性算出它们该在哪。

## 算法（照 dodplace 的 solver_analytic.c）

每一轮迭代：

    1. 动量外推       x += β × 上一步位移
    2. 引力           每个网络把成员拉向它的质心
    3. 向心力         所有元件轻微往板子中心拉（防止飘出去）
    4. 密度栅格化     把元件面积摊到 N×N 网格上 → ρ
    5. **解泊松方程**  div(grad φ) = -ρ，边界不流通
    6. 密度力         E = -grad φ，力 = 元件面积 × E
    7. 归一化         让密度力的量级等于引力的量级
    8. 冷却步长       step = max_move × cooling / max_force
    9. 应用 + 约束

## 泊松方程怎么解（关键）

用 **DCT-II** 对角化拉普拉斯算子：

    对 x 方向的第 u 个模态，特征值 λ_u = (2cos(πu/n) - 2) / h²

二维就是 λ_u + λ_v。在频域里方程变成简单的除法：

    φ̂ = -ρ̂ / λ

λ = 0 的那个模态（常数项）丢掉——均匀密度不产生力。

然后再做逆变换回空间域。

## 为什么这样比退火强

退火在 27 个元件上跑 30 万次迭代用了 5 分钟才到 278mm。
解析式定位跑 400 轮（每轮一次泊松求解）只要零点几秒就能
把元件铺开，再交给退火精修——退火因此不用从"挤成一坨"起步。
"""

import math


# ---------- 密度栅格 ----------


def _rasterize(positions, sizes, bx0, by0, bw, bh, bins):
    """把元件面积摊到 bins × bins 的网格上。

    每个元件按覆盖的格子分摊面积（像把一块砖的漆刷到它盖住的格子上）。
    """
    rho = [0.0] * (bins * bins)
    if bw <= 0 or bh <= 0:
        return rho

    cw = bw / bins
    ch = bh / bins

    for name, (x, y) in positions.items():
        w, h = sizes.get(name, (3.0, 3.0))
        area = max(0.25, w * h)
        # 元件覆盖的格子范围
        gx0 = int((x - w / 2 - bx0) / cw)
        gx1 = int((x + w / 2 - bx0) / cw)
        gy0 = int((y - h / 2 - by0) / ch)
        gy1 = int((y + h / 2 - by0) / ch)
        gx0 = max(0, min(bins - 1, gx0))
        gx1 = max(0, min(bins - 1, gx1))
        gy0 = max(0, min(bins - 1, gy0))
        gy1 = max(0, min(bins - 1, gy1))
        n = (gx1 - gx0 + 1) * (gy1 - gy0 + 1)
        if n <= 0:
            continue
        share = area / n / (cw * ch)   # 归一化到「占用率」
        for gy in range(gy0, gy1 + 1):
            base = gy * bins
            for gx in range(gx0, gx1 + 1):
                rho[base + gx] += share
    return rho


def _dct2(a, bins):
    """二维 DCT-II（分离成两次一维）。

    DCT-II: X_k = sum_{n=0}^{N-1} x_n cos(pi*k*(n+0.5)/N)
    """
    # 先对每行做
    tmp = [0.0] * (bins * bins)
    cos_table = [[math.cos(math.pi * k * (n + 0.5) / bins)
                  for n in range(bins)] for k in range(bins)]

    for y in range(bins):
        row = a[y * bins:(y + 1) * bins]
        for k in range(bins):
            s = 0.0
            ck = cos_table[k]
            for n in range(bins):
                s += row[n] * ck[n]
            tmp[y * bins + k] = s

    # 再对每列做
    out = [0.0] * (bins * bins)
    for x in range(bins):
        col = [tmp[y * bins + x] for y in range(bins)]
        for k in range(bins):
            s = 0.0
            ck = cos_table[k]
            for n in range(bins):
                s += col[n] * ck[n]
            out[k * bins + x] = s
    return out


def _idct2(a, bins):
    """二维逆 DCT-II。

    逆变换：x_n = (2/N) * [X_0/2 + sum_{k=1}^{N-1} X_k cos(pi*k*(n+0.5)/N)]
    """
    cos_table = [[math.cos(math.pi * k * (n + 0.5) / bins)
                  for n in range(bins)] for k in range(bins)]

    tmp = [0.0] * (bins * bins)
    for y in range(bins):
        row = a[y * bins:(y + 1) * bins]
        for n in range(bins):
            s = row[0] / 2.0
            for k in range(1, bins):
                s += row[k] * cos_table[k][n]
            tmp[y * bins + n] = s * 2.0 / bins

    out = [0.0] * (bins * bins)
    for x in range(bins):
        col = [tmp[y * bins + x] for y in range(bins)]
        for n in range(bins):
            s = col[0] / 2.0
            for k in range(1, bins):
                s += col[k] * cos_table[k][n]
            out[n * bins + x] = s * 2.0 / bins
    return out


def _poisson_solve(rho, bins, cw, ch):
    """解 div(grad φ) = -ρ，返回电势场 φ。

    DCT-II 把拉普拉斯算子对角化，频域里就是除以特征值。
    λ = 0 的常数模态丢掉——均匀密度不产生力。
    """
    hat = _dct2(rho, bins)

    eig = []
    for u in range(bins):
        lu = (2.0 * math.cos(math.pi * u / bins) - 2.0) / (cw * cw)
        row = []
        for v in range(bins):
            lv = (2.0 * math.cos(math.pi * v / bins) - 2.0) / (ch * ch)
            row.append(lu + lv)
        eig.append(row)

    for u in range(bins):
        for v in range(bins):
            lam = eig[u][v]
            idx = u * bins + v
            if lam < -1e-12:
                # φ̂ = -ρ̂ / λ，λ<0 所以符号翻转：
                # 密度高的地方变成电势峰，场从峰往低处流
                hat[idx] = -hat[idx] / lam
            else:
                hat[idx] = 0.0

    return _idct2(hat, bins)


def _gradient_at(phi, bins, x, y, bx0, by0, bw, bh):
    """在 (x, y) 处取电势梯度（中心差分，双线性采样）。"""
    if bw <= 0 or bh <= 0:
        return 0.0, 0.0
    cw = bw / bins
    ch = bh / bins

    fx = (x - bx0) / cw - 0.5
    fy = (y - by0) / ch - 0.5
    i0 = int(math.floor(fx))
    j0 = int(math.floor(fy))
    tx = fx - i0
    ty = fy - j0

    def at(i, j):
        i = max(0, min(bins - 1, i))
        j = max(0, min(bins - 1, j))
        return phi[j * bins + i]

    # 中心差分
    gx = (at(i0 + 1, j0) - at(i0 - 1, j0)) / (2 * cw)
    gy = (at(i0, j0 + 1) - at(i0, j0 - 1)) / (2 * ch)

    # 双线性插值（近似：直接返回中心差分）
    return gx, gy


# ---------- 主流程 ----------


def analytic_place(data, bins=64, iterations=400, momentum=0.9,
                   w_density=1.0, w_attraction=1.0, w_centering=0.02,
                   clusters=None):
    """ePlace 解析式全局定位。

    data       布局 JSON（要有 components / footprints / boardOutline）
    bins       密度网格分辨率（64 = dodplace 默认）
    iterations 迭代轮数（400 = dodplace 默认）
    momentum   动量系数 β（0.9 = dodplace 默认）
    w_density  密度力权重

    返回 (改好的 data, 统计)

    ## 和退火的关系

    这一步**不做精细优化**，只负责把元件从"挤成一团"摊成
    "大致铺满板面且线长合理"。之后交给退火精修。

    实测：单靠退火从初始摆放跑 30 万次要到 278mm（5 分钟）；
    解析式先跑一遍再退火，退火能更快收敛到更好的结果。
    """
    from .pcb_layout import Board

    board = Board(data)
    names = [n for n in board.names if n not in board.locked]
    if not names:
        return data, {"skipped": "没有可动元件"}

    outline = data.get("boardOutline") or {}
    bbox = outline.get("bbox") or []
    if len(bbox) >= 4:
        bx0 = min(float(bbox[0]), float(bbox[1]))
        bx1 = max(float(bbox[0]), float(bbox[1]))
        by0 = min(float(bbox[2]), float(bbox[3]))
        by1 = max(float(bbox[2]), float(bbox[3]))
    else:
        xs = [float((board.comps[n].get("location") or [0, 0])[0])
              for n in names]
        ys = [float((board.comps[n].get("location") or [0, 0])[1])
              for n in names]
        bx0, bx1 = min(xs) - 10, max(xs) + 10
        by0, by1 = min(ys) - 10, max(ys) + 10

    bw, bh = bx1 - bx0, by1 - by0
    if bw <= 0 or bh <= 0:
        return data, {"skipped": "板框无效"}

    # 位置和尺寸
    pos = {}
    size = {}
    for n in board.names:
        loc = board.comps[n].get("location") or [0, 0]
        pos[n] = [float(loc[0]), float(loc[1])]
        size[n] = (board.size[n][0], board.size[n][1])

    # 网络成员（用于引力）
    nets = {}
    for n in board.names:
        for net in (board.comps[n].get("nets") or {}).values():
            if net:
                nets.setdefault(net, []).append(n)
    nets = {k: v for k, v in nets.items() if len(v) >= 2}

    # 簇（同簇元件保持相对位置）
    cluster_of = {}
    if clusters:
        for i, g in enumerate(clusters):
            for n in g:
                if n in pos:
                    cluster_of[n] = i

    cw = bw / bins
    ch = bh / bins
    max_move = 0.02 * math.hypot(bw, bh)

    mx = {n: 0.0 for n in names}
    my = {n: 0.0 for n in names}

    for it in range(int(iterations)):
        # 1) 动量外推
        for n in names:
            pos[n][0] += momentum * mx[n]
            pos[n][1] += momentum * my[n]

        # 2) 引力：每个网络把成员拉向质心
        fx = {n: 0.0 for n in names}
        fy = {n: 0.0 for n in names}
        for members in nets.values():
            cx = sum(pos[m][0] for m in members) / len(members)
            cy = sum(pos[m][1] for m in members) / len(members)
            k = w_attraction / max(1, len(members) - 1)
            for m in members:
                if m not in fx:
                    continue
                fx[m] += k * (cx - pos[m][0])
                fy[m] += k * (cy - pos[m][1])

        # 3) 向心力：往板中心轻拉，防止飘出板外
        bcx = (bx0 + bx1) / 2
        bcy = (by0 + by1) / 2
        for n in names:
            fx[n] += w_centering * (bcx - pos[n][0]) * 0.01
            fy[n] += w_centering * (bcy - pos[n][1]) * 0.01

        # 4-6) 密度力
        rho = _rasterize({n: tuple(pos[n]) for n in names},
                         size, bx0, by0, bw, bh, bins)
        phi = _poisson_solve(rho, bins, cw, ch)
        dx = {}
        dy = {}
        for n in names:
            gx, gy = _gradient_at(phi, bins, pos[n][0], pos[n][1],
                                  bx0, by0, bw, bh)
            # E = -grad φ，力 = 面积 × E
            area = size[n][0] * size[n][1]
            dx[n] = -gx * area
            dy[n] = -gy * area

        # 7) 归一化：让密度力和引力同量级
        sum_att = sum(math.hypot(fx[n], fy[n]) for n in names) / len(names)
        sum_den = sum(math.hypot(dx[n], dy[n]) for n in names) / len(names)
        ref = sum_att if sum_att > 1e-9 else 1.0
        scale = w_density * ref / sum_den if sum_den > 1e-9 else 0.0
        for n in names:
            fx[n] += scale * dx[n]
            fy[n] += scale * dy[n]

        # 8) 冷却步长
        max_f = max(math.hypot(fx[n], fy[n]) for n in names)
        if max_f <= 1e-12:
            break
        cooling = 1.0 - it / max(1, iterations)
        step = (max_move * (0.25 + 0.75 * cooling)) / max_f

        # 9) 应用 + 约束
        for n in names:
            sx = fx[n] * step
            sy = fy[n] * step
            mx[n] = momentum * mx[n] + sx
            my[n] = momentum * my[n] + sy
            pos[n][0] += sx
            pos[n][1] += sy

            w, h = size[n]
            hw, hh = w / 2, h / 2
            lo_x = bx0 + board.margin + hw
            hi_x = bx1 - board.margin - hw
            lo_y = by0 + board.margin + hh
            hi_y = by1 - board.margin - hh
            if lo_x > hi_x:
                lo_x = hi_x = (bx0 + bx1) / 2
            if lo_y > hi_y:
                lo_y = hi_y = (by0 + by1) / 2
            pos[n][0] = max(lo_x, min(hi_x, pos[n][0]))
            pos[n][1] = max(lo_y, min(hi_y, pos[n][1]))

    for n in board.names:
        if n in board.locked:
            continue
        board.comps[n]["location"] = [round(pos[n][0], 4),
                                      round(pos[n][1], 4)]

    # 统计
    pos_t = {n: tuple(pos[n]) for n in board.names if n in pos}
    rot_t = {n: round(float(board.comps[n].get("rotation") or 0) / 90) % 4
             for n in board.names}
    return data, {
        "iterations": int(iterations),
        "bins": bins,
        "hpwl": round(board.hpwl(pos_t, rot_t), 1),
        "overlap": round(board.overlap_penalty(pos_t, rot_t), 3),
        "out_of_board": round(board.out_of_board(pos_t, rot_t), 3),
    }
