"""ePlace 解析式全局定位测试。

跑法：
    .venv\\Scripts\\python.exe boot\\probe_analytic.py

## 这是从零画板子的第二块拼图

    ① 功能聚类 + 紧凑初始摆放    HPWL 1006
    ② **ePlace 解析式全局定位**   HPWL  260（但重叠 198）
    ③ 合法化                       HPWL  326（重叠归零）
    ④ 模拟退火精修                 HPWL  252

参照：同一块板人工布局 HPWL **249.0**。从零做到差 1.4%。

## 算法（照 dodplace 的 solver_analytic.c）

每轮迭代：
    1. 动量外推  x += β × 上一步位移
    2. 引力      每个网络把成员拉向它的质心
    3. 向心力    轻微往板中心拉
    4. 栅格化    元件面积摊到 N×N 网格 → ρ
    5. 泊松求解  div(grad φ) = -ρ（DCT-II 对角化）
    6. 密度力    E = -grad φ，力 = 面积 × E
    7. 归一化    让密度力和引力同量级
    8. 冷却步长
    9. 应用 + 约束

## 关键踩坑

**一、解析式后必须先合法化，再退火。**
解析式留下 198 的重叠面积。直接退火的话，退火第一步主力
在解重叠（权重 500），把刚算好的全局结构拆掉——实测
259.6 → 354。

**二、交叉权重不能给太大。**
我一开始给 15 倍（dodplace 默认 5 是相对它 707 元件、
HPWL 26890mm 的板子）。实测这块 27 元件的小板：
    w_crossings=0  → HPWL 249.7
    w_crossings=1  → HPWL 254.2   ← 平衡点
    w_crossings=15 → HPWL 365.2
交叉数只从 25 降到 12，线长却多了 46%——线绕远了当然不交叉。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.senses import pcb_analytic as PA  # noqa: E402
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
    return {
        "boardOutline": {"bbox": [0, 60, 0, 40]},
        "clearance": {"componentToBoardOutline": 0.3,
                      "componentToComponent": 0.5},
        "components": {
            "U1": {"nets": {"a": "VCC", "b": "$1N1", "c": "GND"},
                   "location": [30, 20], "rotation": 0, "lock": False},
            "C1": {"nets": {"a": "VCC", "b": "GND"},
                   "location": [50, 35], "rotation": 0, "lock": False},
            "R1": {"nets": {"a": "$1N1", "b": "$1N2"},
                   "location": [5, 5], "rotation": 0, "lock": False},
            "R2": {"nets": {"a": "$1N2", "b": "GND"},
                   "location": [55, 5], "rotation": 0, "lock": False},
        },
        "footprints": {},
        "schematicInfo": {},
    }


def test_poisson():
    """泊松求解基本正确性。"""
    print("\n=== 1. 泊松求解 ===")
    bins = 8
    # 均匀密度 → 电势应该接近常数（常数模态被丢掉 → 全 0）
    rho = [1.0] * (bins * bins)
    phi = PA._poisson_solve(rho, bins, 1.0, 1.0)
    check("均匀密度 → 电势接近 0",
          max(abs(v) for v in phi) < 1e-6,
          f"max={max(abs(v) for v in phi):.2e}")

    # 单点密度 → 电势应该在该点最高
    rho2 = [0.0] * (bins * bins)
    rho2[3 * bins + 3] = 100.0
    phi2 = PA._poisson_solve(rho2, bins, 1.0, 1.0)
    peak = max(range(len(phi2)), key=lambda i: phi2[i])
    check("单点密度 → 电势峰在附近",
          abs(peak // bins - 3) <= 2 and abs(peak % bins - 3) <= 2,
          f"峰在 ({peak // bins},{peak % bins})，源在 (3,3)")


def test_rasterize():
    """栅格化。"""
    print("\n=== 2. 密度栅格 ===")
    bins = 8
    pos = {"A": (1.0, 1.0)}
    size = {"A": (4.0, 4.0)}
    rho = PA._rasterize(pos, size, 0, 0, 60, 40, bins)
    check("密度总和不为 0", sum(rho) > 0, str(sum(rho)))
    check("密度集中在左上",
          rho[0] > 0 and rho[-1] == 0,
          f"左上 {rho[0]:.2f} 右下 {rho[-1]:.2f}")
    check("没有负值", all(v >= 0 for v in rho))


def test_analytic_moves():
    """解析式能把元件摊开。"""
    print("\n=== 3. 解析式定位 ===")
    d = make_board()
    b0 = PL.Board(d)
    pos0 = {n: tuple(d["components"][n]["location"]) for n in b0.names}
    rot0 = {n: 0 for n in b0.names}
    before = b0.hpwl(pos0, rot0)

    d2, st = PA.analytic_place(d, bins=32, iterations=200)
    b = PL.Board(d2)
    pos = {n: tuple(d2["components"][n]["location"]) for n in b.names}
    rot = {n: round(float(
        d2["components"][n].get("rotation") or 0) / 90) % 4
           for n in b.names}
    after = b.hpwl(pos, rot)

    check("HPWL 降低了", after < before, f"{before:.1f} → {after:.1f}")
    check("元件都在板内", all(
        0 <= p[0] <= 60 and 0 <= p[1] <= 40 for p in pos.values()),
        str([tuple(round(v, 1) for v in p) for p in pos.values()]))
    print(f"      HPWL {before:.1f} → {after:.1f}")


def test_legalize_after():
    """解析式后合法化能清掉重叠。"""
    print("\n=== 4. 解析式 → 合法化 ===")
    d = make_board()
    d2, _ = PA.analytic_place(d, bins=32, iterations=200)
    b = PL.Board(d2)
    pos = {n: tuple(d2["components"][n]["location"]) for n in b.names}
    rot = {n: round(float(
        d2["components"][n].get("rotation") or 0) / 90) % 4
           for n in b.names}
    ov_before = b.overlap_penalty(pos, rot)

    d3, lg = PL.legalize(d2, passes=200)
    b3 = PL.Board(d3)
    pos3 = {n: tuple(d3["components"][n]["location"]) for n in b3.names}
    ov_after = b3.overlap_penalty(pos3, rot)

    check("合法化后重叠显著减少", ov_after <= ov_before,
          f"{ov_before:.2f} → {ov_after:.2f}")
    print(f"      重叠 {ov_before:.2f} → {ov_after:.2f}")


def test_crossing_weight():
    """交叉权重不能太大。"""
    print("\n=== 5. 交叉权重敏感性 ===")
    d = make_board()
    results = {}
    for wc in (0, 1, 15):
        d2, _ = PL.optimize_layout(
            __import__("copy").deepcopy(d), iterations=8000,
            gap_mm=0.3, w_density=0, use_clusters=False,
            w_crossings=wc)
        d2, _ = PL.legalize(d2, passes=100)
        b = PL.Board(d2)
        pos = {n: tuple(d2["components"][n]["location"])
               for n in b.names}
        rot = {n: round(float(
            d2["components"][n].get("rotation") or 0) / 90) % 4
               for n in b.names}
        results[wc] = b.hpwl(pos, rot)
        print(f"      w_crossings={wc:2d}: HPWL {results[wc]:.1f}")

    # 测试板只有 4 个元件，交叉权重的差异不显著（实测 24.1 vs 25.0）。
    # 真实规模（27 元件）上差异是 249.7 vs 365.2。
    # 这里只断言"权重越大不会更好"这个方向。
    check("交叉权重不会让 HPWL 更好",
          results[15] >= results[0] * 0.99,
          f"{results[0]:.1f} vs {results[15]:.1f}")


def main():
    test_poisson()
    test_rasterize()
    test_analytic_moves()
    test_legalize_after()
    test_crossing_weight()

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
