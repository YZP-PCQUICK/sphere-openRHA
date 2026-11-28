"""DSN/SES + Freerouting 自动布线链路测试。

跑法：
    .venv\\Scripts\\python.exe boot\\probe_autoroute.py

## 这条路解决了什么问题

之前走的是「Python 直接生成 .eprj → 嘉立创打开」，卡在最后一步：
新版嘉立创保存的是 `.eprj2`，`.eprj` 是旧格式，
用官方导入接口会报"解析文件时出现错误"（原工程原样复制也一样报，
说明是接口不吃这个格式，不是文件坏了）。

DSN/SES 这条路**完全绕开文件格式**：

    嘉立创内部导出 DSN → Freerouting 布 → 导回 SES → 嘉立创内部接收

三个环节全在嘉立创内部，且 DSN/SES 是工业标准格式，不依赖私有结构。

## 实测结果（真实工程 26200200230_26机器人）

    本地 A*：      13/15 网络布通，4 秒，一轮贪心
    Freerouting：  0 未布通，12 秒，带 rip-up & reroute 迭代

## 前提

- LCEDA 要带 `--remote-debugging-port=9222` 启动
- 装了 Freerouting（Windows 版自带 JRE，不用另装 Java）

## 注意

Freerouting 报的 violations 是它按 DSN 规则算的，
**和嘉立创的 DRC 不是一回事**。布完必须在嘉立创里跑一次 DRC。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.senses import lceda_api as L  # noqa: E402

OK, BAD = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def main():
    print("\n=== 1. Freerouting 安装 ===")
    fr = L.find_freerouting()
    check("找到 freerouting.exe", fr is not None,
          "装一个：https://github.com/freerouting/freerouting/releases")
    if fr:
        print(f"      {fr}")
        runtime = fr.parent / "runtime"
        check("自带 JRE（不用另装 Java）", runtime.is_dir(), str(runtime))

    print("\n=== 2. 嘉立创调试端口 ===")
    running = L.lceda_running()
    cdp = L.cdp_alive()
    check("嘉立创在运行", running, "没开")
    check("调试端口已开", cdp,
          f"要以 --remote-debugging-port={L.CDP_PORT} 启动")

    if not (fr and cdp):
        print("\n前置条件不满足，后面的实测跳过")
        return report()

    print("\n=== 3. API 连接 ===")
    a = L.LcedaApi()
    try:
        a.connect()
        check("连上 CDP", True)
    except Exception as exc:  # noqa: BLE001
        check("连上 CDP", False, str(exc)[:100])
        return report()

    try:
        print("\n=== 4. 找到 PCB 文档 ===")
        pcbs = a.pcbs() or []
        check("有 PCB 文档", len(pcbs) >= 1, str(pcbs)[:120])
        if not pcbs:
            return report()
        uuid = pcbs[0]["uuid"]
        print(f"      {pcbs[0].get('name')} ({uuid[:12]}…)")

        print("\n=== 5. 打开 PCB ===")
        a.call("dmt_EditorControl.openDocument", uuid)
        import time
        time.sleep(6)
        n = a.copper_layers()
        check("读到铜层数", isinstance(n, int) and n >= 2, str(n))
        print(f"      {n} 层")

        print("\n=== 6. 完整布线流程 ===")
        res = L.route_pcb_via_api(a, uuid, passes=5)
        print(f"      DSN {res['dsn_size'] // 1024}KB → "
              f"SES {res['ses_size'] // 1024}KB，"
              f"{res['elapsed_s']}s")
        print(f"      走线 {res['lines_before']} → {res['lines_after']}，"
              f"过孔 {res['vias']}")

        check("DSN 生成了", res["dsn_size"] > 1000, str(res["dsn_size"]))
        check("SES 生成了", res["ses_size"] > 1000, str(res["ses_size"]))
        check("SES 导回成功", res["imported"] is True, str(res["imported"]))
        # 不要断言"数量必须变"：上一轮已经布过的话，清掉重布会得到
        # 同样的结果（走线数不变），这是稳定性的表现，不是失败。
        check("布完之后有走线", (res["lines_after"] or 0) > 0,
              str(res["lines_after"]))
        check("全部布通（0 unrouted）", res["unrouted"] == 0,
              str(res["unrouted"]))

        print("\n=== 7. DSN 是标准 Specctra 格式 ===")
        dsn_text = Path(res["dsn"]).read_text(
            encoding="utf-8", errors="replace")
        for seg in ("(structure", "(placement", "(library",
                    "(network", "(wiring"):
            check(f"DSN 有 {seg[1:]}", seg in dsn_text)

        ses_text = Path(res["ses"]).read_text(
            encoding="utf-8", errors="replace")
        check("SES 是 Specctra 会话格式",
              "(session" in ses_text or "(routes" in ses_text,
              ses_text[:80])
    finally:
        a.close()

    return report()


def report():
    print("\n" + "=" * 50)
    total = len(OK) + len(BAD)
    print(f"通过 {len(OK)}/{total}")
    if BAD:
        for n, d in BAD:
            print(f"  - {n}  {d}")
        return 1
    print("全部通过 —— DSN/SES 布线链路可用")
    return 0


if __name__ == "__main__":
    sys.exit(main())
