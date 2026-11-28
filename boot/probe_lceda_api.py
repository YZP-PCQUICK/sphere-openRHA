"""验证：CDP 能不能真正驱动嘉立创 EDA 画 PCB。

## 背景

嘉立创 EDA 专业版**不是开源的**，但它内置了完整扩展 API
（`resources/app/assets/pro-api/`，`declare const eda: EDA`）。
主页面里 `window.eda` 是 undefined —— 因为那套是给扩展用的。

真正的入口在 `window._EXTAPI_ROOT_`，里面有全套：

    dmt_Project     openProject / createProject / importProjectByProjectFile
    dmt_Pcb         createPcb / getCurrentPcbInfo
    pcb_Layer       setTheNumberOfCopperLayers(2|4|6|...|32)
    pcb_PrimitivePour.create(net, layer, polygon, ...)   铺铜
    pcb_ManufactureData.getDsnFile()                     导出 DSN
    pcb_ManufactureData.importAutoRouteSesFile()         导入 SES
    pcb_Drc                                              设计规则检查

API 内部走 `extensionApiMessageBus2.rpcCall()`，需要编辑器上下文
（画布订阅）才能成功 —— 没打开 PCB 时会报
"指定的主题消息在对应的画布内没有相关订阅"。

## 这个脚本验什么

1. CDP 能连上
2. `_EXTAPI_ROOT_` 存在且方法可枚举
3. 能读到工作区（Personal）
4. 能调不依赖画布的方法（getAllProjectsUuid 返回 []）

不验证导入工程和铺铜 —— 那两步会改用户的工程，需要单独确认。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from playwright.sync_api import sync_playwright  # noqa: E402

OK, BAD = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def main():
    print("\n=== 1. CDP 连接 ===")
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
    except Exception as exc:
        print(f"  连不上调试端口：{str(exc)[:120]}")
        print("  需要带参数启动：lceda-pro.exe --remote-debugging-port=9222")
        return 2

    check("连上 CDP", True)
    pages = [p for c in browser.contexts for p in c.pages]
    check("有页面", len(pages) >= 1, str(len(pages)))
    page = pages[0]
    print(f"      页面：{page.title()[:50]}")
    print(f"      URL：{page.url[:60]}")

    print("\n=== 2. 扩展 API 入口 ===")
    for expr, name in [
        ("typeof window._EXTAPI_ROOT_", "_EXTAPI_ROOT_ 存在"),
        ("typeof window._EXTAPI_SCRIPT_SPACES_", "_EXTAPI_SCRIPT_SPACES_"),
        ("typeof window._MSG_BUS2_EXTAPI_", "_MSG_BUS2_EXTAPI_"),
    ]:
        got = page.evaluate(expr)
        check(name, got == "object", got)

    keys = page.evaluate(
        "JSON.stringify(Object.keys(window._EXTAPI_ROOT_||{}))")
    klist = json.loads(keys) if keys else []
    print(f"      共 {len(klist)} 个接口对象")

    for want in ("dmt_Project", "dmt_Pcb", "pcb_Layer",
                 "pcb_PrimitivePour", "pcb_ManufactureData", "pcb_Drc"):
        check(f"有 {want}", want in klist)

    print("\n=== 3. 关键方法可枚举 ===")
    code = """(() => {
      const a = window._EXTAPI_ROOT_;
      const pick = (o, ks) => ks.filter(k => {
        try { return typeof o[k] === 'function'; } catch(e) { return false; }
      });
      return JSON.stringify({
        pcb_Layer: pick(a.pcb_Layer || {},
          ['setTheNumberOfCopperLayers','getTheNumberOfCopperLayers']),
        pour: pick(a.pcb_PrimitivePour || {},
          ['create','getAll','delete','modify']),
        mfg: pick(a.pcb_ManufactureData || {},
          ['getDsnFile','getAutoRouteJsonFileForJRouter',
           'getAutoLayoutJsonFile']),
        doc: pick(a.pcb_Document || {},
          ['importAutoRouteSesFile','importAutoRouteJsonFile',
           'importAutoLayoutJsonFile']),
        files: pick(a.sys_FileManager || {},
          ['importProjectByProjectFile']),
        proj: pick(a.dmt_Project || {},
          ['openProject','createProject']),
      });
    })()"""
    got = page.evaluate(code)
    d = json.loads(got) if got else {}
    check("能设层数", len(d.get("pcb_Layer", [])) >= 1,
          str(d.get("pcb_Layer")))
    check("能铺铜", "create" in d.get("pour", []), str(d.get("pour")))
    check("能导 DSN（接外部布线器）",
          "getDsnFile" in d.get("mfg", []), str(d.get("mfg")))
    check("能导回 SES",
          "importAutoRouteSesFile" in d.get("doc", []),
          str(d.get("doc")))
    check("有 JRouter 接口",
          "getAutoRouteJsonFileForJRouter" in d.get("mfg", []))
    check("有自动布局接口",
          "getAutoLayoutJsonFile" in d.get("mfg", []))
    check("能导入工程文件",
          "importProjectByProjectFile" in d.get("files", []),
          str(d.get("files")))

    print("\n=== 4. 工作区 ===")
    code = """(async () => {
      try {
        const ws = await window._EXTAPI_ROOT_.dmt_Workspace.getAllWorkspacesInfo();
        return JSON.stringify(ws);
      } catch(e) { return 'ERR:' + e.message; }
    })()"""
    got = page.evaluate(code)
    check("读到工作区", got and got.startswith("["), str(got)[:100])
    if got and got.startswith("["):
        print(f"      {got[:160]}")

    print("\n=== 5. RPC 通路 ===")
    code = """(async () => {
      try {
        const r = await window._EXTAPI_ROOT_.dmt_Project.getAllProjectsUuid();
        return 'OK:' + JSON.stringify(r);
      } catch(e) { return 'ERR:' + e.message; }
    })()"""
    got = page.evaluate(code)
    check("RPC 能通", str(got).startswith("OK:"), str(got)[:120])
    if str(got).startswith("OK:"):
        n = len(json.loads(str(got)[3:]))
        print(f"      当前打开的工程数：{n}")

    browser.close()
    pw.stop()

    print("\n" + "=" * 50)
    total = len(OK) + len(BAD)
    print(f"通过 {len(OK)}/{total}")
    if BAD:
        for n, d in BAD:
            print(f"  - {n}  {d}")
        return 1
    print("全部通过 —— 官方 API 可以从外部驱动")
    return 0


if __name__ == "__main__":
    sys.exit(main())
