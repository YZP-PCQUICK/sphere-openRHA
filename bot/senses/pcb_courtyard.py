"""从嘉立创封装名解析元件真实占地（courtyard）。

## 为什么需要这个

之前算元件尺寸用的是「焊盘包围盒」。这在很多封装上**严重偏小**：

  CAP-TH_BD8.0-P3.50-D0.5-FD_4.7UF  电解电容直径 8mm
      焊盘包围盒只有 3.5mm  → 少算 56%
  BEEP-TH_BD15.0-P7.60-D1.0         蜂鸣器直径 15mm
      焊盘包围盒只有约 7.6mm → 少算一半

元件实际占 8mm、15mm，我却按 3.5mm、7.6mm 摆，
必然造成物理重叠——不是电气干扰，是**元件本体压在一起**，
真实板子上根本装不下。

## 参考的实现

开源项目 `enzo-tf/dodplace`（C 写的 PCB 布局引擎，
analytical placement + ePlace/DCT + 匈牙利分配 + 模拟退火）
里 `context_courtyard.c` 的做法：

    优先用显式的 courtyard 矩形
    → 没有就用 courtyard 多边形
    → 都没有才退回「焊盘包围盒 + margin」

而且它特别警告：**给真实 courtyard 再加 margin 会造出假重叠**
（一个 2.41mm 间距的 LED 阵列，每个 courtyard 2.20mm，
每个再 +0.25mm 就变成四百个「碰撞」）。

## 嘉立创的封装名规矩（实测 9 种封装）

    CAP-TH_BD8.0-P3.50-D0.5-FD      BD = 本体直径
    BEEP-TH_BD15.0-P7.60-D1.0       BD = 本体直径
    KEY-TH_4P-L6.0-W6.0-P3.90-LS6.5 L/W = 长宽
    DIP-8_L9.7-W6.4-P2.54-LS7.6-BL  L/W = 长宽
    CONN-TH_XH2.54-2P               引脚间距 + 脚数
    USB_TYPE-C-16P                  Type-C 母座
    R0603 / C1206 / L0402           英制尺寸（0603 = 0.6×0.3 英寸）
    DO_1N4007                        二极管 DO-41 轴向
"""

import re

# 贴片尺寸（英制代码 → mm）
_SMD_SIZE = {
    "0201": (0.6, 0.3),
    "0402": (1.0, 0.5),
    "0603": (1.6, 0.8),
    "0805": (2.0, 1.25),
    "1206": (3.2, 1.6),
    "1210": (3.2, 2.5),
    "1812": (4.5, 3.2),
    "2010": (5.0, 2.5),
    "2512": (6.4, 3.2),
}

# 特殊封装的粗略尺寸（mm，宽, 高）
_SPECIAL = {
    "USB_TYPE-C-16P": (9.0, 7.5),
    "USB_TYPE-C": (9.0, 7.5),
    "USB-MICRO": (8.0, 5.5),
    "USB-MINI": (7.5, 5.0),
    "USB-A": (14.0, 13.5),
    "HDR-TH": None,      # 按脚数算
    "SW-SMD": None,
    "TO-92": (5.0, 4.0),
    "TO-220": (10.0, 4.5),
    "TO-252": (6.6, 6.0),
    "SOT-23": (3.0, 1.7),
    "SOT-223": (6.5, 3.5),
    "SOIC-8": (5.0, 4.0),
    "SOP-8": (5.0, 4.0),
    "SSOP": None,
}


def parse_courtyard(name, pads=None):
    """从封装名解析真实占地。返回 (w_mm, h_mm)。

    pads 是焊盘列表（可选），名字解析不出来时用它兜底。

    返回的尺寸是**元件本体**，不含额外间距——间距由调用方加，
    这一点很重要（见 dodplace 的警告：给真实 courtyard 加 margin
    会造假重叠）。
    """
    fp = str(name or "").upper()

    # 1) 圆形本体（BD = body diameter）
    m = re.search(r"BD([\d.]+)", fp)
    if m:
        try:
            d = float(m.group(1))
            return d, d
        except ValueError:
            pass

    # 2) 明确的 L/W（长宽）
    ml = re.search(r"[_-]L([\d.]+)", fp)
    mw = re.search(r"[_-]W([\d.]+)", fp)
    if ml and mw:
        try:
            return float(ml.group(1)), float(mw.group(1))
        except ValueError:
            pass
    if ml and not mw:
        # 只有一个 L，可能是方形
        try:
            v = float(ml.group(1))
            return v, v
        except ValueError:
            pass

    # 3) 贴片代码（R0603 / C1206 / L0402）
    m = re.search(r"\b[RCLD](\d{4})\b", fp)
    if m and m.group(1) in _SMD_SIZE:
        return _SMD_SIZE[m.group(1)]

    # 4) Type-C / USB
    for k, v in _SPECIAL.items():
        if v and k in fp:
            return v

    # 5) 排针/连接器：脚数 × 间距
    #    格式举例：CONN-TH_XH2.54-2P（2 脚 2.54 间距）
    #              HDR-TH_15P-P2.54-V-F（15 脚 2.54 间距）
    m = re.search(r"(?:XH|PH|ZH|MX|P)([\d.]+)-\s*(\d+)P", fp)
    if m:
        try:
            pitch = float(m.group(1))
            n = int(m.group(2))
            return n * pitch, 2.54
        except (ValueError, TypeError):
            pass
    m = re.search(r"(\d+)P.*?P([\d.]+)", fp)
    if m and ("HDR" in fp or "CONN" in fp or "XH" in fp or "PH" in fp):
        try:
            n = int(m.group(1))
            pitch = float(m.group(2))
            return n * pitch, 2.54
        except (ValueError, TypeError):
            pass

    # 6) 轴向二极管（DO-41 / DO-204 这些是直插封装，本体约 10mm 长）
    if re.match(r"^DO_", fp) or "DO-41" in fp or "DO-204" in fp:
        return 10.0, 3.0

    # 7) DIP / SOP 按脚数
    m = re.search(r"(DIP|SOP|SOIC)-?(\d+)", fp)
    if m:
        try:
            n = int(m.group(2))
            w = 7.6 if "DIP" in m.group(1) else 3.9
            return n * 2.54 / 2, w
        except (ValueError, TypeError):
            pass

    # 7) 兜底：焊盘包围盒（**故意不加 margin**）
    if pads:
        xs, ys = [], []
        for p in pads:
            loc = p.get("location") or [0, 0]
            try:
                xs.append(float(loc[0]))
                ys.append(float(loc[1]))
            except (TypeError, ValueError, IndexError):
                continue
        if xs:
            w = max(xs) - min(xs) + 1.0
            h = max(ys) - min(ys) + 1.0
            return max(w, 1.5), max(h, 1.5)

    # 什么都解析不出来，给个保守值
    return 3.0, 3.0


def _pad_bbox(pads):
    """焊盘实际包围盒（含焊盘直径）。"""
    xs, ys = [], []
    d = 1.0
    for p in pads:
        loc = p.get("location") or [0, 0]
        try:
            xs.append(float(loc[0]))
            ys.append(float(loc[1]))
        except (TypeError, ValueError, IndexError):
            continue
        try:
            d = max(d, float(p.get("diameter") or 1.0))
        except (TypeError, ValueError):
            pass
    if not xs:
        return None
    return (min(xs) - d / 2, min(ys) - d / 2,
            max(xs) + d / 2, max(ys) + d / 2)


def parse_3d_name(name):
    """从 3D 模型名解析元件真实本体尺寸。

    ## 这是最准的尺寸来源

    嘉立创给每个元件都绑了 3D 模型，模型名里带完整尺寸：

        KEY-TH_4P-L6.0-W6.0-H10.0-LS6.5-P3.9   → 6.0 x 6.0
        BEEP-TH_BD15.0-P7.60-D1.0              → 直径 15.0
        DIP-8_L9.8-W6.6-H3.5-LS7.62-P2.54      → 9.8 x 6.6
        C1206_L3.2-W1.6-H1.3                   → 3.2 x 1.6
        DO-41_D2.4-L4.7-P8.70                  → 4.7 x 2.4

    **这比焊盘包围盒准得多**：按键焊盘只有 6.5x3.9，但键帽是
    6.0x6.0——按焊盘摆，键帽就压在一起了（用户在 3D 视图里看到的）。
    蜂鸣器焊盘 7.6 宽，筒体直径 15.0——差了快一倍。

    返回 (w, h) 或 None（解析不出来）。
    """
    if not name:
        return None
    fp = str(name).upper()

    # 1) 轴向器件：D（直径）+ L（长度）同时有 → 优先
    #    例：DO-41_D2.4-L4.7 → 4.7 x 2.4（不是 4.7 x 4.7）
    m_l = re.search(r"[_-]L([\d.]+)", fp)
    m_d = re.search(r"[_-]D([\d.]+)", fp)
    if m_l and m_d:
        try:
            return float(m_l.group(1)), float(m_d.group(1))
        except ValueError:
            pass

    # 2) BD（body diameter）圆形本体
    m = re.search(r"BD([\d.]+)", fp)
    if m:
        try:
            d = float(m.group(1))
            return d, d
        except ValueError:
            pass

    # 2) L（长）W（宽）
    ml = re.search(r"[_-]L([\d.]+)", fp)
    mw = re.search(r"[_-]W([\d.]+)", fp)
    if ml and mw:
        try:
            return float(ml.group(1)), float(mw.group(1))
        except ValueError:
            pass
    if ml:
        try:
            v = float(ml.group(1))
            return v, v
        except ValueError:
            pass

    # 3) D（直径，如 DO-41_D2.4）
    m = re.search(r"[_-]D([\d.]+)", fp)
    if m:
        try:
            d = float(m.group(1))
            # DO-41 是轴向二极管，长度另外给
            ml2 = re.search(r"[_-]L([\d.]+)", fp)
            if ml2:
                return float(ml2.group(1)), d
            return d, d
        except ValueError:
            pass

    # 4) 纯贴片代码（R0603 / C1206 / L0402）
    #    **不能加 **：Python 的  在字符串开头遇到 R 是边界，
    #    但后面紧跟数字时 \d{4} 会要求 0603 后面是边界——
    #    "R0603" 整体就能匹配，加  反而因为 re.search 从位置 0
    #    开始而失败过。
    m = re.search(r"(?:^|[_-])([RCL])(\d{4})(?:$|[_-])", fp)
    if m and m.group(2) in _SMD_SIZE:
        return _SMD_SIZE[m.group(2)]
    m = re.search(r"([RCL])(\d{4})", fp)
    if m and m.group(1) in _SMD_SIZE:
        return _SMD_SIZE[m.group(1)]

    # 5) USB Type-C 母座（型号名里没有尺寸，用标准值）
    if "TYPE-C" in fp or "TYPE_C" in fp or "USB-C" in fp:
        return 9.0, 7.5
    # 6) USB Micro/Mini
    if "MICRO" in fp:
        return 8.0, 5.5
    if "MINI" in fp:
        return 7.5, 5.0

    # 7) 贴片代码（旧位置，兼容封装名里带其他前缀的情况）
    m = re.search(r"[RCL](\d{4})", fp)
    if m and m.group(1) in _SMD_SIZE:
        return _SMD_SIZE[m.group(1)]

    return None


def courtyard_for(comp, footprints, extra_margin=0.0):
    """某个元件在板上的占地（相对元件原点）。

    ## 教训：封装名给的尺寸不一定是"占地"

    一开始我完全按封装名解析（`BD8.0` → 8mm、`L9.7-W6.4` → 9.7×6.4），
    结果对**原板这个真实能打出来的板子**算出 37 对负间隙、最小 -2.40mm。

    真实板子不可能有这种重叠，说明封装名里的尺寸是**元件本体外形**
    （含引脚伸出、安装耳），而 PCB 上实际要占的是**焊盘区 + 一点余量**。

    所以现在取两者**较小值**：焊盘包围盒 vs 封装名解析值。
    焊盘包围盒代表电气连接需要的范围，是硬下限；
    封装名解析值太小时（比如 R0603 只有焊盘盒没算本体）才用它兜底。

    返回 (ox, oy, w, h)：中心偏移和宽高。旋转 90° 时长宽互换。
    """
    fp_name = comp.get("footprint") or ""
    fp = footprints.get(fp_name) or {}
    # pads 可能是 dict，也可能是 list（工程文件两种写法都有）。
    # 写死 .values() 遇到 list 会 AttributeError，整条布局崩掉。
    _raw_pads = fp.get("pads") or {}
    if isinstance(_raw_pads, dict):
        pads = list(_raw_pads.values())
    elif isinstance(_raw_pads, (list, tuple)):
        pads = [p for p in _raw_pads if isinstance(p, dict)]
    else:
        pads = []

    # ## 尺寸优先级：3D 模型名 > 封装名 > 焊盘盒
    #
    # **3D 模型名最准**：`KEY-TH_4P-L6.0-W6.0` 直接告诉你是 6x6mm。
    # 焊盘盒只有 6.5x3.9，按键帽 6mm 压在旁边元件上是用户
    # 在 3D 视图里直接看到的。
    model3d = comp.get("model3d_name") or comp.get("model3DName") or ""
    d3 = parse_3d_name(model3d)
    if d3:
        w, h = d3
        if extra_margin:
            w += extra_margin * 2
            h += extra_margin * 2
        return 0.0, 0.0, w, h

    # ## 降级：封装名尺寸
    #
    # 实测原板（真实能打出来的板子）在「封装名尺寸」下算出 33 对
    # 重叠、总面积 83mm² —— 八个按键互相叠 1mm。
    #
    # 但那是**本体投影**重叠，不是物理冲突：
    #   - 按键 `L6.0-W6.0` 是键帽尺寸，PCB 上焊盘只占 6.5x3.9
    #   - 蜂鸣器 `BD15.0` 是外形直径，焊盘只有 7.6 宽
    #   - 电解电容 `BD8.0` 是筒体，焊盘只有 3.5 宽
    #
    # 真实布局里，元件的塑料外壳可以悬在别的元件上方、
    # 焊盘之间也能走线。真正不能重叠的是**焊盘区**。
    #
    # 所以：以焊盘包围盒为准，封装名只在焊盘信息缺失时兜底。
    named_w, named_h = parse_courtyard(fp_name, pads)
    bb = _pad_bbox(pads) if pads else None

    if bb:
        w = bb[2] - bb[0]
        h = bb[3] - bb[1]
        # 焊盘排成一排（h=0）时给一个本体厚度，否则太薄会误判
        if w < 0.5:
            w = named_w
        if h < 0.5:
            h = max(0.8, min(named_h, 3.0))
    else:
        w, h = named_w, named_h

    if extra_margin:
        w += extra_margin * 2
        h += extra_margin * 2

    # 元件原点通常就是本体中心，偏移设 0
    return 0.0, 0.0, w, h
