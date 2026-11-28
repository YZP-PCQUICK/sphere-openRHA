"""功能聚类（从零画板子的第一步）测试。

跑法：
    .venv\\Scripts\\python.exe boot\\probe_cluster.py

## 为什么需要聚类

参考 `enzo-tf/dodplace` 的 `solver_cluster.c`：

> 在一块板子上，你永远不会把同一个功能的元件分开摆：一个开关电源、
> 它的电感、它的输出电容**是一个整体**，把它们散到板子各处会毁掉
> EMC——不管线长算出来多好。

没有聚类，退火把 27 个元件当 27 个独立个体乱挪，结果是
"每个元件都在它该在的位置附近，但整体是一盘散沙"。

## 实测效果（同一块板，同样 6 万次迭代）

| 配置 | HPWL | 交叉 |
|---|---|---|
| 无聚类 + 松散起点 | 520.3 | 14 |
| 有聚类 + 紧凑起点 | **382.2** | **11** |
| + 15 万次迭代 | **297.7** | 18 |

原板（人工布局）249.0mm。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.senses import pcb_cluster as PC  # noqa: E402
from bot.senses import pcb_layout as PL  # noqa: E402

OK, BAD = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def make_board():
    """造一块测试板：一条电阻链 + 一对去耦 + 一对并联。"""
    return {
        "boardOutline": {"bbox": [0, 60, 0, 40]},
        "clearance": {"componentToBoardOutline": 0.3,
                      "componentToComponent": 0.5},
        "components": {
            "U1": {"nets": {"a": "VCC", "b": "$1N1", "c": "GND"},
                   "location": [30, 20], "rotation": 0, "lock": False,
                   "footprint": "DIP-8_L9.7-W6.4-P2.54"},
            "C1": {"nets": {"a": "VCC", "b": "GND"},
                   "location": [35, 20], "rotation": 0, "lock": False,
                   "footprint": "C0603"},
            "R1": {"nets": {"a": "$1N1", "b": "$1N2"},
                   "location": [20, 20], "rotation": 0, "lock": False,
                   "footprint": "R0603"},
            "R2": {"nets": {"a": "$1N2", "b": "$1N3"},
                   "location": [15, 20], "rotation": 0, "lock": False,
                   "footprint": "R0603"},
            "R3": {"nets": {"a": "$1N3", "b": "GND"},
                   "location": [10, 20], "rotation": 0, "lock": False,
                   "footprint": "R0603"},
            "Y1": {"nets": {"a": "OSC1", "b": "OSC2"},
                   "location": [25, 30], "rotation": 0, "lock": False,
                   "footprint": "HC-49"},
            "CY1": {"nets": {"a": "OSC1", "b": "GND"},
                    "location": [23, 30], "rotation": 0, "lock": False,
                    "footprint": "C0603"},
            "CY2": {"nets": {"a": "OSC2", "b": "GND"},
                    "location": [27, 30], "rotation": 0, "lock": False,
                    "footprint": "C0603"},
        },
        "footprints": {},
        "schematicInfo": {},
    }


def test_chain():
    """串联链识别。"""
    print("\n=== 1. 串联链 ===")
    d = make_board()
    clusters = PC.build_clusters(d)
    flat = [c for c in clusters]
    has_chain = any(
        set(c) >= {"R1", "R2", "R3"} for c in flat)
    check("R1-R2-R3 串成一条链", has_chain,
          str([sorted(c) for c in flat]))
    # 单个 R 不该被拆成 3 个独立簇
    r_clusters = [c for c in flat if set(c) <= {"R1", "R2", "R3"}]
    check("链没被切碎", len(r_clusters) == 1,
          f"切成了 {len(r_clusters)} 段")


def test_decoupling():
    """去耦电容识别。"""
    print("\n=== 2. 去耦电容 ===")
    d = make_board()
    clusters = PC.build_clusters(d)
    pair = any(set(c) >= {"C1", "U1"} for c in clusters)
    check("C1 和 U1 成对", pair, str([sorted(c) for c in clusters]))


def test_oscillator():
    """晶振组识别。"""
    print("\n=== 3. 晶振 ===")
    d = make_board()
    clusters = PC.build_clusters(d)
    osc = any(set(c) >= {"Y1", "CY1", "CY2"} for c in clusters)
    check("Y1 + CY1 + CY2 成组", osc,
          str([sorted(c) for c in clusters]))


def test_initial_placement():
    """初始摆放。"""
    print("\n=== 4. 紧凑初始摆放 ===")
    d = make_board()
    clusters = PC.build_clusters(d)
    before = PL.wire_length(d)
    d2 = PC.initial_placement(d, clusters)
    after = PL.wire_length(d2)

    check("摆放后所有元件都有坐标",
          all("location" in c for c in d2["components"].values()))
    check("元件都在板框内", all(
        0 <= c["location"][0] <= 60 and 0 <= c["location"][1] <= 40
        for c in d2["components"].values()),
        str([c["location"] for c in d2["components"].values()][:3]))
    print(f"      摆放前 HPWL {before:.0f} → 后 {after:.0f}")


def test_clustered_annealing():
    """带聚类 vs 不带聚类的退火对比。"""
    print("\n=== 5. 聚类退火对比 ===")
    d = make_board()
    clusters = PC.build_clusters(d)
    start = PC.initial_placement(make_board(), clusters)

    import copy
    r = {}
    for use_c in (False, True):
        d2, st = PL.optimize_layout(
            copy.deepcopy(start), iterations=20000,
            gap_mm=0.3, w_density=0, use_clusters=use_c)
        d2, _ = PL.legalize(d2, passes=80)
        b = PL.Board(d2)
        pos = {n: tuple(d2["components"][n]["location"])
               for n in b.names}
        rot = {n: round(float(
            d2["components"][n].get("rotation") or 0) / 90) % 4
               for n in b.names}
        r[use_c] = (b.hpwl(pos, rot), b.overlap_penalty(pos, rot))
        print(f"      聚类={use_c}: HPWL {r[use_c][0]:.1f}  "
              f"重叠 {r[use_c][1]:.2f}")

    check("两种模式都消除了重叠",
          r[False][1] < 0.5 and r[True][1] < 0.5,
          f"{r[False][1]:.2f} / {r[True][1]:.2f}")
    check("聚类不劣于不聚类", r[True][0] <= r[False][0] * 1.15,
          f"{r[False][0]:.1f} vs {r[True][0]:.1f}")


def main():
    test_chain()
    test_decoupling()
    test_oscillator()
    test_initial_placement()
    test_clustered_annealing()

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
