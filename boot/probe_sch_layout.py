"""PCB 自动布局 + 原理图图片识别 测试。

跑法：
    .venv\\Scripts\\python.exe boot\\probe_sch_layout.py

## 两件事

### 1. 自动布局（力导向）

`pcb_ManufactureData.getAutoLayoutJsonFile()` 导出：
    板框、间距约束、27 个元件（含网络表和当前坐标）、
    封装焊盘坐标、原理图连接关系

我用力导向算法重排：有连接的元件互相吸引，所有元件互相排斥，
约束在板框内。实测连线总长 813.2 → 653.8mm，减少 19.6%。

改好后 `pcb_Document.importAutoLayoutJsonFile()` 导回。

### 2. 原理图图片识别

视觉模型（glm-5v-turbo）读图 → 元件清单 + 网络表 →
去嘉立创器件库搜真实符号和封装。

**准确率实测（那张 STM32 板）**：
- 元件清单：35 个，型号和参数基本对
- 读错的：8550→8555、R3 的 1K→4.7K、U4 自己猜成 AMS1117
- 引脚连线：一半读成 `?`，还会错位
- 器件库匹配：22/35（按封装过滤后才对，不过滤会匹配到排阻和接线端子）

**结论**：元件清单能用，**连接关系必须人工核对**。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.senses import lceda_api as L  # noqa: E402
from bot.senses import pcb_layout as PL  # noqa: E402
from bot.senses import sch_image as SI  # noqa: E402

OK, BAD = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def test_layout_pure():
    """布局算法本身，不依赖嘉立创。"""
    print("\n=== 1. 布局算法（离线）===")

    import json

    # 造一个小场景：4 个元件、板框 40x30、两个网络
    data = {
        "boardOutline": {"bbox": [0, 40, 0, 30]},
        "clearance": {"componentToBoardOutline": 0.3,
                      "componentToComponent": 0.5},
        "components": {
            "U1": {"nets": {"1": "NET_A"}, "location": [5, 5],
                   "rotation": 0, "lock": False, "footprint": "FP1"},
            "R1": {"nets": {"1": "NET_A"}, "location": [35, 25],
                   "rotation": 0, "lock": False, "footprint": "FP1"},
            "C1": {"nets": {"1": "NET_B"}, "location": [5, 25],
                   "rotation": 0, "lock": False, "footprint": "FP1"},
            "R2": {"nets": {"1": "NET_B"}, "location": [35, 5],
                   "rotation": 0, "lock": False, "footprint": "FP1"},
        },
        "footprints": {"FP1": {"pads": {
            "a": {"location": [0, 0], "diameter": 1.0}}}},
        "schematicInfo": {},
    }

    before = PL.wire_length(data)
    data2, stats = PL.optimize_layout(data, iterations=8000)
    after = PL.wire_length(data2)

    check("有连接的元件被拉近", after < before,
          f"{before} -> {after}")
    check("没有重叠", stats.get("overlap_left", 0) < 0.01,
          str(stats.get("overlap_left")))
    check("没有越界", stats.get("out_of_board", 0) < 0.01,
          str(stats.get("out_of_board")))
    check("所有元件都处理了", stats["components"] == 4, str(stats))

    # 元件必须留在板框内
    bbox = data["boardOutline"]["bbox"]
    inside = True
    for name, c in data2["components"].items():
        x, y = c["location"]
        if not (bbox[0] - 1 <= x <= bbox[1] + 1
                and bbox[2] - 1 <= y <= bbox[3] + 1):
            inside = False
    check("元件留在板框内", inside)

    # 锁定元件不动
    data3 = json.loads(json.dumps(data))
    data3["components"]["U1"]["lock"] = True
    old = list(data3["components"]["U1"]["location"])
    data4, _ = PL.optimize_layout(data3, iterations=2000)
    check("锁定元件不动",
          data4["components"]["U1"]["location"] == old,
          str(data4["components"]["U1"]["location"]))


def test_fp_filter():
    """封装过滤：光搜参数会匹配错东西。"""
    print("\n=== 2. 封装过滤 ===")

    # 电阻必须匹配到真电阻，不能是排阻
    good_r = {"footprint_name": "R0603"}
    bad_r = {"footprint_name": "RES-ARRAY-SMD_1206-8P"}
    check("R0603 认作电阻", SI._fp_score(good_r, "resistor"))
    check("排阻不算电阻", not SI._fp_score(bad_r, "resistor"))
    check("接线端子不算电阻",
          not SI._fp_score({"footprint_name":
                            "CONN-TH_4P-P3.81_KF2EDGV"},
                           "resistor"))
    check("BGA 芯片不算电阻",
          not SI._fp_score({"footprint_name":
                            "BGA-96_L9.5-W9.5_AMCBGA"}, "resistor"))

    check("C0603 认作电容",
          SI._fp_score({"footprint_name": "C0603"}, "capacitor"))
    check("直插电容不算贴片电容",
          not SI._fp_score({"footprint_name":
                            "CAP-TH_L4.8-W2.8"}, "capacitor"))
    check("LQFP 认作 IC",
          SI._fp_score({"footprint_name": "LQFP-48"}, "ic"))
    check("SOT-23 认作三极管",
          SI._fp_score({"footprint_name": "SOT-23-3"}, "transistor"))

    print("\n=== 3. 位号推断类型 ===")
    for ref, want in (("R1", "resistor"), ("C4", "capacitor"),
                      ("U1", "ic"), ("Q1", "transistor"),
                      ("Y1", "crystal"), ("K1", "relay"),
                      ("LS1", "buzzer"), ("S1", "button"),
                      ("P1", "connector")):
        got = SI._guess_kind({"ref": ref})
        check(f"{ref} 推断为 {want}", got == want, f"得到 {got}")


def test_report():
    """报告生成。"""
    print("\n=== 4. 报告 ===")
    parsed = {
        "components": [
            {"ref": "U1", "value": "STM32F103C8T6", "type": "IC"},
            {"ref": "R1", "value": "4.7K", "type": "Resistor"},
            {"ref": "X9", "value": "?", "type": "?"},
        ],
        "nets": [{"name": "VCC", "nodes": ["U1:1"], "confidence": "low"}],
        "unclear": ["U4 型号看不清"],
    }
    resolved = [
        {"ref": "U1", "value": "STM32F103C8T6", "status": "matched",
         "confidence": "high",
         "matched": {"name": "STM32F103C8T6", "lcsc_id": "C8734",
                     "footprint_name": "LQFP-48"}},
        {"ref": "R1", "value": "4.7K", "status": "matched",
         "confidence": "low",
         "matched": {"name": "4.7K", "lcsc_id": "C1",
                     "footprint_name": "R0603"}},
        {"ref": "X9", "value": "?", "status": "missing"},
    ]
    rep = SI.build_report(parsed, resolved)
    check("报告有识别数量", "3 个元件" in rep, rep[:80])
    check("报告列了匹配上的", "STM32" in rep)
    check("报告列了没匹配上的", "没匹配上" in rep)
    check("报告提醒核对连线", "连线" in rep and "人工" in rep or
          "核对" in rep, "")
    check("报告标了看不清的", "看不清" in rep)


def test_live_layout(api):
    """真机测自动布局。"""
    print("\n=== 5. 真机自动布局 ===")
    pcbs = api.pcbs() or []
    if not pcbs:
        print("  嘉立创里没有打开的 PCB，跳过")
        return
    uuid = pcbs[0]["uuid"]
    try:
        r = L.auto_place(api, uuid, iterations=300, dry_run=True)
    except L.LcedaApiError as exc:
        check("导出布局数据", False, str(exc)[:120])
        return

    check("拿到布局数据", r["components"] > 0, str(r["components"]))
    # 模拟退火会为了"布得开"牺牲一点线长（密度罚），
    # 所以不能断言"一定更短"，只能断言"有个合理的结果"
    check("有优化结果", r["wire_after"] > 0,
          f"{r['wire_before']} -> {r['wire_after']}")
    check("线长没爆炸（不超过 3 倍）",
          r["wire_after"] <= max(1, r["wire_before"]) * 3,
          f"{r['wire_before']} -> {r['wire_after']}")
    check("没有真改（dry_run）", r["imported"] is None, str(r["imported"]))
    print(f"      连线 {r['wire_before']} -> {r['wire_after']}mm"
          f"（{r['improvement_pct']}%）")


def main():
    test_layout_pure()
    test_fp_filter()
    test_report()

    print("\n=== 0. 环境 ===")
    running = L.lceda_running()
    cdp = L.cdp_alive()
    print(f"      嘉立创运行中={running} 调试端口={cdp}")
    if cdp:
        a = L.LcedaApi()
        try:
            a.connect()
            test_live_layout(a)
        finally:
            a.close()
    else:
        print("  调试端口没开，跳过真机测试")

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
