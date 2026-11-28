"""布局规则 + 模型调优 测试。

跑法：
    .venv\\Scripts\\python.exe boot\\probe_tune.py

## 三件事

### 1. 3D 模型尺寸解析（最准的元件尺寸来源）

嘉立创给每个元件绑了 3D 模型，名字里带精确尺寸：
    KEY-TH_4P-L6.0-W6.0-H10.0-LS6.5-P3.9   → 6.0 x 6.0
    BEEP-TH_BD15.0-P7.60-D1.0              → 直径 15.0
    C1206_L3.2-W1.6-H1.3                   → 3.2 x 1.6
    DO-41_D2.4-L4.7-P8.70                  → 4.7 x 2.4

**这比焊盘包围盒准得多。** 按键焊盘 6.5x3.9、键帽却是 6x6——
按焊盘摆，键帽压在一起，用户 3D 视图里直接看得见。

### 2. 三条工艺约束

用户明确提的三条：
    按键/USB 要贴板边（能用手按、能插线）
    元件之间要留焊接空间
    板子大小固定，元件要分散开用满板面

这三条**互相冲突**，做成软约束由模型定权重。

### 3. 模型参与调参

纯算法调权重是死路（实测贴边权重 10 → 元件全推边上；
权重 0 → 按键散中间）。改成让主控模型看量化指标定参数。

**关键：必须 json_mode=True。**
实测 glm-5.3 不开 json_mode 时 text 是空的或只有 1 个 `{`，
JSON 全在 reasoning 里且经常不完整。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.senses import pcb_layout as PL  # noqa: E402
from bot.senses import pcb_rules as R  # noqa: E402
from bot.senses import pcb_tune as T  # noqa: E402
from bot.senses.pcb_courtyard import parse_3d_name  # noqa: E402

OK, BAD = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def test_3d_parse():
    print("\n=== 1. 3D 模型尺寸解析 ===")
    cases = [
        ("KEY-TH_4P-L6.0-W6.0-H10.0-LS6.5-P3.9", (6.0, 6.0)),
        ("BEEP-TH_BD15.0-P7.60-D1.0", (15.0, 15.0)),
        ("C1206_L3.2-W1.6-H1.3", (3.2, 1.6)),
        ("DIP-8_L9.8-W6.6-H3.5-LS7.62-P2.54", (9.8, 6.6)),
        ("DO-41_D2.4-L4.7-P8.70", (4.7, 2.4)),
        ("R0603", (1.6, 0.8)),
        ("R0805", (2.0, 1.25)),
    ]
    for name, want in cases:
        got = parse_3d_name(name)
        check(f"{name[:32]:32s} → {want}",
              got == want, f"得到 {got}")

    check("USB Type-C 有尺寸",
          parse_3d_name("USB-C_SMD-TYPE-C-31-M-12") is not None)
    check("空名返回 None", parse_3d_name("") is None)


def make_board():
    """造一块板：按键该贴边但缩在中间、元件挤在一起。"""
    return {
        "boardOutline": {"bbox": [0, 100, -60, 0]},
        "clearance": {"componentToBoardOutline": 0.3,
                      "componentToComponent": 0.5},
        "components": {
            "U1": {"nets": {"a": "VCC", "b": "GND"},
                   "location": [50, -30], "rotation": 0, "lock": False,
                   "footprint": "DIP-8"},
            "SW1": {"nets": {"a": "$1N1", "b": "GND"},
                    "location": [46, -32], "rotation": 0, "lock": False,
                    "footprint": "KEY-TH_4P"},
            "SW2": {"nets": {"a": "$1N2", "b": "GND"},
                    "location": [54, -32], "rotation": 0, "lock": False,
                    "footprint": "KEY-TH_4P"},
            "USB1": {"nets": {"a": "VCC", "b": "GND"},
                     "location": [50, -28], "rotation": 0, "lock": False,
                     "footprint": "USB-C"},
            "R1": {"nets": {"a": "$1N1", "b": "$1N3"},
                   "location": [48, -30], "rotation": 0, "lock": False,
                   "footprint": "R0603"},
        },
        "footprints": {},
        "schematicInfo": {},
    }


def test_edge_rule():
    print("\n=== 2. 贴边约束 ===")
    d = make_board()
    b = PL.Board(d)
    pos = {n: tuple(d["components"][n]["location"]) for n in b.names}
    size = {n: (b.size[n][0], b.size[n][1]) for n in b.names}

    pen, bad = R.edge_penalty(d, pos, size, target_mm=3.0)
    check("按键没贴边会被罚", pen > 0, f"罚 {pen:.1f}")
    check("识别出该贴边的元件", len(bad) >= 2, str(bad))

    # 把按键移到板边
    d2 = make_board()
    d2["components"]["SW1"]["location"] = [10, -3.5]
    d2["components"]["SW2"]["location"] = [20, -3.5]
    b2 = PL.Board(d2)
    pos2 = {n: tuple(d2["components"][n]["location"]) for n in b2.names}
    size2 = {n: (b2.size[n][0], b2.size[n][1]) for n in b2.names}
    pen2, _ = R.edge_penalty(d2, pos2, size2, target_mm=3.0)
    check("贴边后罚变小", pen2 < pen, f"{pen:.1f} → {pen2:.1f}")


def test_dispersion():
    print("\n=== 3. 分散约束 ===")
    d = make_board()
    b = PL.Board(d)
    pos = {n: tuple(d["components"][n]["location"]) for n in b.names}
    size = {n: (b.size[n][0], b.size[n][1]) for n in b.names}

    pen, cnt = R.dispersion_penalty(d, pos, size, min_gap=2.0)
    check("挤在一起会被罚", pen > 0, f"罚 {pen:.1f}，{cnt} 对")
    check("数出挤的对数", cnt > 0, str(cnt))


def test_coverage():
    print("\n=== 4. 铺开约束 ===")
    d = make_board()
    b = PL.Board(d)
    pos = {n: tuple(d["components"][n]["location"]) for n in b.names}
    size = {n: (b.size[n][0], b.size[n][1]) for n in b.names}

    pen, info = R.coverage_penalty(d, pos, size)
    cells = info.get("cells") or []
    non_empty = sum(1 for row in cells for v in row if v > 0)
    check("元件挤中间时算出铺开问题", pen > 0, f"罚 {pen:.2f}")
    check("九宫格只有少数格有元件", non_empty <= 2,
          f"{non_empty}/9 格有元件")


def test_score():
    print("\n=== 5. 综合评分 ===")
    good = {"edge": {"penalty": 0}, "dispersion": {"penalty": 0},
            "coverage": {"penalty": 5}, "hpwl": 250, "crossings": 10,
            "overlap": 0}
    bad = {"edge": {"penalty": 1500}, "dispersion": {"penalty": 100},
           "coverage": {"penalty": 50}, "hpwl": 600, "crossings": 40,
           "overlap": 5}
    check("好布局评分更低",
          T.score_of(good) < T.score_of(bad),
          f"{T.score_of(good)} vs {T.score_of(bad)}")
    # 有重叠必须重罚
    overlap_case = dict(good, overlap=10)
    check("有重叠评分暴涨",
          T.score_of(overlap_case) > T.score_of(good) * 10,
          f"{T.score_of(good)} vs {T.score_of(overlap_case)}")


def test_params_clamp():
    print("\n=== 6. 参数范围限制 ===")
    from bot.senses.pcb_tune import _LIMITS, DEFAULT_PARAMS
    check("参数表完整",
          set(_LIMITS) <= set(DEFAULT_PARAMS),
          f"缺 {set(_LIMITS) - set(DEFAULT_PARAMS)}")
    for k, (lo, hi) in _LIMITS.items():
        check(f"{k} 范围合理", lo < hi, f"{lo}~{hi}")


def main():
    test_3d_parse()
    test_edge_rule()
    test_dispersion()
    test_coverage()
    test_score()
    test_params_clamp()

    print("\n" + "=" * 50)
    total = len(OK) + len(BAD)
    print(f"通过 {len(OK)}/{total}")
    if BAD:
        for n, d in BAD:
            print(f"  - {n}  {d}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
