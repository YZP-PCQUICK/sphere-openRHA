"""PCB 自动布线能力测试。

用真实四层板工程验证：读工程 → 算叠层 → 布线 → 检查结果。

跑法：
    .venv\\Scripts\\python.exe boot\\probe_pcb.py

## 这个测试在验什么

不是验"能不能跑"，而是验**布出来的东西合不合理**：

  - 坐标单位对不对（0.01mm）
  - 层数认不认得出（LAYER 表列了 32 层，实际只用 4 层）
  - 封装解析对不对（P2.54 排针间距必须是 2.54mm）
  - 走线有没有跑到板外
  - 同一层上不同网络有没有重叠
  - 过孔是不是真的换了层
"""
import math
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.senses import pcb  # noqa: E402

OK, BAD = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def find_sample():
    """找一个真实的 .eprj 当样本（要求里面有 PCB 文档）。"""
    cands = [
        Path(r"E:\YZP\PCB\PCB\tenman_4.eprj"),
        Path(r"E:\YZP\PCB\一代机_backup\一代机.eprj"),
    ]
    for p in cands:
        if p.is_file():
            return p
    for p in Path(r"E:\YZP").rglob("*.eprj"):
        try:
            if p.is_file() and p.stat().st_size > 20000:
                return p
        except OSError:
            continue
    return None


def main():
    print("\n=== 1. 单位换算 ===")
    check("mm→文件坐标", pcb.raw(2.54) == 254, str(pcb.raw(2.54)))
    check("文件坐标→mm", pcb.mm(254) == 2.54, str(pcb.mm(254)))

    print("\n=== 2. 层表 ===")
    check("2 层", pcb.layer_list(2) == [1, 2], str(pcb.layer_list(2)))
    check("4 层", pcb.layer_list(4) == [1, 15, 16, 2],
          str(pcb.layer_list(4)))
    check("6 层长度", len(pcb.layer_list(6)) == 6)
    check("8 层长度", len(pcb.layer_list(8)) == 8)
    check("4 层叠层有两个平面",
          sum(1 for x in pcb.plan_stackup(4)
              if x["role"] in ("ground", "power")) == 2,
          str([x["role"] for x in pcb.plan_stackup(4)]))

    print("\n=== 3. 层数建议 ===")
    n, why = pcb.suggest_stackup(20, 25)
    check("小板建议 2 层", n == 2, f"{n}: {why}")
    n, why = pcb.suggest_stackup(80, 60)
    check("大板建议 4 层", n == 4, f"{n}: {why}")
    n, why = pcb.suggest_stackup(120, 80, has_high_speed=True)
    check("高速大板建议 6 层", n == 6, f"{n}: {why}")
    n, why = pcb.suggest_stackup(200, 100, has_bga=True)
    check("BGA 建议 8 层", n == 8, f"{n}: {why}")

    sample = find_sample()
    if not sample:
        print("\n没找到 .eprj 样本，后面跳过")
        return report()

    print(f"\n样本：{sample}")

    print("\n=== 4. 读真实 PCB ===")
    info = pcb.read_pcb(sample)
    check("认出层数", info["n_layers"] in (2, 4, 6, 8),
          str(info["n_layers"]))
    check("层数不是 32（LAYER 表全列了，要按 LAYER_PHYS 过滤）",
          info["n_layers"] < 12, f"{info['n_layers']} 层")
    check("有铜层名", bool(info["layers"]), str(info["layers"][:2]))
    check("有叠层厚度", any(s["thickness_mm"] > 0 for s in info["stackup"]),
          str(len(info["stackup"])))
    check("有网络表", len(info["nets"]) >= 3, str(len(info["nets"])))
    check("有元件", len(info["components"]) >= 2, str(len(info["components"])))
    check("有焊盘网络", len(info["pads"]) >= 2, str(len(info["pads"])))
    check("元件带位号", any(c.get("designator") for c in info["components"]),
          str(info["components"][:2]))

    if info["traces"]:
        widths = Counter(round(t["width_mm"], 3) for t in info["traces"])
        check("走线宽度合理（0.05~5mm）",
              all(0.05 <= w <= 5 for w in widths), str(dict(widths)))
        check("走线坐标在板内（< 500mm）",
              all(abs(t["x1"]) < 500 and abs(t["y1"]) < 500
                  for t in info["traces"]),
              "有走线坐标异常大，可能单位错了")

    print("\n=== 5. 封装解析 ===")
    fps = pcb.load_footprints(sample)
    check("读到封装", len(fps) >= 1, str(len(fps)))
    # P2.54 排针的间距必须是 2.54mm（或 1.27 的倍数）
    spacing_ok = False
    for uid, fp in fps.items():
        pads = sorted(fp["pads"], key=lambda d: d["x_mm"])
        if len(pads) < 2:
            continue
        for i in range(len(pads) - 1):
            d = abs(pads[i + 1]["x_mm"] - pads[i]["x_mm"])
            if 1.2 < d < 1.35 or 2.4 < d < 2.7:
                spacing_ok = True
                break
        if spacing_ok:
            break
    check("焊盘间距是 1.27/2.54 的倍数（说明 mil 换算对）",
          spacing_ok, "间距对不上，可能单位错了")

    print("\n=== 6. 自动布线 ===")
    import time

    t0 = time.time()
    res = pcb.route_nets(info, n_layers=4, cell_mm=0.3,
                         trace_mm=0.25, clearance_mm=0.25)
    dt = round(time.time() - t0, 1)
    st = res["stats"]
    print(f"      {dt}s — {st['nets_routed']}/{st['nets_total']} 网络，"
          f"{st['trace_count']} 条走线，{st['via_count']} 个过孔")

    check("至少布通一半网络",
          st["nets_routed"] >= st["nets_total"] * 0.5,
          f"{st['nets_routed']}/{st['nets_total']}")
    check("有走线产出", st["trace_count"] > 0, str(st["trace_count"]))
    check("失败列表结构正确",
          all("net" in f and "reason" in f for f in res["failed"]),
          str(res["failed"][:2]))

    print("\n=== 7. 走线质量 ===")
    x0, y0 = st["origin_mm"]
    w, h = st["board_mm"]
    outside = [
        t for t in res["traces"]
        if not (x0 - 0.01 <= t["x1"] <= x0 + w + 0.01
                and y0 - 0.01 <= t["y1"] <= y0 + h + 0.01)
    ]
    check("走线全在板框内", not outside,
          f"{len(outside)} 条跑出板外")

    check("走线都在合法层上",
          all(t["layer"] in st["layers"] for t in res["traces"]),
          str(set(t["layer"] for t in res["traces"]) - set(st["layers"])))

    # 同一层不同网络的走线不能重叠（简化为：不能完全重合）
    bad_overlap = 0
    by_layer = {}
    for t in res["traces"]:
        by_layer.setdefault(t["layer"], []).append(t)
    for lay, ts in by_layer.items():
        segs = []
        for t in ts:
            a = (round(t["x1"], 2), round(t["y1"], 2))
            b = (round(t["x2"], 2), round(t["y2"], 2))
            segs.append((a, b, t["net"]))
        for i in range(len(segs)):
            for j in range(i + 1, len(segs)):
                if segs[i][2] == segs[j][2]:
                    continue
                if segs[i][0] == segs[j][0] and segs[i][1] == segs[j][1]:
                    bad_overlap += 1
    check("同层不同网络没有完全重合的走线", bad_overlap == 0,
          f"{bad_overlap} 处重合")

    # 过孔必须真的换层
    check("过孔都换了层",
          all(v["from_layer"] != v["to_layer"] for v in res["vias"]),
          "有过孔 from==to")

    # 走线长度统计
    total_len = sum(math.hypot(t["x2"] - t["x1"], t["y2"] - t["y1"])
                    for t in res["traces"])
    print(f"      总布线长度 {total_len:.1f}mm")
    check("布线长度合理（不是零也不是天文数字）",
          0 < total_len < 5000, f"{total_len:.1f}mm")

    print("\n=== 8. 边界情况 ===")
    try:
        pcb.route_nets({"components": [], "traces": [], "pads": [],
                        "n_layers": 2, "layers": [], "nets": []})
        check("没元件时报错", False, "居然没报错")
    except ValueError:
        check("没元件时报错", True)

    print("\n=== 9. 写回 .eprj ===")
    import os
    import sqlite3
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="pcb_"))
    try:
        out = tmp / "routed.eprj"
        path, res2 = pcb.write_pcb(sample, out, n_layers=4)
        check("文件生成", Path(path).is_file(), path)
        check("文件不太小", os.path.getsize(path) > 20000,
              str(os.path.getsize(path)))

        back = pcb.read_pcb(path)
        check("读回层数一致", back["n_layers"] == 4, str(back["n_layers"]))
        check("读回有走线", len(back["traces"]) > 0,
              str(len(back["traces"])))
        # 默认保留原走线，所以是 原+新；replace_traces=True 时才相等
        old_n = len(info["traces"])
        new_n = res2["stats"]["trace_count"]
        check("读回走线数 = 原走线 + 新布线",
              len(back["traces"]) == old_n + new_n,
              f"{len(back['traces'])} vs {old_n}+{new_n}")
        check("读回有元件", len(back["components"]) == len(info["components"]),
              f"{len(back['components'])} vs {len(info['components'])}")

        print("\n=== 10. 铺铜 ===")
        check("生成了铺铜", res2.get("pours", 0) > 0,
              str(res2.get("pours")))
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            ds = con.execute(
                "SELECT dataStr FROM documents WHERE docType=3 "
                "ORDER BY rowid DESC LIMIT 1").fetchone()
        finally:
            con.close()
        from bot.senses import eprj as _e
        if ds:
            kinds = Counter(x[0] for x in _e.decode_content(ds[0]) if x)
            check("文件里有 POUR", kinds.get("POUR", 0) >= 1,
                  str(dict(kinds)))
            check("每个铜层一块铺铜",
                  kinds.get("POUR", 0) == 4,
                  str(kinds.get("POUR")))
            # 关键：原工程的设计规则和焊盘网络必须保留，
            # 第一版整个重建时丢过这些，嘉立创会报解析错误
            for want in ("RULE_TEMPLATE", "RULE", "RULE_SELECTOR",
                         "PAD_NET", "PREFERENCE"):
                check(f"保留了 {want}", kinds.get(want, 0) > 0,
                      f"{kinds.get(want, 0)} 个")
            check("LAYER 保留完整（>=90）", kinds.get("LAYER", 0) >= 90,
                  str(kinds.get("LAYER")))
        else:
            check("能读到生成的文档", False)

        # 关键：不能有两份 PCB 文档，否则嘉立创打开会看到两块板
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            n_pcb = con.execute(
                "SELECT COUNT(*) FROM documents WHERE docType=3"
            ).fetchone()[0]
        finally:
            con.close()
        check("只有一份 PCB 文档（不残留旧的）", n_pcb == 1, str(n_pcb))
    finally:
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)

    return report()


def report():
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
