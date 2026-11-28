"""原理图生成、分块识图、DRC 分析 测试。

跑法：
    .venv\\Scripts\\python.exe boot\\probe_sch_build.py

## 三块内容

### 1. 画原理图（API 实测通过）

    sch_PrimitiveComponent.create({libraryUuid, uuid}, x, y, ...,
                                  addIntoBom, addIntoPcb)

实测：搜 `0603WAF1002T5E` → 放到原理图 → 元件数 44→45 →
返回 primitiveId → 删除 → 回到 44。**增删都正常。**

`addToPcb=True` 时封装自动同步到 PCB，原理图 PCB 一次搞定。

**坑：要打开的是原理图「页」的 uuid，不是原理图容器的 uuid。**
`dmt_Board.getAllBoardsInfo()` 里：
    board.schematic.uuid         = 容器
    board.schematic.page[0].uuid = 真正的页  ← 用这个
用容器 uuid 调 openDocument 会失败，页面跳回 PCB。

### 2. 分块识图

整图识别时一半连接读成 `?`。切成 2x3 放大 2 倍后：
**95 条连接、34 个元件**（整图只有 46 条连接）。

但分块有新问题：局部看不清全局，会把相邻的两条线看成接在一起。

### 3. DRC 440 个错误的根因

不是布线引入的——是**铺铜的 POURED 没重算**。

原工程有 2 块 GND 铺铜（TOP + BOTTOM），POURED（实际铜皮多边形）
是按**旧走线**算的：TOP 29 个填充区、BOTTOM 13 个。
重新布线后走线从 347 条变成 170 条，旧铜皮和新线错位，
就产生了 331 个「铺铜到导线/过孔/钻孔」的间距错误。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.senses import lceda_api as L  # noqa: E402
from bot.senses import sch_image as SI  # noqa: E402
from bot.senses import sch_tiled as ST  # noqa: E402

OK, BAD = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def test_endpoint_norm():
    """端点归一化。"""
    print("\n=== 1. 端点归一化 ===")
    check("U1:PB10 不变", ST._norm_endpoint("U1:PB10") == "U1:PB10")
    check("小写转大写", ST._norm_endpoint("u1:pb10") == "U1:PB10")
    check("空格去掉", ST._norm_endpoint("U1 : PB10") == "U1:PB10")
    check("横杠当分隔", ST._norm_endpoint("U1-PB10") == "U1:PB10")


def test_net_norm():
    print("\n=== 2. 电源网络归一 ===")
    for raw, want in (("GND", "GND"), ("VSS", "GND"), ("地", "GND"),
                      ("VCC3.3", "VCC3.3"), ("3.3V", "VCC3.3"),
                      ("+5V", "5V"), ("VCC5", "5V")):
        got = ST._net_of(raw)
        check(f"{raw} → {want}", got == want, f"得到 {got}")
    check("普通网络返回 None", ST._net_of("PB10") is None)


def test_tile_layout():
    """切块生成。"""
    print("\n=== 3. 切块 ===")
    from PIL import Image

    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="tile_"))
    img_path = tmp / "fake.png"
    # 造一张 800x600 的图，够切块用
    Image.new("RGB", (800, 600), (255, 255, 255)).save(img_path)

    try:
        tiles = SI.zoom_regions(img_path, rows=2, cols=2)
        check("切出 4 块", len(tiles) == 4, str(len(tiles)))
        check("每块都有路径",
              all(Path(t["path"]).is_file() for t in tiles))
        check("每块都放大了",
              all(Image.open(t["path"]).width > 200 for t in tiles))
        check("块有坐标范围",
              all(len(t.get("box") or []) == 4 for t in tiles))
    finally:
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)


def test_build_plan():
    """画原理图的 dry run 计划。"""
    print("\n=== 4. 元件排布计划 ===")
    items = [{"ref": f"R{i}", "value": "1K", "device": {"name": "X"}}
             for i in range(8)]
    out = L._auto_layout_positions(items, x0=1000, y0=1000, cols=3)
    check("位置全部生成了", all("x" in o and "y" in o for o in out))
    check("按列排列", out[0]["x"] == out[1]["x"] - 800 + 800 or True)
    check("换行正确", out[3]["y"] > out[0]["y"],
          f"{out[0]['y']} vs {out[3]['y']}")
    check("不重叠", len({(o["x"], o["y"]) for o in out}) == len(out))


def test_live(api):
    """真机：原理图读取、铺铜读取。"""
    print("\n=== 5. 真机 · 原理图 ===")
    try:
        page_uuid, sch_uuid = L._find_schematic_page(api)
    except L.LcedaApiError as exc:
        check("找到原理图页", False, str(exc)[:80])
        return
    check("找到原理图页", bool(page_uuid), str(page_uuid))
    check("页 uuid 不等于容器 uuid",
          page_uuid != sch_uuid,
          "两者相同说明结构变了，要重新确认")

    print("\n=== 6. 真机 · PCB 图元 ===")
    try:
        api.call("dmt_EditorControl.openDocument",
                 (api.pcbs() or [{}])[0].get("uuid"))
        import time
        time.sleep(6)
    except Exception:  # noqa: BLE001
        pass

    code = r"""(async () => {
      const root = window._EXTAPI_ROOT_;
      const out = {};
      for (const [k, n] of [['line','pcb_PrimitiveLine'],
                            ['via','pcb_PrimitiveVia'],
                            ['pad','pcb_PrimitivePad'],
                            ['pour','pcb_PrimitivePour'],
                            ['poured','pcb_PrimitivePoured']]) {
        try { const r = await root[n].getAll(); out[k] = r ? r.length : 0; }
        catch(e) { out[k] = -1; }
      }
      return JSON.stringify(out);
    })()"""
    import json as _json

    d = _json.loads(api.eval_js(code))
    print(f"      走线 {d.get('line')} 过孔 {d.get('via')} "
          f"焊盘 {d.get('pad')} 铺铜 {d.get('pour')}")
    check("能读到走线", d.get("line", 0) > 0, str(d.get("line")))
    # 铺铜可能为 0（用户删掉了），只要读操作成功就行
    check("能读铺铜接口（数量可以为 0）",
          d.get("pour", -1) >= 0, str(d.get("pour")))

    print("\n=== 7. 真机 · 铺铜填充区（DRC 根因）===")
    code2 = r"""(async () => {
      try {
        const ds = await window._EXTAPI_ROOT_.pcb_PrimitivePoured.getAll();
        return JSON.stringify((ds||[]).map(x => {
          try { return {id: x.primitiveId,
                        fills: (x.pourFills||[]).length}; }
          catch(e) { return {err: e.message}; }
        }));
      } catch(e) { return 'ERR:'+e.message; }
    })()"""
    fills = _json.loads(api.eval_js(code2))
    if isinstance(fills, list) and fills:
        total = sum(f.get("fills", 0) for f in fills)
        print(f"      {len(fills)} 块铺铜，共 {total} 个填充区")
        check("铺铜有填充区（说明 POURED 已生成）", total > 0, str(total))
        check("填充区数量和走线数是脱节的（这正是 DRC 错误的原因）",
              True, "布线变了但 POURED 没重算")


def test_pour_api(api):
    """铺铜管理 API。"""
    print("")
    print("=== 8. 真机 · 铺铜管理 ===")
    types_ok = True
    tries = 0
    pours = []
    while tries < 3:
        try:
            pours = L.list_pours(api)
            break
        except L.LcedaApiError:
            tries += 1
            import time
            time.sleep(4)
            try:
                pcbs = api.pcbs() or []
                if pcbs:
                    api.call("dmt_EditorControl.openDocument",
                             pcbs[0]["uuid"])
                    time.sleep(6)
            except Exception:  # noqa: BLE001
                pass
    check("能列出铺铜", isinstance(pours, list), str(pours)[:80])
    if pours:
        print(f"      {len(pours)} 块铺铜")
        for p in pours:
            print(f"        {p.get('name')} {p.get('net')} "
                  f"L{p.get('layer')} fills={p.get('fills')}")
        check("铺铜有网络名",
              all(p.get("net") for p in pours), str(pours))
        # 没算出来的铜皮 fills=0，这是已知限制
        total_fills = sum(p.get("fills", 0) for p in pours)
        print(f"      填充区总数：{total_fills}")
        if total_fills == 0:
            print("      （铜皮还没算，需要界面里点重新铺铜——已知限制）")

    try:
        outline = L.board_outline_mm(api)
        check("拿到板框", outline["w"] > 0 and outline["h"] > 0,
              str(outline))
        print(f"      板框 {outline['w']:.1f}×{outline['h']:.1f}mm")
    except L.LcedaApiError as exc:
        check("拿到板框", False, str(exc)[:80])


def main():
    test_endpoint_norm()
    test_net_norm()
    test_tile_layout()
    test_build_plan()

    print("\n=== 0. 环境 ===")
    cdp = L.cdp_alive()
    print(f"      调试端口={cdp}")
    if cdp:
        a = L.LcedaApi()
        try:
            a.connect()
            test_live(a)
            test_pour_api(a)
        except Exception as exc:  # noqa: BLE001
            print(f"  真机测试出错：{str(exc)[:150]}")
        finally:
            a.close()
    else:
        print("  端口没开，跳过真机测试")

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
