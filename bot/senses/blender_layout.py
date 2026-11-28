"""模型摆放自动纠偏：把重叠的物体推开。

## 为什么必须在代码里做
主控生成的场景，物体经常叠在一起。实测"建一个客厅场景"：
34 个家具里 **73 对重叠**（占全部组合的 14%），渲出来就是一坨。

提示词里加了"别重叠、按网格摆"的约束，仍然做不到——模型不擅长
在脑子里做几何计算。所以最后一道防线放在代码里：拿到 spec 之后
迭代地把重叠的物体推开，它只需要给出大致位置就行。

## 算法
按体积从大到小处理（大的先定），每个物体和已定下来的比一遍，
沿**穿透最浅的那个轴**推开（位移最小、最不破坏原意图）。
迭代几轮，因为推开一个可能撞上另一个。
"""

MAX_SHIFT = 6.0      # 单个物体最多被推开 6 米，再远就说明布局本来就不合理
MIN_GAP = 0.02       # 留 2cm 缝，避免视觉上贴死

# 小规模组装**不要推**。
# 实测：拱桥只有 7 个物体，桥面板本来就该压在拱顶上，包围盒当然重叠。
# 推开的结果是桥面被甩到拱旁边，一座桥变成"拱 + 一块悬空的板"。
# 重叠只在**场景类**（东西多、彼此独立）里才是病。
MIN_OBJECTS = 12

# 自然物：叶片、花、草、石头。这些**天生**该互相叠压，
# 看见重叠绝不能"纠正"。
NATURAL_PARTS = {"leaf", "foliage", "grass_tuft", "bush", "cloud",
                 "branch", "trunk", "flower", "petal", "rock", "boulder"}


def _extent(shape):
    """取物体的近似包围盒半宽（x, y, z）。按类型给合理近似。"""
    t = shape.get("type") or ""
    r = shape.get("radius")
    w = shape.get("width")
    h = shape.get("height")
    d = shape.get("depth")
    size = shape.get("size")

    # 平面/地面/路径不参与推挤
    if t in ("plane", "circle", "disc"):
        return None
    # 光源/相机也不是几何体。实测 2d50c376：场景里两盏 light
    # 的包围盒按 size=2 算成 1 米立方，被当成大件参与布局，
    # 算出半径 0.133 的"关节球"挂在半空。
    if t in ("light", "sun", "spot", "area", "point", "camera", "empty"):
        return None

    # size 是主控最常用的字段（"这个物体多大"），必须优先认。
    # 原来完全不读 size，全按 radius/width 走，而校验层只给**显式
    # 给了**的物体写 width——实测人物用例里 17 个零件全部退化成
    # 半径 0.3 的等大方块，于是"大的先定、小的让路"压根无从谈起，
    # 分离算法把 2 米的头盖骨和 8 厘米的眉毛一视同仁地推。
    if r is None and w is None and size is not None:
        try:
            hx = hy = hz = float(size) / 2
        except (TypeError, ValueError):
            hx = hy = hz = 0.3
        return (max(hx, MIN_GAP), max(hy, MIN_GAP), max(hz, MIN_GAP))

    if r is not None:
        hx = hy = float(r)
    elif w is not None:
        hx = float(w) / 2
        # **没给 height 时不能默认等于半宽。** 栅栏/墙/栏杆是"长 × 薄 × 高"
        # 的东西，主控通常只写 width（长）和 depth（竖直高），不写
        # height（前后厚度）。原来 hy = hx 把一片 10 米长的栅栏当成
        # 10 米厚的实心块，包围盒的 Y 跨度凭空多出 10 米，相机被推远，
        # 整个庭院缩成画面中间一条细线（实测 job 庭院4）。
        _THIN_TYPES = ("fence", "brick_wall", "railing", "panel", "frame",
                       "ladder", "wall", "door", "window")
        if h is not None:
            hy = float(h) / 2
        elif t in _THIN_TYPES:
            hy = max(hx * 0.06, MIN_GAP)     # 6% 长边，约等于"薄板"
        else:
            hy = hx
    else:
        hx = hy = 0.3

    # 高度：depth 在圆柱/圆锥里是竖直高度，在 cube 里是 Z 向尺寸
    hz = float(d) / 2 if d is not None else (float(h) / 2 if h is not None else hx)

    # 组合形状（楼梯/栅栏/墙）宽度给足
    if t in ("staircase", "brick_wall", "fence", "ladder", "cloud", "bush"):
        hx = max(hx, 0.5)

    return (max(hx, MIN_GAP), max(hy, MIN_GAP), max(hz, MIN_GAP))


def _overlap(a_loc, a_ext, b_loc, b_ext):
    """两个盒子在三个轴上的重叠量。都 > 0 才算真重叠。"""
    ox = (a_ext[0] + b_ext[0]) - abs(a_loc[0] - b_loc[0])
    oy = (a_ext[1] + b_ext[1]) - abs(a_loc[1] - b_loc[1])
    oz = (a_ext[2] + b_ext[2]) - abs(a_loc[2] - b_loc[2])
    return ox, oy, oz


def _is_assembly(shapes):
    """这组物体是"一台机器/一栋建筑/一个人"的内部零件，还是"一片场景"里的东西。

    判据一：有没有 **结构性连接件**（拱/梁/柱/墙/框/支架/楼梯/栏杆/螺栓）。
    有，说明是组装在一起的，零件互相咬合是设计意图，不能推。

    判据二（新增，实测补的）：**尺寸悬殊 + 中心聚拢 = 一个精细组装体**。
    头像 17 件、卡通人物 24 件，都不含任何结构件，按原来的判据会被
    当成"场景"去推开——实测脖子被推到地下 1.35 米、眼睛被推到脸前
    0.5 米，一个人头变成几颗悬空的球。判据是：最大物体和最小物体的
    尺寸差 4 倍以上，且所有物体都挤在一个"不超过最大物体 4 倍"的
    范围内。那是**一个人/一个雕像**，不是一片花园。
    真正的大场景（城市、客厅）里家具尺寸相近，而且铺得很开。
    """
    joints = ("arch", "beam", "column", "brick_wall", "wall", "frame",
              "bracket", "staircase", "railing", "ladder", "bolt", "nut",
              "gear", "door", "window")
    if any((s.get("type") or "") in joints for s in shapes):
        return True
    # **按名字认零件。** 主控建房子/机器时几乎不用 door/window/column
    # 这些类型，一律给 `cube`，但在 `name` 里写得很清楚（大门、窗右上、
    # 栏杆前、阳台中柱、檐口、门扇）。只看 type 会漏掉整栋楼，
    # separate() 于是把阳台拆散：栏杆挪 1.2 米、四根柱子各推 0.24 米，
    # 渲出来房子少半截（实测 render_34）。
    _PART_WORDS = ("门", "窗", "墙", "柱", "梁", "檐", "栏", "梯", "台阶",
                   "屋顶", "房顶", "地板", "天花", "阳台", "扶手", "框",
                   "螺栓", "螺母", "齿轮", "轴", "支架", "底座", "立柱",
                   "横梁", "立柱", "轴套")
    if sum(1 for s in shapes
           if any(w in str(s.get("name") or "") for w in _PART_WORDS)) >= 2:
        return True
    # **几何判据：一大块 + 一堆小件贴着它 = 一栋建筑/一台机器。**
    # 实测主控建房子时经常一个 name 都不给（21 件全空），类型全是
    # cube，前两条判据都失效 → separate() 把四扇窗推到房子外面
    # （render_53 右侧那四片）。房子的几何特征很稳定：最大件体积
    # 是第二名的 5 倍以上，且**大多数小件的中心都落在最大件的包围盒内**。
    _exts = [(e, s) for e, s in ((_extent(x), x) for x in shapes) if e]
    if len(_exts) >= 8:
        # **必须有个"屋顶"才按几何认房子。** 只靠"一大块 + 小件围着"
        # 会把厨房/客厅这种密集室内场景也判进来（实测 46 个 cube 的
        # 厨房：一个大橱柜 + 一堆小件，几何上跟房子没区别）。
        # 屋顶是房子的强信号。**只认真正是屋顶的类型**——cone 一开始
        # 也在里面，结果 13 个球的花丛、11 个圆柱的场景都被当成房子
        # （实测 4 个历史 spec 误伤）。cone 只在名字明确是顶时才认。
        _roofs = {"gable_roof", "roof", "prism3", "prism4", "prism6"}
        _has_roof = any(
            (s.get("type") or "") in _roofs
            or any(w in str(s.get("name") or "")
                   for w in ("屋顶", "房顶", "顶盖", "屋檐"))
            or ((s.get("type") or "") in ("cone", "pyramid", "frustum",
                                          "wedge")
                and any(w in str(s.get("name") or "")
                        for w in ("顶", "盖", "瓦")))
            for _e, s in _exts)
        # **没有屋顶就跳过这条几何判据**，但**不能直接 return False**——
        # 那样会让后面的人物判据（is_figure）也一起被跳过，实测
        # 4 个人物模型被当成场景推散（12~16 件被挪）。
        # **必须用 key= 排序。** 元组里带 dict（s），直接 sorted 在
        # 体积相同时会去比较 dict，抛 TypeError。
        _vs = sorted(((e[0] * e[1] * e[2], e, s) for e, s in _exts),
                     key=lambda t: t[0])
        # 用"最大件 / 中位数"比，不用"最大件 / 第二名"：
        # 两层楼有两个一样大的屋身（都是 11.25），第二名比值只有 1.0，
        # 判据直接失效（实测）。中位数是窗 0.0225，比值 500。
        _med_v = _vs[len(_vs) // 2][0]
        _big_v, _be, _bs = _vs[-1]
        if (_has_roof and _big_v > _med_v * 20.0
                and _big_v > _vs[-2][0] * 0.5):
            # "小件都在最大件里"要用**整体包围盒**判，不能用单片最大件：
            # 两层楼的最大件只是其中一层，窗户在外层，一个都套不进去
            # （实测 near=0）。整体包围盒把整栋楼框住，窗户自然在里面。
            _lo = [min((s.get("location") or [0, 0, 0])[k] - e[k]
                       for _v, e, s in _vs) for k in range(3)]
            _hi = [max((s.get("location") or [0, 0, 0])[k] + e[k]
                       for _v, e, s in _vs) for k in range(3)]
            _span = [(a + b) * 0.5 for a, b in zip(_lo, _hi)]
            # 整体跨度不能比最大件大太多（差了 3 倍就是一片场景了）
            if all(h - l <= e * 6.0 for h, l, e in zip(_hi, _lo, _be)):
                _near = 0
                for _v, _e, _s in _vs[:-1]:
                    _l = list(_s.get("location") or [0, 0, 0])
                    if all(_lo[k] - _e[k] <= _l[k] <= _hi[k] + _e[k]
                           for k in range(3)):
                        _near += 1
                if _near >= (len(_vs) - 1) * 0.7:
                    return True
    # **自然物**也是有意堆叠的：一丛叶子、一树花、一堆石头。
    # 实测分层叶片植物（60 片叶子）：不含任何"结构件"，尺寸也没有
    # 4 倍悬殊（叶子 0.20、树干 0.14），两条判据都不成立 →
    # separate() 把 59 片叶子全推散，渲出来是一束悬空的薄片。
    # 主控建植物时本来就该让叶片互相压着，那不是布局错误。
    if sum(1 for s in shapes
           if (s.get("type") or "") in NATURAL_PARTS) >= 2:
        return True
    return is_figure(shapes)


def is_figure(shapes):
    """这堆零件是**一个人/一尊像/一台机器**，还是**一片场景**。

    试过三种判据，只有第三种站得住：

    1. "零件数 ≤ N" —— **无效**。实测 100+ 个历史作业里，人物最多
       35 件，场景最少 14 件，区间完全重叠。
    2. "跨度 / 最大零件" —— **无效**。实测城市 1.67、坐姿 3.2、
       头像 0.98，人物反而更"散"，方向是反的。
    3. **绝对尺度** —— 有效。人物的头是 0.1~0.35 米的球，整个模型
       在人体尺度上；场景里的楼、墙、摩天轮是米级到几十米。
       历史数据的最大件全长是**双峰分布**：人物/头像 0.2~1.0 米，
       场景 3~40 米，中间几乎是空的。

    所以判据就是：最大件全长 < 2.5 米 → 人物。再补一条"尺寸悬殊"
    排掉"一堆同样大小的方块"（那种多半是小场景）。
    """
    exts = []
    for s in shapes:
        e = _extent(s)
        if e:
            full = sorted(2 * v for v in e)   # 全长，从小到大
            # 薄片要不要算"主体"：
            #   - **地毯/地面**（薄在竖直方向、平铺在地上）不算，
            #     否则一张 60×60 的平面会把所有作业都判成"场景"。
            #   - **立着的墙/板**要算。实测四面 8 米砖墙的院子：墙是
            #     全场景最大的东西，却因为厚 0.3 对长 8 被当薄片扔掉，
            #     剩下树和家具全是人体尺度 → 整个院子被判成"一个人"。
            # 不能用"_extent 的哪一维最小"来判：主控常常把墙的厚度
            # 写在 depth（项目约定 depth=竖直高），实测这面墙是
            # width=8 height=2.2 depth=0.3，薄轴落在 Y 上，可它明明
            # 是立着的。所以改看**高度**：竖直尺寸 < 长边 15% 且
            # 贴地（中心 z 接近它的半高）→ 才是平铺的地面。
            if full[0] < full[1] * 0.15:
                loc = s.get("location") or [0, 0, 0]
                flat_on_ground = (2 * e[2] < max(full) * 0.15
                                  and loc[2] <= e[2] * 1.6)
                if flat_on_ground:
                    continue
            exts.append((max(e), max(full),
                         list(s.get("location") or [0, 0, 0])))
    if len(exts) < 4:
        return False

    biggest_half = max(e[0] for e in exts)
    biggest_full = max(e[1] for e in exts)
    smallest = min(e[0] for e in exts)
    if smallest <= 0:
        return False

    # 人体尺度：最大件不超过 2.5 米
    if biggest_full > 2.5:
        return False
    # 尺寸要有悬殊（头 0.23 米 vs 眼球 0.05 米，差 4.6 倍）。
    # 一堆等大方块说明是"小摆件集合"，不是组装体。
    if biggest_half / smallest < 4.0:
        return False
    # 还得聚在一起，别把小物件撒满一屋子。
    #
    # 阈值不能只按"最大件 × 4"算：人是用**头**（0.34 米）当最大件、
    # 身高却有 1.7 米，比值 5 倍——正常站立的人刚好卡在门外，被当成
    # 场景推散。实测 6 个历史 spec（跨度 1.6~1.9 米、30 多件球和圆柱）
    # 全栽在这条上，正是用户说"人物炸开"的原因。
    # 人体尺度给一个绝对下限 2.2 米（最高的卡通人物约 2 米），
    # 超过 2.2 米的一律还是按最大件倍数判——实测唯一一个跨度 > 2.2
    # 的人体尺度作业是 10.4 米的院子，判场景是对的。
    xs = [p[0] for _, _, p in exts]
    ys = [p[1] for _, _, p in exts]
    zs = [p[2] for _, _, p in exts]
    spread = max(max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs))
    return spread <= max(biggest_full * 4.0, 2.2)


def ground_cover(shapes, margin=1.25, slack=1.0):
    """地面盖不住场景时，把它放大到能盖住。就地修改，返回是否改过。

    实测"建一个花园场景"：主控给地面 `{"type":"plane","size":0.84}`，
    而山在 x=-3、石头在 x=+3.4 —— **地面只有 0.84 米见方，整个场景
    浮在半空中**，渲出来是"一堆东西飘在深色背景上"。提示词里写的是
    `size:12`，主控没照做；只靠提示词治不住。

    **别过度放大。** 原来只要 `cur < need` 就放大到 `need`（默认
    margin 1.25），于是 14 米的地面盖 10 米场景也会被撑到 18.4 米——
    包围盒跟着变大，相机被推远，庭院缩成画面中间一条细线
    （实测 job 888f623b 就是这么坏的）。

    改成：只有**真的盖不住**（cur < need/slack）才动，且放大到
    刚好够（need），不再额外留 margin 余量。
    """
    ground = [s for s in shapes
              if (s.get("type") or "").lower() in ("plane", "disc", "circle")]
    if not ground:
        return False
    tops = [s for s in shapes
            if (s.get("type") or "").lower() not in
            ("plane", "disc", "circle", "light", "sun", "spot", "area",
             "point", "camera", "empty")]
    if len(tops) < 3:
        return False

    xs, ys = [], []
    for s in tops:
        e = _extent(s)
        if not e:
            continue
        loc = list(s.get("location") or [0, 0, 0])
        xs += [loc[0] - e[0], loc[0] + e[0]]
        ys += [loc[1] - e[1], loc[1] + e[1]]
    if not xs:
        return False
    need = max(max(xs) - min(xs), max(ys) - min(ys)) * margin
    if need <= 0:
        return False

    changed = False
    for g in ground:
        kind = (g.get("type") or "").lower()
        cur = g.get("size")
        if cur is None:
            r = g.get("radius")
            cur = (float(r) * 2) if r else 0.0
        try:
            cur = float(cur)
        except (TypeError, ValueError):
            cur = 0.0
        # 只有**真的盖不住**才放大：留 slack 倍的容差，
        # 已经够大的地面一律不动（否则会把相机推远）。
        if cur >= need / slack:
            continue
        g["size"] = round(need, 3)
        if kind in ("disc", "circle"):
            g["radius"] = round(need / 2.0, 3)
        changed = True
    return changed


def align_mirrored(shapes, tol=0.12):
    """把**左右对称的成对部件**对齐到同一个高度。

    实测用户投诉"这个房子的屋顶怎么是歪的"：主控建双坡屋顶时给了两片
    同尺寸 wedge（6.4×8.6×2.2），本该左右各一片拼成人字，实际给的
    中心是 y=±2.15 但 **z 分别 4.3 和 6.52** —— 第二片被摞到了第一片
    上面，渲出来就是一个歪的、断开的屋顶。`separate()` 不管这种，
    因为它们根本没重叠。

    判据（要求同时成立，避免误伤）：
      - 类型相同、尺寸几乎相同（±2%）
      - 水平位置关于**主体中轴**对称（|x1+x2| 和 |y1+y2| 都很小）
      - 只有一个轴对称，另一个轴（z）不一致
    这种情况几乎一定是"应该齐平结果没齐平"。就地改 z。

    返回改过的件数。
    """
    if len(shapes) < 2:
        return 0
    items = []
    for s in shapes:
        ext = _extent(s)
        if ext is None:
            continue
        items.append((s, ext, list(s.get("location") or [0, 0, 0])))
    if len(items) < 2:
        return 0

    fixed = set()
    # **只修"坡面件"**，不做通用对称对齐。
    # 实测通用版会把抬腿姿势（跑步的人，左腿 z=0.5、右腿 z=0.9）
    # 硬拉齐——那两件尺寸相同、x 对称、z 不同，所有判据都满足，
    # 但姿势本来就是那样。屋顶是**唯一**一类"左右必须等高"的件：
    # 它是搭在房子上的一个面，两坡不等高就是歪的。
    _ROOF_KINDS = {"wedge", "prism3", "prism4", "prism6", "cone",
                   "pyramid", "arch"}
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, ea, la = items[i]
            b, eb, lb = items[j]
            ka = str(a.get("type") or "").lower()
            kb = str(b.get("type") or "").lower()
            if ka != kb or ka not in _ROOF_KINDS:
                continue
            # 尺寸要一致（±2%）
            if any(abs(ea[k] - eb[k]) > max(ea[k], eb[k]) * 0.02
                   for k in range(3)):
                continue
            # 关于中轴对称：一轴数值相反、另一轴相同
            mirror_x = (abs(la[0] + lb[0]) <= tol
                        and abs(la[1] - lb[1]) <= tol)
            mirror_y = (abs(la[1] + lb[1]) <= tol
                        and abs(la[0] - lb[0]) <= tol)
            if not (mirror_x or mirror_y):
                continue
            # z 不一致才动；同时两片都得离开中轴（否则是上下叠放，
            # 那是"屋顶摞屋顶"，属于真错，不该硬拉平）
            off = abs(float(la[2]) - float(lb[2]))
            if off <= tol:
                continue
            if abs(la[2]) < 1e-6 and abs(lb[2]) < 1e-6:
                continue
            # **对齐到较低的那件**，不是取平均。
            # 对称件里被放错的一定是**多抬上去的那一件**；把低的那件
            # 往上抬会连带把整个屋顶顶高，反而更不像。实测双坡屋顶
            # 两片 z=4.3 / 6.52，正确值是 4.3。
            z = min(float(la[2]), float(lb[2]))
            for it in (items[i], items[j]):
                if id(it[0]) in fixed:
                    continue
                it[0]["location"] = [it[0]["location"][0],
                                     it[0]["location"][1],
                                     round(z, 4)]
                it[2][2] = round(z, 4)
                fixed.add(id(it[0]))
    return len(fixed)


def fit_roofs(shapes):
    """让屋顶**真的盖住**它下面的墙体。

    ## 为什么需要
    实测"用blender建一栋两层小楼，带阳台"（model_184）：
      屋身 8×6×6（两层），屋顶给的 gable_roof 是 **2×2×7** ——
      又窄又高，从 3.22 一直戳到 10.23 米。渲出来房子没顶，
      中间竖着一根红柱子，用户看到的就是"烟囱"。
    这不是形状库的问题（gable_roof 本身是对的），是主控填尺寸时
    根本没参考屋身——它把"屋顶"当成了独立的一个零件。

    ## 判据
    屋顶 = 名/类型像屋脊件，且**几何上压在**某个大块下面。
    判"应该多大"：取它正下方/穿过的最大块（屋身）的水平尺寸，
    屋顶要 ≥ 屋身 + 一圈屋檐。高度取屋身的 0.15~0.45（常见的
    屋顶坡度），超过就压回来。

    返回值：改过的件数。
    """
    if len(shapes) < 2:
        return 0

    _ROOF_KINDS = {"gable_roof", "roof"}
    _ROOF_WORDS = ("屋顶", "房顶", "屋脊", "roof", "gable")

    def _is_roof(s):
        t = str(s.get("type") or "").lower()
        if t in _ROOF_KINDS:
            return True
        n = str(s.get("name") or "").lower()
        return any(w in n for w in _ROOF_WORDS)

    bodies = []
    for s in shapes:
        if _is_roof(s):
            continue
        e = _extent(s)
        if e is None:
            continue
        bodies.append((s, e, list(s.get("location") or [0, 0, 0])))
    if not bodies:
        return 0
    # 最大块 = 屋身（按体积，别用"最高的"，阳台楼梯也能很高）
    bodies.sort(key=lambda b: -(b[1][0] * b[1][1] * b[1][2]))
    body, be, bl = bodies[0]

    # **楼层的屋身是叠起来的。** 实测两层小楼写成两个同尺寸 cube
    # （一层 z=1.5、二层 z=4.5），按最大块只会拿到一层——屋顶就被
    # 压到第一层顶上，把二层切掉了。把水平范围相同、上下相接的块
    # 并成一个整体，屋身高度才是 6 米而不是 3 米。
    body_right = bl[0] + be[0]
    body_left = bl[0] - be[0]
    body_front = bl[1] - be[1]
    body_back = bl[1] + be[1]
    body_top = bl[2] + be[2]
    body_bottom = bl[2] - be[2]
    for _s, _e, _l in bodies[1:]:
        # 水平方向基本重合（偏差 < 10%），且竖直方向和当前整体相接
        if (abs(_l[0] - bl[0]) > be[0] * 0.10
                or abs(_l[1] - bl[1]) > be[1] * 0.10):
            continue
        if abs(_e[0] - be[0]) > be[0] * 0.15:
            continue
        _lo = _l[2] - _e[2]
        _hi = _l[2] + _e[2]
        # 隔着不足半个屋身也算相接（主控常留缝隙）
        if _lo > body_top + be[2] * 0.5 or _hi < body_bottom - be[2] * 0.5:
            continue
        body_top = max(body_top, _hi)
        body_bottom = min(body_bottom, _lo)

    changed = 0
    for s in shapes:
        if not _is_roof(s):
            continue
        re_ = _extent(s)
        if re_ is None:
            continue
        rl = list(s.get("location") or [0, 0, 0])

        roof_bottom = rl[2] - re_[2]

        # **只处理"压在屋身上/附近"的屋顶。** 屋顶如果离得很远
        # （比如另一个小棚子的顶），不该拿主屋的尺寸去改它。
        if not (roof_bottom <= body_top + max(1.0, be[2] * 0.5)):
            continue
        # 水平中心得落在屋身范围内（容许偏出去半个屋身）
        if (abs(rl[0] - bl[0]) > be[0] * 1.5
                or abs(rl[1] - bl[1]) > be[1] * 1.5):
            continue

        # ---- 尺寸：盖住屋身，屋檐只出一点点 ----
        # **屋檐不能伸太多。** 原来给 1.10（每边多出 5%），8 米宽的房子
        # 就是每边 0.4 米——实测窗户贴在墙面 y=-3.1，屋顶伸到 -3.3，
        # 把整排窗户包进屋檐里，渲出来窗户长在屋顶上（render 两层楼）。
        # 真实房子屋檐也就出檐 5~15 厘米，这里给 2% 封顶 8 厘米。
        _eave = min(0.08, (be[0] * 2.0) * 0.02)
        want_w = (be[0] * 2.0) + _eave * 2
        want_d = (be[1] * 2.0) + _eave * 2
        cur_w = float(s.get("width") or s.get("size") or 0) or (re_[0] * 2)
        cur_d = float(s.get("height") or s.get("size") or 0) or (re_[1] * 2)

        # ---- 高度：只有**明显离谱**才压 ----
        # 屋顶坡度是很主观的东西：0.3 倍屋高是缓坡、0.8 倍是尖顶，
        # 都可能是用户想要的。所以只在**远超屋身**时才动（超过 1.2 倍），
        # 那时它已经不是屋顶而是烟囱/杆子了（实测两层楼的 7 米顶 vs
        # 6 米屋身）。正常比例一律放过。
        body_h = body_top - body_bottom
        max_h = max(body_h * 1.0, 0.8)
        cur_h = float(s.get("depth") or s.get("size") or 0) or (re_[2] * 2)

        # **只有"明显没盖住"或"明显太高"才动**，正常的一律不碰。
        # 尺寸差 2% 以内算对；高度超出上限才压。
        too_narrow = cur_w < want_w * 0.90
        too_thin = cur_d < want_d * 0.90
        too_tall = cur_h > max_h
        if not (too_narrow or too_thin or too_tall):
            continue

        if too_narrow:
            s["width"] = round(want_w, 3)
            s["size"] = round(max(float(s.get("size") or 0), want_w), 3)
        if too_thin:
            s["height"] = round(want_d, 3)
        if too_tall:
            # 压到"正常坡屋顶"的比例，不是压到上限。
            # 上限（1.2 倍）只用来**判断**它是不是离谱；
            # 真要修就给一个好看的坡度。
            s["depth"] = round(max(body_h * 0.38, 0.45), 3)

        # ---- 位置：底面压在屋身上，水平居中 ----
        nh = float(s.get("depth") or cur_h)
        s["location"] = [round(bl[0], 4), round(bl[1], 4),
                         round(body_top + nh / 2.0, 4)]
        changed += 1
    return changed


def attach_flags(shapes):
    """把旗帜/飘带挪到**杆子顶端**。

    ## 为什么需要
    实测"建一座有两个塔楼的城堡"（model_185）：主控给了旗杆
    （cylinder 4.5 米高、顶尖在 z=14.75）和旗帜（1.8×0.08×1.2 的薄片），
    但旗帜中心放在 z=13.6 —— 卡在杆子中段，渲出来塔尖上顶着个方块，
    像装饰球而不是旗。

    这是典型的"相对位置"错误：主控知道"旗子要在杆上"，
    但没把两根杆的高度减一遍。

    ## 判据
    薄片（某一维 < 最薄维的 3 倍） + 名字/位置靠近某根**细高杆**。
    旗杆 = 竖直细长件（高 ≥ 4 倍粗细）且离它不远。
    把旗子贴到杆顶偏外侧一点，就像真的挂在杆子上。
    """
    if len(shapes) < 2:
        return 0

    # 杆子：细长、竖着（depth 是竖直方向）
    poles = []
    for s in shapes:
        e = _extent(s)
        if e is None:
            continue
        k = str(s.get("type") or "").lower()
        if k in ("plane", "circle", "disc", "gable_roof"):
            continue
        loc = list(s.get("location") or [0, 0, 0])
        # 竖长：高至少是另外两维的 3 倍
        if e[2] < max(e[0], e[1]) * 3.0:
            continue
        poles.append((s, e, loc))
    if not poles:
        return 0

    _FLAG_WORDS = ("旗", "flag", "banner", "飘带", "旗子")
    # **建筑构件不是旗子。** 阳台板 1.4×0.6×0.07、栏杆 1.4×0.06×0.45，
    # 满足"薄片"、"横着放"，又挨着阳台柱（细长件当成了杆），于是四件
    # 阳台构件被挪到柱顶、架子整个散掉（实测）。
    _NOT_FLAG = ("阳台", "栏杆", "扶手", "基座", "地板", "台阶", "檐",
                 "窗台", "门槛", "踢脚", "桌", "板", "台面", "层板")
    changed = 0

    for s in shapes:
        e = _extent(s)
        if e is None:
            continue
        k = str(s.get("type") or "").lower()
        if k in ("plane", "circle", "disc", "gable_roof"):
            continue
        loc = list(s.get("location") or [0, 0, 0])
        nm = str(s.get("name") or "").lower()

        # 是不是旗子？名字优先，否则看形状。
        # **旗子是"横幅"**：宽度明显大于高度（1.8×1.2 那种近方形的
        # 也算，但门/窗是竖长的）。原来只判"有一维很薄"，于是门
        # （厚 0.15）也被当成旗子，被挪到旁边柱子的顶上——
        # 实测"门+细柱"场景门飞到 5.9 米高。
        by_name = any(w in nm for w in _FLAG_WORDS)
        # **没写"旗"字的建筑构件一律不算旗。** 名字里带这些词的东西
        # 是房子的组成部分，不是旗：阳台板 1.4×0.6×0.07、栏杆
        # 1.4×0.06×0.45 都满足"薄+横放"，又挨着阳台柱（细长件被当成
        # 杆），四件阳台构件被挪到柱顶、架子整个散掉（实测）。
        if not by_name and any(w in nm for w in _NOT_FLAG):
            continue
        dims = sorted(e)                       # 半宽，从小到大
        thin_ok = dims[0] < dims[1] * 0.35     # 确实很薄
        # 竖直方向（e[2]）不能是竖直最长的那个维度——门是竖长的
        upright = e[2] >= max(e[0], e[1]) * 0.8
        if not by_name and (not thin_ok or upright):
            continue
        # 名字说是旗子也要是个薄片，不能是方块
        if by_name and e[2] > max(e[0], e[1]) * 3.0:
            continue
        # **没名字的件必须真的是"横着的旗面"。**
        # 实测两层楼旁边两棵景观树（cylinder 0.09×0.09×0.7 + 球），
        # 球被当成旗子吸到树干顶上，渲出来两棵树变成了"旗杆"。球
        # 在 `thin_ok` 里是过不去的（三轴相等），过不去的是**薄片
        # 但高度大于宽度**的那些——加一条"不带名字要求宽 ≥ 高"，
        # 把树干、柱子、细高的装饰件全挡在外面。
        # 真的旗子几乎总是 宽 > 高 或接近方形（1.8×1.2 那种）。
        if not by_name and e[0] < e[2] * 0.8:
            continue

        # 找最近的一根杆子（水平距离）
        best = None
        for p, pe, pl in poles:
            if p is s:
                continue
            dxy = ((loc[0] - pl[0]) ** 2 + (loc[1] - pl[1]) ** 2) ** 0.5
            # 水平上要挨得近：不到杆高的一半
            if dxy > pe[2] * 0.6:
                continue
            if best is None or dxy < best[0]:
                best = (dxy, p, pe, pl)
        if best is None:
            continue

        _d, _p, pe, pl = best
        pole_top = pl[2] + pe[2]
        # 旗子挂在**杆顶偏下半个旗高**的位置，顶边和杆顶齐平
        want_z = pole_top - e[2]
        # 已经差不多对了就不动
        if abs(loc[2] - want_z) <= max(0.05, pe[2] * 0.02):
            continue
        # 水平方向：贴到杆子旁边，不穿过杆
        _ox = loc[0] - pl[0]
        _oy = loc[1] - pl[1]
        _len = (_ox ** 2 + _oy ** 2) ** 0.5
        if _len < 1e-6:
            # 正好在杆心：往 +X 挪出去（旗子本来就该挂在一侧）
            new_x, new_y = pl[0] + pe[0] + e[0] * 0.9, pl[1]
        else:
            new_x = pl[0] + _ox / _len * (pe[0] + e[0] * 0.9)
            new_y = pl[1] + _oy / _len * (pe[0] + e[0] * 0.9)
        s["location"] = [round(new_x, 4), round(new_y, 4), round(want_z, 4)]
        changed += 1
    return changed


def attach_wall_pieces(shapes, max_gap=2.5):
    """把**贴在墙上的小件**吸回墙面。

    ## 为什么需要
    实测"建一栋两层小楼，带阳台"（model_184）：主控给了一个
    `frame` 2×0.12×2（窗框），位置在 z=8.0、y=1.8 —— 而屋身只到
    z=6、y 方向最远 3。于是它悬在屋顶后上方的空中，渲出来是
    "天上飘着个方框"。

    主控知道"窗框要贴墙"，但它把"哪面墙、墙多高"算错了。这类件
    的特征很明显：**薄片（贴面的那一维最薄）+ 离某块大墙面很近**。

    ## 判据（三条同时成立才动）
      1. 薄片：最薄维 < 次薄维的 30%
      2. 附近有一块**大块**（体积是它的 20 倍以上）
      3. 它现在**没贴着**任何面（离最近的大块表面 > 5cm）

    只把它拉到最近的那个表面上，不改变贴墙方向以外的坐标——
    上下左右那个位置是主控的本意，别替它改。

    返回改过的件数。
    """
    if len(shapes) < 2:
        return 0

    items = []
    for s in shapes:
        e = _extent(s)
        if e is None:
            continue
        items.append((s, e, list(s.get("location") or [0, 0, 0])))
    if len(items) < 2:
        return 0

    def _vol(e):
        return e[0] * e[1] * e[2]

    # **必须有明显的宿主，否则不做事。**
    # 这条函数的前提是"有一栋房子，零星几件东西算错了落点"。而
    # 厨房、客厅这类**密集室内场景**里，最大件只是 4.2 米的墙板，
    # 第二大件是同量级的台面（比值 1.38），根本不存在宿主——于是
    # 每一件薄片都能找到另一件"大 20 倍"的邻居，71 件橱柜台面被
    # 一个个拍到地上（实测，渲出来整个厨房塌成一堆）。
    # 真·房子的屋身体积至少是第二名的好几倍。
    _vols = sorted((_vol(e) for _s, e, _l in items), reverse=True)
    if len(_vols) < 2 or _vols[0] < _vols[1] * 2.0:
        return 0

    # **屋顶/锥顶不算"墙"。** 它们是盖在屋身上的坡面，把窗框吸到
    # 屋顶侧面毫无意义（那是屋檐下的斜面）。实测两层楼的悬空窗框
    # 正好落在屋顶的竖向范围内，会被吸到屋顶侧面而不是墙上。
    _NOT_WALL = {"gable_roof", "roof", "cone", "pyramid", "arch"}

    changed = 0
    for i, (s, e, loc) in enumerate(items):
        dims = sorted(e)
        # 必须是薄片
        if dims[0] > dims[1] * 0.30:
            continue
        # **薄的那一维必须是水平方向。** 贴在墙上的门/窗/板是"薄在
        # 进深或宽度、竖直方向有高度"；而台面、隔板、地毯是"薄在
        # 高度"的**水平薄板**。不区分的话，厨房场景里 71 件橱柜台面
        # 全被当成墙面件，从上方压到地面——整个厨房塌成一堆（实测）。
        if e[2] <= dims[0] * 1.05:
            continue
        k = str(s.get("type") or "").lower()
        if k in ("plane", "circle", "disc"):
            continue
        my_vol = _vol(e)
        if my_vol <= 0:
            continue

        # 找最近的大块（体积比它大 20 倍以上）
        best = None        # (缝宽, s2, e2, l2, gaps)   —— 贴墙
        best_top = None    # (顶面高度, s2, e2, l2)    —— 压顶
        touched = False    # 已经贴着某个大块，别再动
        for j, (s2, e2, l2) in enumerate(items):
            if i == j:
                continue
            if _vol(e2) < my_vol * 20.0:
                continue
            _k2 = str(s2.get("type") or "").lower()
            if _k2 in _NOT_WALL and not (
                    # 屋顶可以当"顶面"用（悬空件压到屋顶上），
                    # 但不当"墙面"用。
                    abs(loc[0] - l2[0]) <= (e[0] + e2[0])
                    and abs(loc[1] - l2[1]) <= (e[1] + e2[1])):
                continue
            if "roof" in str(s2.get("name") or "").lower() and (
                    abs(loc[0] - l2[0]) > (e[0] + e2[0])
                    or abs(loc[1] - l2[1]) > (e[1] + e2[1])):
                continue
            gaps = [
                abs(loc[0] - l2[0]) - (e[0] + e2[0]),
                abs(loc[1] - l2[1]) - (e[1] + e2[1]),
                abs(loc[2] - l2[2]) - (e[2] + e2[2]),
            ]
            # 有几个轴已经在人家范围内（gap <= 0 表示那一轴重叠）
            inside = sum(1 for g in gaps if g <= 0.0)
            if inside < 2:
                continue
            # **竖直方向必须真的重叠。** 否则"窗框贴墙"会挑中屋顶
            # （屋顶大、离得也不远），然后被拉到屋顶底面下——实测门
            # 从 z=1.1 被挪到 4.9、窗从 4.5 挪到 5.3。墙是竖直的，
            # 贴墙件的竖向范围必须落在墙的竖向范围里。
            #
            # 例外：**整块飘在大块正上方的薄片**——那是"悬在屋顶上空
            # 的窗框"，压到顶面比留着飞强。实测 model_184 的 18_frame
            # 在 z=8，屋身只到 z=6。
            #
            # 但这条**只能给竖直薄片用**。台面也是"水平完全在柜子范围
            # 内"，套上这条就被压到柜子顶面、层层塌下来（厨房实测）。
            #
            # 而且必须**参与比较**而不是立刻改：人字形屋顶从外面看
            # 只到 z=5.5（`_extent` 给的是 `depth` 的一半），它和屋身
            # 都在窗框正下方，谁先被遍历到就归谁。要挑**顶面最高的**
            # 那个，否则窗框被压在屋身上方、陷进屋顶里（实测）。
            #
            # 判"在不在上方"用**底面 vs 大块中心**，不看 gap_z 的正负：
            # 窗框悬在屋顶上方时，gap_z 可能因为屋顶厚度而是 -0.2
            # （轻微重叠），按 >0 判会被当成"贴墙"而漏掉。
            #
            # 但**水平方向必须是真正重叠**（三轴都 <= 0 才叫"正上方"）。
            # 贴在外墙立面上的窗，y 方向本来就露在大块外面（gap_y>0），
            # 若只比 z 就会被误判成"悬在墙顶"，从二楼压到一楼
            # （实测 11 扇窗被上下挪了 0.65 米）。
            # 判"在不在上方"必须用**底面高于大块顶面**，不能用大块中心：
            # 二楼窗户（底面 2.17）嵌在一楼墙（中心 1.5、顶面 3.0）的
            # 立面上，用中心比会判成"在上方"，然后被压到屋顶上
            # （实测四扇二楼窗从 2.72 被拉到 3.55）。
            _upright = e[2] > max(e[0], e[1]) * 0.5
            _above = ((loc[2] - e[2]) >= l2[2] + e2[2]
                      and gaps[0] <= 0.0 and gaps[1] <= 0.0)
            # **地面/地板不是"顶面"。** 一块 5.5×4.5×0.12 的地板，
            # 顶面只有 0.12，水平投影却盖住整栋楼——所有贴墙的窗户
            # 都"悬在它上方"，于是被压到地板上（实测 11 扇窗从二楼
            # 掉到一楼、一楼升到二楼）。大块必须**有厚度**才谈得上
            # 顶面，扁到只剩一块板的都不算。
            _flat = e2[2] <= max(e2[0], e2[1]) * 0.10
            if _upright and _above and not _flat:
                _top = l2[2] + e2[2]
                if best_top is None or _top > best_top[0]:
                    best_top = (_top, s2, e2, l2)
                continue
            if gaps[2] > 0.0:
                continue
            # **贴面方向 = 唯一那个 gap > 0 的轴。**
            # 不能用 max(gaps)：门/窗贴在墙面上时，y 方向是 -0.025
            # （嵌进去一点），而 z 方向离屋身上表面有 2 米——取 max
            # 就会把它们当成"悬在顶上"，门被挪到 z=4.9（实测）。
            # 只有**恰好一个轴**在外面时才谈得上"贴面"。
            outs = [g for g in gaps if g > 0.0]
            # **三轴全 <= 0 = 整个嵌在这个大块里**，它本来就在位，
            # 别再拿它去凑别的东西。原来长度为 0 时直接 continue，
            # 于是嵌在墙里的窗反而去找楼梯的侧面，被推出去 0.34 米
            # （实测窗从 y=-1.52 到 -1.86）。
            if not outs:
                touched = True
                break
            if len(outs) != 1:
                continue
            gap = outs[0]
            # 贴面轴必须是**水平方向**（墙面），不是 z。
            # 挂在顶面下方的"贴顶件"属于另一类问题，这里不管。
            if gaps.index(gap) == 2:
                continue
            # 离这个面**几乎没有缝**：说明它本来就是贴着这块的，
            # 不许再去别处找。原来这里是 `continue` 跳过这个候选，
            # 结果窗户贴着屋身前墙时被跳过，转而去贴更深的二层楼板，
            # 从 y=-1.52 被推到 -1.86，脱离墙面 0.34 米（实测）。
            if gap <= 0.05:
                touched = True
                break
            # 绝对上限。原来乘的是大块的最大边长，6 米的墙能容忍
            # 7.2 米——整个房间里的东西都会被判定成"贴这面墙"。
            if gap > max_gap:
                continue                     # 太远，不是"贴墙"
            if best is None or gap < best[0]:
                best = (gap, s2, e2, l2, gaps)
        if touched:
            continue                     # 已经贴在某个大块上，不动
        # 压顶优先：能压到屋顶上就别挂在墙边
        if best_top is not None:
            _top, _b, be, bl = best_top
            new_loc = list(loc)
            new_loc[2] = _top + e[2]
        elif best is not None:
            _gap, _b, be, bl, _gaps = best
            # 贴面方向就是上面找到的那个唯一在外面的轴，直接用它
            ax = next(k for k, g in enumerate(_gaps) if g > 0.0)
            sign = 1.0 if loc[ax] >= bl[ax] else -1.0
            new_loc = list(loc)
            new_loc[ax] = bl[ax] + sign * (be[ax] + e[ax])
        else:
            continue
        s["location"] = [round(v, 4) for v in new_loc]
        loc[:] = new_loc
        changed += 1
    return changed


def snap_to_ground(shapes, max_gap=0.08):
    """把明显悬空的件往下贴到它正下方的东西上。

    实测卡通小孩：腿只到 z=0.42，鞋在 z=0.045（顶面 0.0825），
    中间**空出 0.34 米**，渲出来两只鞋飘在腿下面。
    主控把"腿的总高"和"鞋的落点"分开算，对不上是常态。

    只处理小缝（默认 8cm 以内）：
      - 大于这个距离说明结构本来就错（比如腿少了一截），
        硬吸下去会把比例搞乱，宁可留着让人看出问题
      - 贴地时保持"底面接触"，即 z 减去两者之间的竖直空隙
    """
    if len(shapes) < 2:
        return 0
    items = []
    for s in shapes:
        e = _extent(s)
        if not e:
            continue
        loc = list(s.get("location") or [0, 0, 0])
        items.append((s, loc, e))
    if not items:
        return 0

    # 谁在谁下面：按底面从低到高排，上面的件去找下面最近的支撑
    items.sort(key=lambda it: it[1][2] - it[2][2])
    fixed = 0
    for i, (s, loc, e) in enumerate(items):
        # 已经在最底下的不管（它就该贴地）
        if loc[2] - e[2] <= 0.02:
            continue
        best = None
        for j, (s2, loc2, e2) in enumerate(items):
            if i == j:
                continue
            top = loc2[2] + e2[2]
            gap = (loc[2] - e[2]) - top
            if gap <= 0.001 or gap > max_gap:
                continue
            # 水平方向要真的在它上面，否则"吸下去"是穿模
            if abs(loc[0] - loc2[0]) > (e[0] + e2[0]) * 1.05:
                continue
            if abs(loc[1] - loc2[1]) > (e[1] + e2[1]) * 1.05:
                continue
            if best is None or gap < best[0]:
                best = (gap, top)
        if best is None:
            continue
        gap, top = best
        s["location"] = [loc[0], loc[1], round(top + e[2], 4)]
        fixed += 1
    return fixed


def separate(shapes, rounds=12):
    """把重叠的物体推开。就地修改 shapes 里的 location。

    返回被移动过的物体数。

    两种情况下**不动**：
      - 物体数少于 MIN_OBJECTS：小规模组装，重叠多半是有意的
      - 是组装体（含结构件，或是一尊人物/雕像）
    """
    if len(shapes) < MIN_OBJECTS or _is_assembly(shapes):
        return 0

    items = []
    for s in shapes:
        ext = _extent(s)
        if ext is None:
            continue
        loc = list(s.get("location") or [0, 0, 0])
        items.append({"shape": s, "loc": loc, "ext": ext,
                      "vol": ext[0] * ext[1] * ext[2]})

    # 大的先放，小的让路
    items.sort(key=lambda it: -it["vol"])

    moved = set()
    _glued = set()      # 已经贴好面的薄件，不许再推
    for _ in range(rounds):
        changed = False
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                if id(a["shape"]) in _glued or id(b["shape"]) in _glued:
                    continue
                # 只有"已经定下来的"去推后来的：i 的序号小于 j 表示 i 先摆
                ox, oy, oz = _overlap(a["loc"], a["ext"], b["loc"], b["ext"])
                if ox <= 0 or oy <= 0 or oz <= 0:
                    continue

                # **贴在墙面上的薄片不算"重叠"。**
                # 主控摆窗户时把尺寸给得比开口大，窗中心压在墙面上
                # （实测 x=3.03、墙到 3.0、窗半宽 0.6 → 嵌入 0.57 米）。
                # 按"消除重叠"推出去，四扇窗就整块飞到房子外面
                # （render_53 右侧那四片）。贴面的薄件本来就该嵌进去一点：
                # 它最薄的那一维（厚度方向）贴到墙面上，其余两维的重叠
                # **保留**——那是"窗比墙厚/窗比洞口宽"，不是布局错误。
                # **注意：这里必须用 sorted([a, b], key=...)，
                # 不能写 sorted((a, b), key=...)。** a/b 是 dict，
                # 直接 sorted 会去遍历**键名**（"shape"/"loc"/...），
                # 对字符串排序返回键名列表，ba["vol"] 立刻炸掉。
                ba, bb = sorted([a, b], key=lambda t: t["vol"])
                if bb["vol"] < ba["vol"] * 0.08:
                    _ov = (ox, oy, oz)
                    # ext 是三元组，取最小的两个来判"薄片"
                    _sa, _sb = sorted(bb["ext"])[:2]
                    if _sa < _sb * 0.30:
                        # **贴面轴 = 重叠最浅的轴**，不是"最薄的那一维"。
                        # 侧墙上的窗薄在进深（y），但它和屋身重叠最浅的
                        # 是 x——那才是"贴着哪面墙"的方向。用薄轴会把它
                        # 按 y 推到后墙上去（实测窗从 x=3.03 原地不动、
                        # 位置全错）。
                        _thin = min(range(3), key=lambda k: _ov[k])
                        if _ov[_thin] > 0:
                            _sg = 1.0 if bb["loc"][_thin] >= ba["loc"][_thin] else -1.0
                            bb["loc"][_thin] = ba["loc"][_thin] + _sg * ba["ext"][_thin]
                            bb["shape"]["location"] = [round(v, 4)
                                                       for v in bb["loc"]]
                            moved.add(id(bb["shape"]))
                            # **钉死：这块已经贴好了，后面任何一轮都不许再推。**
                            # 原来只 continue 出内层循环，下一轮又检测到
                            # "窗和墙还重叠 0.6 米"（因为窗本来就比墙厚），
                            # 再推一次，从 3.0 推到 3.62——贴面变成推出
                            # 0.62 米（实测）。贴面件的横向重叠是设计意图。
                            _glued.add(id(bb["shape"]))
                            changed = True
                            continue

                # 沿穿透最浅的轴推，位移最小
                axis = min(range(3), key=lambda k: (ox, oy, oz)[k])
                pen = (ox, oy, oz)[axis]
                sign = 1.0 if b["loc"][axis] >= a["loc"][axis] else -1.0
                shift = pen + MIN_GAP

                # 别推得太离谱——超了就换另一个轴
                for alt in sorted(range(3), key=lambda k: (ox, oy, oz)[k]):
                    alt_pen = (ox, oy, oz)[alt]
                    if alt_pen > 0 and alt_pen + MIN_GAP <= MAX_SHIFT:
                        axis, pen = alt, alt_pen
                        sign = 1.0 if b["loc"][axis] >= a["loc"][axis] else -1.0
                        shift = pen + MIN_GAP
                        break

                b["loc"][axis] += sign * shift
                # 别推穿地面
                if axis == 2 and b["loc"][2] - b["ext"][2] < 0:
                    b["loc"][2] = b["ext"][2]
                b["shape"]["location"] = [round(v, 4) for v in b["loc"]]
                moved.add(id(b["shape"]))
                changed = True
        if not changed:
            break

    return len(moved)


def count_overlaps(shapes):
    boxes = []
    for s in shapes:
        ext = _extent(s)
        if ext:
            boxes.append((list(s.get("location") or [0, 0, 0]), ext))
    n = 0
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            ox, oy, oz = _overlap(*boxes[i], *boxes[j])
            if ox > 0.05 and oy > 0.05 and oz > 0.05:
                n += 1
    return n


# ---- 关节球 ----
# 主控摆四肢时是**平移**而不是旋转：跑步的人大腿立在 z=0.72，
# 小腿被水平挪到 y=-0.30 还在 z=0.32。两截在竖直方向上正好相接
# （大腿底 0.51 / 小腿顶 0.52），但水平错开 0.17 米——管线断开。
#
# 之前试过"把细的一截吸到粗的中轴线上"，实测把人揉烂：姿势本身
# 是对的（腿就是该往前伸），错的是**拐点没有关节**。
# 所以正确的做法不是纠正姿势，是**在拐点补一颗球**把两截接住。
#
# 只在 `is_figure()` 成立时跑；补的球用细件的颜色，半径取细件半径。
MAX_JOINT_FILL = 8        # 最多补 8 个，防止把场景填成葡萄串
_JOINT_TAG = "关节"
# 补球门限：包围盒最近距离落在这个区间才补。
# 下限不是 0 —— 重叠件之间当然没有缝，补球只会多一颗挂件；
# 1.2cm 以内的缝渲染上根本看不出来，也算已连着。
_MIN_JOINT_GAP = 0.012
_MAX_JOINT_GAP = 0.06


def add_joint_spheres(shapes):
    """在四肢两截之间的**真实断口**补球。

    只看一条几何事实：两个包围盒的**最近距离在 1.2~6cm**。
    重叠的算连着（不管），太远的补不了（补出来是悬空的球）。

    光有"近"还不够——平行摆着的胳膊和躯干也近，但它们本来就没有
    关节。所以再加两条语义约束：

      1. 至少一方是**细长件**（四肢）。两根粗件之间不会凭空长关节。
      2. 缝隙必须出现在**细长件的长轴方向**上；或者粗件那一侧
         有个端点包住了它（肩/髋的真实拐点）。

    这两条把"左右大腿""小臂贴躯干""脚配鼻子"全部挡在外面。
    """
    if not is_figure(shapes):
        return 0

    items = []
    for s in shapes:
        e = _extent(s)
        if not e:
            continue
        # 五官不参与：脸往前伸，鼻/嘴/眉常常正好"贴"着胸或手。
        if _face_kind(s):
            continue
        # 上一轮补的球不能再被当成零件——实测机器人头顶长出一个圆顶。
        if str(s.get("name") or "") == _JOINT_TAG:
            continue
        hx, hy, hz = e
        elong = max(e) / max(sorted(e)[1], 1e-6)
        items.append({
            "s": s, "e": e, "l": list(s.get("location") or [0, 0, 0]),
            "thin": min(hx, hz),
            "limb": elong >= 2.0 and min(e) >= 0.030,
        })
    if len(items) < 4:
        return 0
    limbs = [it for it in items if it["limb"]]
    if not limbs:
        return 0

    def bnd(it):
        e, l = it["e"], it["l"]
        return [(l[0] - e[0], l[0] + e[0]),
                (l[1] - e[1], l[1] + e[1]),
                (l[2] - e[2], l[2] + e[2])]

    def gaps(a, b):
        ba, bb = bnd(a), bnd(b)
        return [max(ba[k][0], bb[k][0]) - min(ba[k][1], bb[k][1])
                for k in range(3)]

    def dist(a, b):
        return sum(max(0.0, v) ** 2 for v in gaps(a, b)) ** 0.5

    def join_point(a, b):
        """缝隙中点。沿分开最大的那一轴取两件相对面的中点。"""
        ba, bb = bnd(a), bnd(b)
        g = gaps(a, b)
        axis = max(range(3), key=lambda k: g[k])
        p = [0.0, 0.0, 0.0]
        if ba[axis][1] < bb[axis][0]:
            p[axis] = (ba[axis][1] + bb[axis][0]) / 2.0
        elif bb[axis][1] < ba[axis][0]:
            p[axis] = (bb[axis][1] + ba[axis][0]) / 2.0
        else:
            p[axis] = (ba[axis][0] + ba[axis][1]) / 2.0
        for k in range(3):
            if k == axis:
                continue
            lo = max(ba[k][0], bb[k][0])
            hi = min(ba[k][1], bb[k][1])
            p[k] = (lo + hi) / 2.0 if hi > lo else (ba[k][0] + ba[k][1]) / 2.0
        return p, axis

    def buried(p, skip):
        for o in items:
            if o in skip:
                continue
            oe, ol = o["e"], o["l"]
            if all(abs(p[k] - ol[k]) < oe[k] * 0.98 for k in range(3)):
                return True
        return False

    # 头区域不补：实测补在脖子两侧像长了两个瘤。
    zb = min(it["l"][2] - it["e"][2] for it in items)
    zt = max(it["l"][2] + it["e"][2] for it in items)
    head_lo = zb + (zt - zb) * 0.80

    added = 0
    taken = set()
    for a in limbs:
        if added >= MAX_JOINT_FILL:
            break
        if a["thin"] <= 0.006:
            continue
        la = a["e"].index(max(a["e"]))
        ba = bnd(a)
        best = None
        best_d = None
        for b in items:
            if b is a:
                continue
            d = dist(a, b)
            if not (_MIN_JOINT_GAP <= d <= _MAX_JOINT_GAP):
                continue
            g = gaps(a, b)
            if max(g) <= 0:
                continue                       # 插在一起，不用补
            bb = bnd(b)
            # 缝隙必须真的出现在**长轴方向的端面**上：
            #   1) 长轴方向确实分开（沿杆断开）
            #   2) 且另两轴**至少一轴重叠**（两截真的对齐在同一根链上）
            # 实测 b4d211ff：胳膊 z=[0.59,0.95] 与脖子 z=[1.03,1.17]
            # —— 沿长轴差 0.02（看起来"接上了"），可是它在 x 上偏了
            # 0.11 米，根本不是同一根链。加条件 2 就挡住了。
            along = g[la] > 0.001
            if along:
                ox = min(ba[0][1], bb[0][1]) - max(ba[0][0], bb[0][0])
                oy = min(ba[1][1], bb[1][1]) - max(ba[1][0], bb[1][0])
                if max(ox, oy) <= 0.002:
                    continue
            else:
                # 缝隙不在长轴上，那这条杆只能是**横着挂在粗件旁**
                # （肩、髋）。判断方法：杆在长轴上的范围**基本落在
                # 粗件范围里**（整根贴着边），而不是远远伸出去。
                # 实测机器人：胳膊 z=[0.37,0.87]、躯干 z=[0.25,0.85]
                # —— 整条都在躯干高度内，只差 x 方向 2cm，是真肩。
                if ba[la][0] < bb[la][0] - 0.02:
                    continue
                if ba[la][1] > bb[la][1] + 0.02:
                    continue
            # 平行细杆之间：两根都在同一高度并排，不算关节。
            # 实测站立的人：左右大腿相距 3cm，若按距离判据会补出
            # 胯下一颗横着的球。
            if b["limb"]:
                lb = b["e"].index(max(b["e"]))
                if g[la] <= 0.001 and g[lb] <= 0.001:
                    continue
            if a["l"][2] > head_lo and b["l"][2] > head_lo:
                continue
            if best_d is None or d < best_d:
                best_d, best = d, b
        if best is None:
            continue
        p, axis = join_point(a, best)
        spot = (round(p[0], 2), round(p[1], 2), round(p[2], 2))
        if spot in taken or buried(p, (a, best)):
            continue
        taken.add(spot)
        thin = a["thin"]
        jr = round(min(max(thin * 0.95, best_d * 0.75), thin * 1.3), 4)
        jc = list(best["s"].get("color") or a["s"].get("color")
                  or [0.8, 0.7, 0.6])
        shapes.append({
            "type": "sphere", "radius": jr,
            "width": round(jr * 2.0, 4), "height": round(jr * 2.0, 4),
            "depth": round(jr * 2.0, 4),
            "location": [round(p[0], 4), round(p[1], 4), round(p[2], 4)],
            "rotation": [0, 0, 0], "color": jc, "name": _JOINT_TAG,
        })
        added += 1

    return added


# 五官关键词。主控写 "左眼"/"eye"/"瞳孔"/"鼻子"/"mouth"…
_FACE_WORDS = ("眼", "眼睛", "eye", "pupil", "瞳", "iris",
               "鼻", "nose", "嘴", "口", "mouth", "lip",
               "眉", "brow", "eyebrow", "耳", "ear")
# "下巴/下颌/脸"这类词**不是五官**，但常被主控做成一个大球，
# 渲染出来像个巨大的第三只眼或大嘴。识别出来单独缩。
_JAW_WORDS = ("下巴", "下颌", "下颚", "jaw", "chin")
# 五官相对**头半径**的合理尺寸（直径 / 头直径）。
# 实测主控给眼睛的半径和头差不多（0.1 vs 0.115），渲出来两只
# 巨大的黑球糊在脸上，完全不像人。
_FACE_RATIO = {
    # 眼睛 0.22 是"卡通"的尺寸（大眼萌）。写实人头要小得多：
    # 人眼直径大约是头宽的 1/5，换算到"直径/头直径"约 0.10。
    # 0.22 渲出来像戴了墨镜——实测头像两只大黑球占了半张脸。
    "眼": 0.13, "eye": 0.13, "pupil": 0.13, "瞳": 0.13, "iris": 0.13,
    "鼻": 0.10, "nose": 0.10,
    "嘴": 0.12, "mouth": 0.12, "口": 0.12, "lip": 0.12,
    # 眉毛是**横向长条**，按"最大边 = 头直径 × 比例"缩会缩得不够，
    # 实测渲出来两块棕色砖压在眼睛上。给 0.11，比眼睛还小一档。
    "眉": 0.11, "brow": 0.11, "eyebrow": 0.11,
    "耳": 0.20, "ear": 0.20,
}


def _name_of(s):
    return str(s.get("name") or s.get("title") or "").lower()


def _face_kind(s):
    """这个物体是不是五官？返回命中的类别词。

    注意**瞳孔和眼白都是 eye**：主控常把一只眼做成两个球（白眼球 +
    黑瞳孔）。两者尺寸必须拉开，否则渲出来是两块同样大的球互相遮挡，
    只剩一圈白边——实测卡通人物的眼睛就是两道白色月牙。
    """
    n = _name_of(s)
    for w in _FACE_WORDS:
        if w in n:
            return "eye" if w in ("眼", "眼睛", "eye", "pupil", "瞳", "iris") \
                else "nose" if w in ("鼻", "nose") \
                else "mouth" if w in ("嘴", "口", "mouth", "lip") \
                else "ear" if w in ("耳", "ear") else "brow"
    return ""


def _pair_has_pupil(shapes, s, head_r):
    """这只球所在的那对眼睛里，有没有名字叫"瞳孔"的层。

    用来区分两种画法：写实（白眼珠+黑瞳孔，瞳孔有名字）和
    卡通（黑眼珠+白高光，高光没名字）。只看名字，不看颜色——
    两种画法里的白球 RGB 完全一样。
    """
    sloc = list(s.get("location") or [0, 0, 0])
    for o in shapes:
        if o is s or _face_kind(o) != "eye":
            continue
        oloc = list(o.get("location") or [0, 0, 0])
        d = sum((sloc[i] - oloc[i]) ** 2 for i in range(3)) ** 0.5
        if d > head_r * 0.5:
            continue
        if any(w in _name_of(o) for w in ("瞳孔", "瞳", "pupil", "iris")):
            return True
    return False


# 镜框类：环形，不是"眼珠"。判白眼珠/高光时不能拿它当深色眼珠。
_RING_KINDS = {"torus", "ring", "washer", "polygon_ring"}


def _white_is_glint(shapes, s, head_r):
    """这颗**白球**是卡通画法里的小高光，还是写实画法的眼白？

    白球的 RGB 在两种画法里完全一样，名字又常常没有，只能比大小：
      - 写实：白眼珠大、黑瞳孔小 → 白球**比深色球大**
      - 卡通：黑眼珠大、白高光小 → 白球**不比深色球大**
    实测卡通小孩：白 0.084 / 黑 0.048，旧逻辑只看名字判不出瞳孔层，
    把眼白当成高光缩掉一半，渲出来只剩两个黑点。
    """
    if _pair_has_pupil(shapes, s, head_r):
        return False           # 有名字的瞳孔层 → 写实画法，白球是眼白
    sloc = list(s.get("location") or [0, 0, 0])
    mine = max(_extent(s) or (0,))
    for o in shapes:
        if o is s or (o.get("type") or "") in _RING_KINDS:
            continue
        oloc = list(o.get("location") or [0, 0, 0])
        d = sum((sloc[i] - oloc[i]) ** 2 for i in range(3)) ** 0.5
        # 0.45 头半径：同眼的珠子相距 ~0.1r，左右眼相距 ~0.7r
        if d > head_r * 0.45:
            continue
        c = o.get("color") or [1, 1, 1]
        try:
            lum = sum(float(v) for v in c[:3]) / 3.0
        except (TypeError, ValueError):
            continue
        if lum >= 0.7:
            continue           # 也是白球，不是"眼珠"
        if max(_extent(o) or (0,)) >= mine * 0.95:
            return True        # 深色球不比它小 → 白的是眼里的亮点
    return False


def _is_pupil(s):
    """是不是"瞳孔/虹膜"这一层（眼睛的内圈）。

    主控写名字时用 "瞳孔"/"pupil"/"iris"；不写名字时只能靠**颜色**
    判——瞳孔总是比眼白深得多。两条都认，任意一条成立就算。
    """
    n = _name_of(s)
    if any(w in n for w in ("瞳孔", "瞳", "pupil", "iris")):
        return True
    if _face_kind(s) == "eye":
        c = s.get("color") or [1, 1, 1]
        try:
            return sum(float(v) for v in c[:3]) / 3.0 < 0.35
        except (TypeError, ValueError):
            return False
    return False


def _guess_face(head, shapes):
    """名字里没有五官词时，按几何位置猜。

    实测主控**多数情况下不写 name**，物体会被叫成 "00_sphere"，
    靠名字识别五官等于什么也不做。但五官的几何特征很稳定：
      - 都在头球**前半边**（相机看的那一侧）
      - 都比头小得多
      - 成对出现（眼睛、耳朵）或在中轴线上（鼻子、嘴）
    这里只圈"候选"，具体缩多少仍走 fix_face 的比例表。
    """
    head_r = max(_extent(head) or (0,))
    if head_r <= 0:
        return []
    hloc = list(head.get("location") or [0, 0, 0])
    out = []
    for s in shapes:
        if s is head:
            continue
        e = _extent(s)
        if not e:
            continue
        r = max(e)
        # 明显比头小、又贴着头的，才可能是五官
        if not (0.08 * head_r <= r <= 0.9 * head_r):
            continue
        loc = list(s.get("location") or [0, 0, 0])
        d = sum((loc[i] - hloc[i]) ** 2 for i in range(3)) ** 0.5
        if d <= head_r * 1.6:
            out.append(s)
    return out


def fix_face(shapes):
    """把五官缩到合理的比例，并贴到头面外侧。

    提示词里写了具体数值（眼睛半径 0.022、头半径 0.115），主控**照样**
    给了 0.1 —— 它算不准这类相对比例。所以最后在代码里兜一道：
    找到最大的球当头，把五官缩到头部直径的 0.16~0.26，并沿
    "头心 → 五官"的方向推到头面之外。

    识别五官有两条路：名字里带"眼/鼻/嘴"（主控愿意写 name 时），
    否则按几何猜（贴着头、比头小一截的零件）。实测主控**多数时候
    不写 name**，只有几何这条路能兜住。

    返回改动过的物体数。
    """
    heads = [s for s in shapes
             if (s.get("type") or "") in ("sphere", "ico_sphere")
             and not _face_kind(s)]
    if not heads:
        return 0
    head = max(heads, key=lambda s: max(_extent(s) or (0,)))
    head_r = max(_extent(head) or (0,))
    if head_r <= 0:
        return 0

    # 只在**头像/头部特写**上做：头是绝对主体，其它零件都小得多。
    # 否则全身人像里手、脚、关节球也贴着躯干、比头小，会被误缩成
    # "眼睛"，一个人变成一堆小珠子。
    others = [s for s in shapes if s is not head and _extent(s)]
    if not others:
        return 0
    # 全身像里**躯干永远比头大**，不能拿"有东西比头大"当作"不是人"。
    # 实测坐姿/站立的人：这条恒成立，于是整个函数直接返回 0，眼睛
    # 一直保持和头一样大，渲出来像戴了副墨镜。改成：比头大只说明
    # **不是头像特写**（下面走严格模式，只认名字/正前方成对这两条
    # 强证据），只要整体能判成"一个人"就继续修。
    figure = is_figure(shapes)
    biggest_other = max(max(_extent(s)) for s in others)
    strict = biggest_other > head_r * 0.9
    if strict and not figure:
        return 0          # 有比头还大的东西，又不是人 → 场景/机械，不碰
    # 零件太多时通常不是头像。但不能只看数量——卡通小人 27 件、也
    # 有头有五官，实测被这一条整体跳过，眼睛还是和头一样大。
    # 用 _is_figure 收窄：只有"零件多且铺得很开"才是场景。
    if len(others) > 14 and not figure:
        return 0

    # 名字认出来的优先
    named = [s for s in others if _face_kind(s)]
    if named:
        candidates = named
    else:
        # 几何猜必须有"正前方成对"这个强特征。
        # 实测机器人也被当成头像处理：肩关节/轮轴是同样大小的球，
        # 贴在身体两侧，缩完之后机器人是一堆小珠子。人头和机器人的
        # 区别是——人脸的零件集中在**前脸**、而且左右成对。
        hloc = list(head.get("location") or [0, 0, 0])
        cand = [s for s in _guess_face(head, shapes) if not _face_kind(s)]
        front = []
        for s in cand:
            loc = list(s.get("location") or [0, 0, 0])
            # "前方"：相机在 -Y 侧，前脸就是 y 比头心更小的那一半
            if loc[1] < hloc[1] - head_r * 0.25:
                front.append(s)
        # 左右成对：x 有正有负，且两边数量相当
        left = sum(1 for s in front
                   if (s.get("location") or [0])[0] < hloc[0] - head_r * 0.08)
        right = sum(1 for s in front
                    if (s.get("location") or [0])[0] > hloc[0] + head_r * 0.08)
        if len(front) < 4 or left < 1 or right < 1:
            return 0
        candidates = front

    hloc = list(head.get("location") or [0, 0, 0])
    changed = 0

    # 瞳孔 → 眼白 的配对表。
    # 主控把一只眼做成两个球（白眼球 + 黑瞳孔），两球几乎同心。
    # 后面统一把五官推到 head_r*1.02 的球面上时，两者会落在**同一个
    # 位置**互相埋掉，渲出来只剩一圈白边（实测卡通人物是两道白色
    # 月牙，头像是一大圈白 + 一小块偏心的黑）。所以瞳孔要比眼白
    # 再往外推一点点，像贴在眼球表面的虹膜。
    eyes = [s for s in candidates if _face_kind(s) == "eye" and not _is_pupil(s)]
    pupil_out = {}
    for s in candidates:
        if not _is_pupil(s):
            continue
        sloc = list(s.get("location") or [0, 0, 0])
        best = None
        bd = None
        for e in eyes:
            eloc = list(e.get("location") or [0, 0, 0])
            d = sum((sloc[i] - eloc[i]) ** 2 for i in range(3)) ** 0.5
            if bd is None or d < bd:
                bd, best = d, e
        if best is not None and bd is not None and bd <= head_r * 0.5:
            pupil_out[id(s)] = best

    # 下巴/下颌单独处理：它不是五官，但主控常做成一个和脸差不多大的球，
    # 渲出来像一个巨大的粉色第三只眼压在嘴下面。缩到头的 0.35 倍以内，
    # 并推到脸下方一点点，让它像下颌而不是"第二张脸"。
    #
    # 主控**多数不给 name**（实测 spec 里 name 全是 null），所以名字
    # 匹配常常无效，按几何兜底：在脸正下方（z 低于头心）、贴得很近
    # （水平距离 < 头半径）、尺寸在 0.3~0.9 头半径之间的球。
    for s in shapes:
        if s is head:
            continue
        e = _extent(s)
        if not e:
            continue
        sloc = list(s.get("location") or [0, 0, 0])
        dx, dy = sloc[0] - hloc[0], sloc[1] - hloc[1]
        d_flat = (dx * dx + dy * dy) ** 0.5
        nm = _name_of(s)
        by_name = any(w in nm for w in _JAW_WORDS)
        by_geom = (d_flat < head_r * 1.35
                   and sloc[2] < hloc[2] - head_r * 0.30
                   and 0.3 * head_r <= max(e) <= 0.9 * head_r
                   and (s.get("type") or "") in ("sphere", "ico_sphere"))
        if not (by_name or by_geom):
            continue
        cur = max(e)
        want = head_r * 0.35
        if cur > want:
            f = want / cur
            if s.get("radius") is not None:
                s["radius"] = round(float(s["radius"]) * f, 4)
            for k in ("width", "height", "depth"):
                if s.get(k) is not None:
                    s[k] = round(float(s[k]) * f, 4)
            cur = want
        # 位置：正下方、贴着脸，而不是往前顶
        s["location"] = [round(hloc[0] + dx * 0.15, 4),
                         round(hloc[1] - head_r * 0.30, 4),
                         round(hloc[2] - head_r * 0.82, 4)]
        changed += 1

    for s in candidates:
        if s is head:
            continue
        kind = _face_kind(s) or "eye"
        pupil = _is_pupil(s)
        want_d = _FACE_RATIO.get(kind, 0.2) * head_r * 2.0
        if kind == "eye":
            # 一只眼常被做成**两层球**，两种画法：
            #   写实：白眼珠(大) + 黑瞳孔(小)
            #   卡通：黑眼珠(大) + 白色高光(小)
            # 内层名字里带"瞳孔/pupil/iris"的，是写实那种 → 缩到 0.55。
            # 卡通那种内层叫"白光/高光"，不带"瞳"，需要按颜色判：
            # **整只眼没有瞳孔层时**，白色的那颗就是高光 → 缩到 0.5。
            # 不能简单按"白色就缩"——写实头像的白眼珠也是纯白，
            # 减半后眼睛小得像针尖（实测直径 0.011、头直径 0.23）。
            n = _name_of(s)
            named_pupil = any(w in n for w in ("瞳孔", "瞳", "pupil", "iris"))
            if named_pupil:
                want_d *= 0.55
            else:
                c = s.get("color") or [1, 1, 1]
                try:
                    lum = sum(float(v) for v in c[:3]) / 3.0
                except (TypeError, ValueError):
                    lum = 1.0
                # 只有"这一对眼里没有更大的深色眼珠"时，白色才是高光
                if lum >= 0.85 and _white_is_glint(shapes, s, head_r):
                    want_d *= 0.5
        cur = max(_extent(s) or (0,)) * 2.0
        if cur <= 0:
            continue

        if cur > want_d * 1.15:
            f = want_d / cur
            t = s.get("type") or ""
            if s.get("radius") is not None:
                s["radius"] = round(float(s["radius"]) * f, 4)
            # 只缩显式给了的边长。**不要**动 size——
            # size 是"没给其它尺寸时"的兜底，缩它会让 build 阶段
            # 又按 size/2 覆盖掉刚算好的 radius。
            if t in ("sphere", "ico_sphere", "torus", "ring", "cylinder",
                     "cone", "disc", "circle"):
                for k in ("width", "height", "depth"):
                    if s.get(k) is not None:
                        s[k] = round(float(s[k]) * f, 4)
            else:
                for k in ("width", "height", "depth"):
                    if s.get(k) is not None:
                        s[k] = round(float(s[k]) * f, 4)
            changed += 1

        # 眉毛是**扁条**，不是方块。
        # 实测主控给的眉毛是 0.05×0.05×0.05 的立方体，缩完仍是立方体，
        # 渲出来两块棕色小砖压在眼睛上方，比眼睛还抢眼。
        # 真实眉毛：横向比眼睛略宽、竖向很薄。
        # 坐标约定：width→X（横向）、height→Y（前后）、depth→Z（竖直）。
        if kind == "brow" and (s.get("type") or "") == "cube":
            ex = _extent(s) or (0.02, 0.02, 0.02)
            s["width"] = round(ex[0] * 1.25, 4)             # 横向比眼睛略宽
            s["height"] = round(head_r * 0.10, 4)           # 前后薄
            s["depth"] = round(head_r * 0.045, 4)           # 竖向更薄
            # **抬到眼睛上方**。实测站立的人：主控把眉毛放在 z=1.630、
            # 眼睛 z=1.600，只差 0.03 而眉毛本身还有厚度，渲出来
            # 两块棕砖直接压在眼球上。眉毛底边应该在眼睛顶上留条缝。
            # 缝别太大——实测抬到 head_r*0.06 + 眉厚 时，头像的眉毛
            # 飘到额头中间，看着像两条抬头纹。
            brow_z = None
            for e2 in candidates:
                if _face_kind(e2) == "eye":
                    eloc = list(e2.get("location") or [0, 0, 0])
                    ez = eloc[2] + max(_extent(e2) or (0,))
                    if brow_z is None or ez > brow_z:
                        brow_z = ez
            if brow_z is not None:
                loc0 = list(s.get("location") or [0, 0, 0])
                want_z = brow_z + head_r * 0.02 + s["depth"] / 2.0
                if loc0[2] < want_z:
                    s["location"] = [loc0[0], loc0[1], round(want_z, 4)]
            changed += 1

        # 贴到脸外侧：五官中心离头心应该在 0.95~1.0 × 头半径。
        #
        # 原来写的是 0.94r —— 那是**错的**：0.94r 在头球**内部**，
        # 五官中心沉进去半个直径，只露出薄薄一层月牙。实测坐着的人
        # 两只眼是两块深色月牙、卡通人物眼睛是白弧线。
        #
        # 但也不能推太远。试过 head_r + own*0.55（own 是五官自身
        # 半径）：眼睛被推到球面外，瞳孔（另一个独立物体）又按它
        # 自己的尺寸再推一次，两者错开半张脸，看着像斜视。
        # 正确做法：**所有五官用同一个绝对距离** head_r * 1.02，
        # 它们的相对位置就保持主控给的原始布局，只是整体往外挪一点。
        loc = list(s.get("location") or [0, 0, 0])
        dx, dy, dz = loc[0] - hloc[0], loc[1] - hloc[1], loc[2] - hloc[2]
        dist = (dx * dx + dy * dy + dz * dz) ** 0.5
        # 耳朵长在头两侧，贴着头皮即可；其余五官略出球面。
        target = head_r * (0.98 if kind == "ear" else 1.02)
        # 瞳孔额外外推，贴在眼白表面而不是和它同心。
        if pupil and id(s) in pupil_out:
            target += max(_extent(s) or (0.0,))
        if dist > 0.001 and dist < target:
            k = target / dist
            s["location"] = [round(hloc[0] + dx * k, 4),
                             round(hloc[1] + dy * k, 4),
                             round(hloc[2] + dz * k, 4)]
            changed += 1
        elif dist > head_r * 1.35:
            k = (head_r * 1.12) / dist
            s["location"] = [round(hloc[0] + dx * k, 4),
                             round(hloc[1] + dy * k, 4),
                             round(hloc[2] + dz * k, 4)]
            changed += 1
    return changed


# ---------------------------------------------------------------- 熔接保留件
# 体素重构会把**所有**低于体素尺寸的特征抹平。实测把整个卡通小孩熔了：
# 身体从"积木"变成了"粘土"，但眼睛、鼻子、嘴全没了——脸一片白。
# 真实手办流程里眼球、头发、眼镜本来就是**最后单独装上去**的独立件，
# 不参与雕刻。所以熔接时必须把它们挑出来留着。
#
# 挑的判据是"**薄 / 小 / 高对比**"，不是名字——主控多数不写 name：
#   · 五官（fix_face 已经按名字或几何认定过，这里复用同一套）
#   · 尺寸远小于最大件的**细节件**（眼镜框、纽扣、瞳孔）
#   · 薄片（眉毛、嘴、眼白这类压扁的球/方块）
# 反过来说，**大件一定要参与熔接**，否则身体又散回积木。
# 补出来的**关节球**也必须熔进去——它们是焊点，留在外面腿就断成三节。
_FUSE_KEEP_MAX = 0.22       # 全长 / 最大件全长，小于此值视为细节件
_FUSE_KEEP_THIN = 0.30      # 最短边 / 最长边，小于此值视为薄片


def _in_bead_chain(shapes, exts, i):
    """这颗球是不是"一串珠子"中的一颗？

    实测主控会把手臂写成一串球（"上臂球/肘球/小臂球"），熔接时
    这些球被当成"四肢末端的球"保留下来，渲出来是一根糖葫芦。
    真实的末端（手、脚）是**一颗**球，不会是一串。

    判据：附近（距离 < 自身直径 × 1.8）还有 ≥2 颗尺寸相近（0.6~1.7 倍）
    的球，且它们沿一条线排开 —— 那就是在拼肢体，不是端点。
    """
    e = exts[i]
    if not e:
        return False
    # 五官永远不参与这条判断：眼睛/鼻子/嘴本来就会挨得很近，
    # 实测头像的鼻子和嘴会被判成"一串珠子"（它们确实靠得近），
    # 但它们必须保留。
    if _face_kind(shapes[i]):
        return False
    mine = e[-1] / 2.0          # 半径
    loc = list(shapes[i].get("location") or [0, 0, 0])
    near = 0
    for j, o in enumerate(shapes):
        if j == i or exts[j] is None:
            continue
        if (o.get("type") or "").lower() not in ("sphere", "ico_sphere"):
            continue
        oj = exts[j][-1] / 2.0
        if oj <= 0:
            continue
        ratio = oj / mine if mine else 0
        if not (0.6 <= ratio <= 1.7):
            continue
        oloc = list(o.get("location") or [0, 0, 0])
        d = sum((oloc[k] - loc[k]) ** 2 for k in range(3)) ** 0.5
        if d <= (mine + oj) * 1.8:
            near += 1
    return near >= 2


def _is_joint_ball(shapes, exts, i, biggest):
    """这颗球是不是"接在两根杆中间"的关节球？

    人身上的关节球只有一个用途：把两截肢体焊起来，熔接时应该被吃掉。
    区别它和**手/脚端点球**的办法是拓扑，不是名字：

      · 关节：两侧各有一根**细长件**，两根杆的方向大致**相反**（夹角 > 120°）
      · 末端：只有一侧（另一侧是空的）

    用方向叉积判"反向"比夹角稳：两杆都朝下（大腿和小腿在同一侧）
    夹角虽然是 0，叉积也接近 0 —— 那种是同向延伸，不是关节。
    """
    loc = list(shapes[i].get("location") or [0, 0, 0])
    mine = (exts[i][-1] / 2) if exts[i] else 0.0
    if mine <= 0:
        return False
    dirs = []
    for j, o in enumerate(shapes):
        e = exts[j]
        if j == i or e is None:
            continue
        # "细杆"：最长边 ≥ 最短边 2 倍，且不能太短
        if e[-1] < max(biggest * 0.15, mine * 1.5):
            continue
        if e[0] > e[-1] * 0.6:
            continue
        oloc = list(o.get("location") or [0, 0, 0])
        d = [oloc[k] - loc[k] for k in range(3)]
        dist = sum(v * v for v in d) ** 0.5
        # 杆要真的"接在球上"：中心距 ≤ 杆长的一半 + 球半径
        if dist <= 0 or dist > e[-1] * 0.6 + mine * 1.2:
            continue
        dirs.append([v / dist for v in d])
    if len(dirs) < 2:
        return False
    for a in range(len(dirs)):
        for b in range(a + 1, len(dirs)):
            dp = sum(dirs[a][k] * dirs[b][k] for k in range(3))
            if dp < -0.5:          # 夹角 > 120°，两根杆在球的两侧
                return True
    return False


def fuse_keep_indices(shapes, body_cap=0.55):
    """挑出**不参与熔接**的下标（五官、眼镜这类独立小件）。

    body_cap 是"身体件"的比例上限：熔接只对**主体**做。如果一尊像
    由 15 个差不多大的件组成，全熔没关系；但若其中有 5 个是眼睛，
    必须留下。判据同时看**绝对比例**和**形状扁平度**。

    返回下标列表（升序）。空列表 = 全部参与熔接。
    """
    exts = []
    for s in shapes:
        e = _extent(s)
        exts.append(None if e is None else sorted(2 * v for v in e))
    fulls = [e[-1] for e in exts if e]
    if not fulls:
        return []
    biggest = max(fulls)
    if biggest <= 0:
        return []

    keep = []
    for i, s in enumerate(shapes):
        e = exts[i]
        if e is None:
            continue                    # 地面/光源不参与熔接，也不谈保留
        # 1) 五官：fix_face 已经认定过类别，直接沿用
        if _face_kind(s):
            keep.append(i)
            continue
        # 2) 细节件：明显小于主体
        if e[-1] <= biggest * _FUSE_KEEP_MAX:
            keep.append(i)
            continue
        # 3) 薄片：眼镜框、薄板、扁球。体素重构会把薄片磨成一根棍
        if e[0] <= e[-1] * _FUSE_KEEP_THIN and e[-1] <= biggest * 0.7:
            keep.append(i)
            continue
        # 4) **四肢末端的球**（手、脚）。实测卡通小孩的手球 0.15 米，
        #    超过 _FUSE_KEEP_MAX（最大件 0.64 的 22% = 0.14），被熔进
        #    身体，置换后变成不规则多面体。手/脚本来就是独立件。
        #
        #    判据要"孤立 + 离心"两条同时成立。只写"孤立"会误伤脸颊：
        #    实测两个 0.18 米的脸颊球周围没有同类大件，也被判成末端。
        #    真正的末端**整体落在主体之外**——它到最近主体的距离，
        #    大于主体半宽 + 自己的半径。
        #
        #    **关节球不能保留，要熔进去**。它是焊点：两节之间夹一颗球，
        #    熔接时它把缝填上，出来才是连续的一条。留在外面就是
        #    "大腿—球—小腿"三节，球还比腿粗。
        #    判"是不是关节"不能只看名字——add_joint_spheres 补的球叫
        #    "关节"，但主控自己写的叫"肩/肘/膝/胯"，甚至没有名字。
        #    看**拓扑**才稳：球的两侧各接一根细杆（夹角接近反向）。
        if (s.get("type") or "").lower() in ("sphere", "ico_sphere"):
            if (s.get("name") or "").endswith("关节"):
                continue
            if _is_joint_ball(shapes, exts, i, biggest):
                continue
            # 一串珠子里的球也熔掉。末端只有一颗，一串就是在拼肢体。
            if _in_bead_chain(shapes, exts, i):
                continue
            loc = list(s.get("location") or [0, 0, 0])
            mine = e[-1] / 2
            host = None
            for j, o in enumerate(shapes):
                if j == i or exts[j] is None:
                    continue
                if exts[j][-1] >= biggest * 0.7:
                    host = o
                    break
            if host is not None and e[-1] <= biggest * 0.45:
                bloc = list(host.get("location") or [0, 0, 0])
                bext = _extent(host)
                d = sum((loc[k] - bloc[k]) ** 2 for k in range(3)) ** 0.5
                # 完全在主体包围盒外：中心距 > 主体半宽 + 自身半径的 0.8
                if d > max(bext) + mine * 0.8:
                    keep.append(i)
                    continue
    return keep


# ---------------------------------------------------------------- 该不该熔
# 体素重构 + 平滑适合**有机单体**：人、头、宠物、玩偶。它会把所有
# 棱角和低于体素尺寸的细节磨圆，这在雕塑上是想要的（手工捏出来的
# 圆润），在机械上却是灾难——齿轮的齿、螺栓的六角、支架的直角全糊。
#
# `is_figure` 只回答"这是不是单体"，会被机甲、机器人、机械总成同时
# 命中。熔接还要再加一道"有机"判定。
_MECHANICAL_PARTS = {
    "gear", "bolt", "nut", "washer", "shaft", "bearing", "pulley",
    "bracket", "panel", "frame", "beam", "column", "ladder", "fence",
    "brick_wall", "railing", "staircase", "arch",
}


# ------------------------------------------------------------------
# 俯角
# ------------------------------------------------------------------
# 用户原话："视角最好还能改一改，从斜上方往下的可以看的全一点，
# 大模型可以按照生成内容来自己决定视角。"
#
# 提示词里已经写了"哪种东西俯多少度"，实测主控**四次全返回
# `camera={}`**——它从不填可选字段（和 fuse 字段一模一样的教训：
# 198 个历史作业里 0 次）。所以改成从它自己写的 title 和形状构成里判。
#
# 各档的道理：
#   平面布局（院子/城市/街区）俯得狠，才看得清"东西怎么摆的"；
#   建筑要能同时看到屋顶和立面，35~45 最稳；
#   高瘦的东西（塔/树）必须平，俯下去就只剩一个圆顶；
#   人和摆件略高一点点（15~30），俯多了脸会变形。
_TILT_RULES = (
    # (关键词, 俯角, 说明)  —— 先写更具体的，后写泛的
    # **俯角不能超过 ~50°**：实测 65° 俯视院子时，2.2 米高的围墙
    # 在画面里只剩下 0.25 米厚的顶面，看着像"地上平铺的板"，
    # 完全看不出那是个围起来的院子。真正要的是"能看出墙立着、
    # 同时看到里面怎么摆"——45~48° 是那个平衡点。
    (("院子", "庭院", "花园", "校园", "广场", "布局", "平面图",
      "农场", "营地", "公园"), 46),
    (("城市", "街区", "街道", "地图"), 50),
    # **机械零件：低俯角看侧面。** 轴、齿轮、法兰都是"细长的回转体"，
    # 45° 俯视会把长度压没、只剩个圆头（实测介轮轴 dist=101、
    # 零件在画面里缩成一坨）。20° 左右才看得出阶梯和直径变化。
    (("轴", "齿轮", "法兰", "螺栓", "螺母", "销", "套筒", "丝杠",
      "零件", "机械", "传动", "联轴", "活塞", "曲轴"), 20),
    (("塔", "烟囱", "旗杆", "路灯", "灯塔", "火箭", "柱子"), 18),
    (("城堡", "房子", "别墅", "建筑", "小楼", "楼房", "教堂",
      "车站", "火车站", "桥", "厂房", "仓库"), 40),
    (("人", "小孩", "男孩", "女孩", "头像", "半身", "卡通",
      "站着", "坐着", "跑步", "摆件", "手办", "雕像", "动物",
      "猫", "狗", "机器人", "机甲"), 22),
    (("树", "山", "石头", "自然", "森林"), 38),
)

# 形状构成给出的兜底信号：这些形状多半是"铺开的场景"
_SCENE_SHAPES = {
    "brick_wall", "fence", "railing", "road", "path", "plane", "floor",
    "building", "house", "staircase", "door", "window", "street_lamp",
}


def guess_tilt(title, user_text, shapes):
    """按内容猜一个合适的俯角（度）。返回 15~68。

    优先听**名字里的关键词**（主控自己给 title，最贴近它建的东西），
    再看形状构成，最后按宽高比兜底（那个在 Blender 端还会再算一次）。
    """
    text = "%s %s" % (str(title or ""), str(user_text or ""))
    text = text.lower()
    for words, deg in _TILT_RULES:
        if any(w in text for w in words):
            return float(deg)

    kinds = [str((s or {}).get("type") or "").lower()
             for s in (shapes or []) if isinstance(s, dict)]
    if not kinds:
        return 45.0
    scene_hits = sum(1 for k in kinds if k in _SCENE_SHAPES)
    # 平面/地面不参与计数：几乎每个作业都有一块地面，算进来会把
    # 所有人都推向"场景"。真场景的特征是墙、路、楼这种**立着的**
    # 铺开件。
    scene_hits -= sum(1 for k in kinds if k in ("plane", "floor"))
    if scene_hits >= 3:
        return 48.0
    if len(kinds) >= 20 and scene_hits >= 1:
        # 件很多、又有墙/楼一类 → 多半是"一片地方"
        return 46.0
    return 45.0


def should_fuse(shapes):
    """默认要不要熔接。只对**有机单体**开。

    实测六类用例（素模 vs 熔接对照，boot/exp_fuse_multi.py）：

      卡通小孩 22 件（14 球）：**熔了好**。肩、胯、膝从硬穿插变成
          连续曲面，颜色分块还保住了——这就是"软陶"。
      头像     12 件（7 球）：**几乎无差别**。本来就是几个球叠着。
      机器人   23 件（8 方块）：**熔了变差**。方块轮廓被磨圆，
          脚底冒出体素锯齿圈——机械件不该熔。
      站立人   29 件（7 方块）：**熔了变差**。腿变短一截、躯干拉长，
          方块剪影被吃掉，比例错了。

    所以判据就是"**这种身体是用球/胶囊堆出来的吗**"。
    实测六类用例的球类占比（含胶囊）：
      卡通小孩 64%  头像 58%  ← 熔了好 / 无差别
      站立人   41%  坐姿 39%  跑步 32%  机器人 39%  ← 熔了变差 / 无收益
    分界在 **55%**：球和胶囊够多，说明是"肉和黏土"堆出来的，
    熔完是圆滑的整体；球不够多说明靠方块撑剪影，熔了就把剪影吃掉。

    **不要用"方块占比"当主判据**：实测卡通小孩 14%、站立人 24%，
    两者只差 10 个百分点，机器人才 35%——单看方块分不开好和坏。
    方块只留一个上限 30% 当保险（防止一边倒的方盒子被认可）。
    """
    if len(shapes) < 6:
        return False
    if not is_figure(shapes):
        return False
    # 平面/灯光不是零件，算进去会稀释比例（场景常带 1 个地面 + 2 盏灯）
    body = [s for s in shapes if _extent(s) is not None]
    n = len(body)
    if n < 6:
        return False
    kinds = [(s.get("type") or "").lower() for s in body]
    organic = sum(1 for t in kinds
                  if t in ("sphere", "ico_sphere", "capsule", "pill",
                           "monkey"))
    boxy = sum(1 for t in kinds if t in ("cube", "prism3", "prism4",
                                         "prism5", "prism6", "prism8",
                                         "prism12", "pyramid", "wedge",
                                         "panel"))
    if organic < n * 0.55:
        return False
    if boxy > n * 0.30:
        return False
    return True
