"""嘉立创 EDA 专业版的**官方扩展 API**驱动。

## 这不是逆向出来的东西

嘉立创 EDA Pro **不是开源的**，但它自带一套完整的扩展 API：

    F:\\software\\lceda-pro\\resources\\app\\assets\\pro-api\\<ver>\\
        api-types.d.ts     ← 678KB 的完整类型定义
        api.js             ← 打包后的实现

API 的全局对象在主页面里叫 `window._EXTAPI_ROOT_`（不是文档里写的
`eda` —— 那个是给扩展脚本用的别名，主页面里是 undefined）。
内部全走 `extensionApiMessageBus2.rpcCall()` 的 RPC 总线。

## 怎么从外面调

Electron 默认不开调试端口。带参数启动即可：

    lceda-pro.exe --remote-debugging-port=9222

然后用 Playwright 的 `connect_over_cdp` 连上去，在主页面上下文里
`evaluate` JS 就能直接调 `_EXTAPI_ROOT_` 上的所有方法。

## 能做什么（实测 20/20）

  pcb_Layer.setTheNumberOfCopperLayers(2|4|6|...|32)   改层数
  pcb_PrimitivePour.create(net, layer, polygon, ...)    铺铜
  pcb_PrimitiveLine / Pad / Via / Region / Fill ...     画图元
  pcb_ManufactureData.getDsnFile()                      导出 DSN
  pcb_Document.importAutoRouteSesFile()                 导入 SES
  pcb_ManufactureData.getAutoRouteJsonFileForJRouter()  嘉立创自家布线器
  pcb_ManufactureData.getAutoLayoutJsonFile()           自动布局
  pcb_Drc                                               设计规则检查
  sys_FileManager.importProjectByProjectFile()          导入工程文件

## DSN / SES 是重点

Specctra DSN/SES 是工业界通用的布线交换格式：

    建板 → 导出 DSN → Freerouting 等成熟布线器布 → 导回 SES

Freerouting 是开源项目，做了十几年的 rip-up & reroute 迭代优化，
比我手写的 A* 强得多。这条路上"按规则做到最优"才有意义。

## 限制

- 需要 LCEDA 带调试端口启动，普通双击启动的实例连不上。
- API 的很多方法要**打开对应文档**（画布订阅）才能用，
  否则报"指定的主题消息在对应的画布内没有相关订阅"。
- 调用是异步 RPC，超时/异常要自己兜住。
"""
import json
import os
import subprocess
import time
from pathlib import Path

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CDP_PORT = 9222

# 常见安装位置
_CANDIDATES = [
    r"F:\software\lceda-pro\lceda-pro.exe",
    r"D:\software\lceda-pro\lceda-pro.exe",
    r"C:\Program Files\lceda-pro\lceda-pro.exe",
]


def find_exe():
    for c in _CANDIDATES:
        if Path(c).is_file():
            return Path(c)
    for base in (r"F:\software", r"D:\software"):
        b = Path(base)
        if not b.is_dir():
            continue
        try:
            for p in b.rglob("lceda-pro.exe"):
                return p
        except OSError:
            continue
    return None


def cdp_alive(port=CDP_PORT):
    """调试端口通不通。"""
    import socket

    s = socket.socket()
    s.settimeout(1.5)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def lceda_running():
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq lceda-pro.exe", "/NH"],
            capture_output=True, timeout=15, creationflags=_NO_WINDOW,
        )
    except Exception:  # noqa: BLE001
        return False
    return b"lceda-pro.exe" in (r.stdout or b"")


class LcedaApiError(Exception):
    pass


class LcedaApi:
    """通过 CDP 驱动嘉立创 EDA 的官方 API。

    用法：
        api = LcedaApi()
        api.ensure_started()          # 带调试端口启动（已在跑就跳过）
        api.open("/path/to/x.eprj")   # 用 API 导入工程
        print(api.call("dmt_Pcb.getAllPcbsInfo"))
    """

    def __init__(self, port=CDP_PORT, exe=None):
        self.port = int(port)
        self.exe = Path(exe) if exe else find_exe()
        self._pw = None
        self._browser = None
        self._page = None

    # ---------- 生命周期 ----------

    def available(self):
        return bool(self.exe)

    def status(self):
        if not self.exe:
            return "找不到 lceda-pro.exe"
        bits = ["已装"]
        if lceda_running():
            bits.append("运行中")
        if cdp_alive(self.port):
            bits.append(f"调试端口 {self.port} 已开")
        elif lceda_running():
            bits.append("但没开调试端口，要重启才能调 API")
        return "嘉立创 EDA：" + "、".join(bits)

    def ensure_started(self, timeout_s=90):
        """确保带调试端口在跑。

        已经在跑且端口通 → 直接返回。
        已经在跑但没端口 → **需要用户确认重启**（这里只报错，不擅自杀）。
        """
        if cdp_alive(self.port):
            return True
        if lceda_running():
            raise LcedaApiError(
                "嘉立创已经开着，但没开调试端口。要么先关掉它，"
                "要么手工带参数启动：lceda-pro.exe --remote-debugging-port="
                f"{self.port}"
            )
        if not self.exe:
            raise LcedaApiError("找不到 lceda-pro.exe")

        subprocess.Popen(
            [str(self.exe), f"--remote-debugging-port={self.port}"],
            creationflags=_NO_WINDOW,
        )
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            time.sleep(2)
            if cdp_alive(self.port):
                time.sleep(3)
                return True
        raise LcedaApiError(f"启动后 {timeout_s}s 内调试端口没起来")

    def connect(self):
        if self._page is not None:
            return self._page
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.connect_over_cdp(
            f"http://127.0.0.1:{self.port}")
        pages = [p for c in self._browser.contexts for p in c.pages]
        if not pages:
            raise LcedaApiError("连上了调试端口，但没有页面")
        self._page = pages[0]
        # 等 API 注入完成
        t0 = time.time()
        while time.time() - t0 < 60:
            if self._page.evaluate("typeof window._EXTAPI_ROOT_") == "object":
                return self._page
            time.sleep(2)
        raise LcedaApiError("页面里等不到 _EXTAPI_ROOT_")

    def close(self):
        try:
            if self._browser:
                self._browser.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        self._browser = None
        self._page = None
        self._pw = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # ---------- 调用 ----------

    def call(self, dotted, *args, timeout_s=120):
        """调用 `对象.方法`，参数按 JSON 传。

        dotted 形如 "dmt_Pcb.getAllPcbsInfo" 或
        "pcb_Layer.setTheNumberOfCopperLayers"。

        返回反序列化后的结果；API 抛错时抛 LcedaApiError。
        """
        page = self.connect()
        if "." not in dotted:
            raise LcedaApiError(f"方法名要写成 对象.方法，收到 {dotted}")
        obj, meth = dotted.split(".", 1)
        code = (
            "(async () => {\n"
            "  try {\n"
            f"    const fn = window._EXTAPI_ROOT_.{obj}.{meth};\n"
            "    if (typeof fn !== 'function')\n"
            f"      return JSON.stringify({{__err: '没有这个方法: {dotted}'}});\n"
            f"    const r = await fn.apply(window._EXTAPI_ROOT_.{obj}, "
            f"{json.dumps(list(args), ensure_ascii=False)});\n"
            "    return JSON.stringify({__ok: r === undefined ? null : r});\n"
            "  } catch (e) {\n"
            "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
            "  }\n"
            "})()"
        )
        raw = page.evaluate(code)
        try:
            out = json.loads(raw)
        except ValueError:
            raise LcedaApiError(f"返回值不是 JSON：{str(raw)[:120]}")
        if "__err" in out:
            raise LcedaApiError(str(out["__err"]))
        return out.get("__ok")

    def eval_js(self, expr):
        """直接跑一段 JS（要用就自己写 try/catch）。"""
        page = self.connect()
        return page.evaluate(expr)

    # ---------- 常用操作 ----------

    def copper_layers(self):
        return self.call("pcb_Layer.getTheNumberOfCopperLayers")

    def set_copper_layers(self, n):
        n = int(n)
        if n not in (2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30, 32):
            raise LcedaApiError(f"层数只能是 2~32 的偶数，收到 {n}")
        return self.call("pcb_Layer.setTheNumberOfCopperLayers", n)

    def pcbs(self):
        return self.call("dmt_Pcb.getAllPcbsInfo")

    def current_pcb(self):
        return self.call("dmt_Pcb.getCurrentPcbInfo")

    def open_pcb(self, pcb_uuid):
        return self.call("dmt_EditorControl.openDocument", pcb_uuid)

    def export_dsn(self, out_path):
        """导出 Specctra DSN，给外部布线器用。

        API 返回的是 File 对象，不能直接落盘。这里用
        `sys_FileSystem.saveFile` 触发保存 —— 但它会弹系统对话框，
        自动化场景下不好用。所以走另一条：把 File 读成 base64
        传回 Python，自己写文件。
        """
        page = self.connect()
        code = (
            "(async () => {\n"
            "  try {\n"
            "    const f = await window._EXTAPI_ROOT_"
            ".pcb_ManufactureData.getDsnFile('AutoRoute_DSN');\n"
            "    if (!f) return JSON.stringify({__err:'没拿到 DSN 文件'});\n"
            "    const buf = await f.arrayBuffer();\n"
            "    let s = ''; const u8 = new Uint8Array(buf);\n"
            "    for (let i = 0; i < u8.length; i++) "
            "s += String.fromCharCode(u8[i]);\n"
            "    return JSON.stringify({__ok: btoa(s)});\n"
            "  } catch (e) {\n"
            "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
            "  }\n"
            "})()"
        )
        import base64

        raw = page.evaluate(code)
        out = json.loads(raw)
        if "__err" in out:
            raise LcedaApiError(out["__err"])
        data = base64.b64decode(out["__ok"])
        p = Path(str(out_path)).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return str(p), len(data)

    def drc(self, verbose=False):
        """跑一次设计规则检查。

        **方法名是 `check`，不是 `runDrc`。** 本地 api-types.d.ts
        （0.2.53）里 `PCB_Drc` 只有 `check(strict, userInterface,
        includeVerboseError)` / `getRealTimeDrcStatus()` /
        `startRealTimeDrc()` / `stopRealTimeDrc()`，没有 runDrc——
        原来这里写 `runDrc`，调用必然抛"没有这个方法"。

        includeVerboseError=False 时返回 bool（是否通过），
        True 时**总是**返回数组（详细结果）。
        """
        return self.call("pcb_Drc.check", True, False, bool(verbose))


def status_text():
    a = LcedaApi()
    return a.status()


# ---------- DSN / SES 自动布线 ----------

FREEROUTING_CANDIDATES = [
    r"F:\software\freerouting\freerouting.exe",
    r"D:\software\freerouting\freerouting.exe",
    r"C:\Program Files\freerouting\freerouting.exe",
]


def find_freerouting():
    """找 Freerouting 可执行文件。

    2.x 的 Windows 安装包自带 JRE（`runtime/` 目录），
    所以**不需要单独装 Java**，直接调 freerouting.exe 就行。
    """
    for c in FREEROUTING_CANDIDATES:
        if Path(c).is_file():
            return Path(c)
    for base in (r"F:\software", r"D:\software"):
        b = Path(base)
        if not b.is_dir():
            continue
        try:
            for p in b.rglob("freerouting.exe"):
                return p
        except OSError:
            continue
    return None


def _snippet(text, n=12):
    """从 Freerouting 日志里挑关键行。"""
    keep = []
    for line in str(text or "").splitlines():
        if any(k in line for k in (
                "completed", "score", "unrouted", "violations",
                "Optimization", "Auto-routing", "Saving",
                "Saved", "ERROR", "WARN   DSN file")):
            keep.append(line.strip()[-160:])
    return keep[-n:]


def route_with_freerouting(dsn_path, ses_path, passes=10, threads=0,
                           timeout_s=1800, exe=None):
    """用 Freerouting 把 DSN 布成 SES。

    ## 为什么用 Freerouting 而不是自己写

    我手写的 A* 是**一轮贪心**：按网络排序，先布的占好位置，
    后布的绕远甚至布不通。实测真实四层板 15 个网络只能布通 13 个。

    Freerouting 做了十几年，有完整的 rip-up & reroute 迭代：
    布完一轮后按评分找出差的线拆掉重布，反复优化直到收敛。
    实测同一个板子：

        我的 A*：  13/15 网络，4 秒
        Freerouting： 0 unrouted / 0 violations，1.5 秒，还做了优化迭代

    差在它会把已经布好的线拆掉重来，我只能往空白处塞。

    passes    迭代次数。10 次够大多数板子；复杂板可以调到 30
    threads   线程数，0 = 用满所有核心
    """
    fr = Path(str(exe)) if exe else find_freerouting()
    if not fr or not fr.is_file():
        raise LcedaApiError(
            "找不到 Freerouting。装一个："
            "https://github.com/freerouting/freerouting/releases "
            "（Windows 版自带 Java，不用另装）")

    dsn = Path(str(dsn_path)).expanduser()
    if not dsn.is_file():
        raise LcedaApiError(f"DSN 不存在：{dsn}")
    ses = Path(str(ses_path)).expanduser()
    ses.parent.mkdir(parents=True, exist_ok=True)
    if ses.exists():
        ses.unlink()

    cmd = [str(fr), "-de", str(dsn), "-do", str(ses),
           "-mp", str(int(passes)), "-l", "en"]
    if threads:
        cmd += ["-mt", str(int(threads))]

    t0 = time.time()
    try:
        r = subprocess.run(
            cmd, capture_output=True, timeout=timeout_s,
            creationflags=_NO_WINDOW,
            # Freerouting 的日志用系统编码，强制 UTF-8 免得乱码
            env={**os.environ, "JAVA_TOOL_OPTIONS": "-Dfile.encoding=UTF-8"},
        )
    except subprocess.TimeoutExpired:
        raise LcedaApiError(f"Freerouting 超时（>{timeout_s}s）")
    except OSError as exc:
        raise LcedaApiError(f"启动 Freerouting 失败：{str(exc)[:120]}")

    text = ""
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            text = (r.stdout or b"").decode(enc) + \
                   (r.stderr or b"").decode(enc)
            break
        except (UnicodeDecodeError, LookupError):
            continue

    elapsed = round(time.time() - t0, 1)

    if not ses.is_file():
        raise LcedaApiError(
            "Freerouting 没产出 SES：\n" + "\n".join(_snippet(text, 6)))

    # 从日志里抠出评分
    score = unrouted = violations = None
    for line in text.splitlines():
        if "Auto-routing stage completed" in line or \
                "Optimization was completed" in line:
            import re as _re
            m = _re.search(r"score[:\s]+([\d.]+)", line)
            if m:
                score = float(m.group(1))
            m2 = _re.search(r"\((\d+) unrouted and (\d+) violations\)", line)
            if m2:
                unrouted, violations = int(m2.group(1)), int(m2.group(2))

    return {
        "ses": str(ses),
        "size": ses.stat().st_size,
        "elapsed_s": elapsed,
        "passes": int(passes),
        "score": score,
        "unrouted": unrouted,
        "violations": violations,
        "log": _snippet(text, 10),
    }


def patch_dsn_clearance(dsn_path, clear_mil=None, width_mil=None,
                        only_nets=None):
    """给导出的 DSN 打补丁：调大间距和线宽。

    ## 为什么需要

    嘉立创导出 DSN 时**不会带上挖槽区域（slot / cutout）**。
    实测这块板有 2 个机械槽孔，DRC 要求「挖槽到导线 >= 11.8mil」，
    但 DSN 里的规则只有 `(rule(clear 6.03))`（6mil）——
    Freerouting 根本不知道有槽孔存在，自然会把线布上去。

    而 `pcb_PrimitiveRegion` / `Polyline` / `Fill` 这些 API 里
    都读不到槽孔，所以没法在 API 层给 Freerouting 传禁区。

    **解法**：把 DSN 的全局间距调到覆盖最严的规则。
    这里挖槽要 11.8mil，那就给 12.5mil（留余量）。

    代价：所有线都要多留间距，布线更难、过孔可能变多。
    但对这块板来说，牺牲一点布线自由度换 DRC 干净是值得的。

    dsn_path     DSN 文件路径
    clear_mil    间距（mil）。None = 不改
    width_mil    线宽（mil）。None = 不改
    only_nets    只给这些网络加间距（列表）。None = 全部网络

    ## only_nets 的用处

    全局调大间距太伤：实测 12.5mil 时 11 个网络布不通、
    评分从 1000 掉到 700。

    而实际只要让 **VCC 那几条线**绕开槽孔就够。所以给指定网络
    单独加一份 `(class ... (rule (clearance ...)))`。

    返回改动的行数。
    """
    import re as _re

    p = Path(str(dsn_path))
    if not p.is_file():
        return 0
    text = p.read_text(encoding="utf-8", errors="replace")
    orig = text

    if clear_mil and not only_nets:
        # **不用正则匹配整个 rule 表达式**——括号嵌套容易写错。
        # 直接替换 "(clear 数字" 这个前缀，它出现在所有变体里：
        #   (rule(clear 6.03))
        #   (rule(clear 6.03 (type default_smd)))
        #   (rule(clear 6.03 (type smd_smd)))
        text = _re.sub(
            r"\(clear\s+[\d.]+",
            f"(clear {float(clear_mil):.2f}", text)
        # 每个网络还有自己的 (clearance 4.02)，D 是网络级规则，
        # 会覆盖上面的全局规则，必须一起改。
        text = _re.sub(
            r"\(clearance\s+[\d.]+",
            f"(clearance {float(clear_mil):.2f}", text)

    if width_mil:
        text = _re.sub(
            r"\(rule\(width\s+[\d.]+\)\)",
            f"(rule(width {float(width_mil):.2f}))", text)

    # 只给指定网络加间距
    if only_nets and clear_mil:
        # Specctra 的写法：
        #   (class VCC_CLASS VCC
        #     (rule (clearance 12.5))
        #   )
        # 放在 (network ...) 段的开头。
        decl = []
        for i, n in enumerate(only_nets):
            cls = f"WIDE_{i}"
            decl.append(
                "    (class " + cls + " " + n + chr(10) +
                "      (rule (clearance " +
                format(float(clear_mil), ".2f") + "))" + chr(10) +
                "    )" + chr(10))
        idx = text.find("(network")
        if idx >= 0:
            ins = text.find(chr(10), idx) + 1
            text = text[:ins] + "".join(decl) + text[ins:]

    if text != orig:
        p.write_text(text, encoding="utf-8")
        return sum(1 for a, b in zip(orig.splitlines(),
                                     text.splitlines()) if a != b)
    return 0


def route_pcb_via_api(api, pcb_uuid, work_dir=None, passes=10,
                      clear_first=True, clear_mil=None,
                      wide_nets=None):
    """完整流程：导出 DSN → Freerouting → 导回 SES。

    api       LcedaApi 实例（已 connect）
    pcb_uuid  要布的 PCB 文档 uuid
    work_dir  中间文件目录，默认 data/eprj/autoroute
    clear_first  布之前先清掉现有走线（默认 True）

    返回 dict：dsn / ses / 统计 / 导入结果
    """
    import base64

    wd = Path(str(work_dir or (Path.cwd() / "data" / "eprj" / "autoroute")))
    wd.mkdir(parents=True, exist_ok=True)
    stem = f"pcb_{pcb_uuid[:8]}"

    # 1) 打开 PCB 文档，确保画布上下文对
    api.call("dmt_EditorControl.openDocument", pcb_uuid)
    time.sleep(6)

    n_before = None
    try:
        lines = api.call("pcb_PrimitiveLine.getAll")
        n_before = len(lines) if lines else 0
    except LcedaApiError:
        pass

    if clear_first:
        # ⚠ **不要用 `pcb_Document.clearRouting`** —— 实测一调，
        # LCEDA 的页面连接直接断掉（Page.evaluate:
        # Connection closed while reading from the driver），整个
        # 编辑器要重启。改成用 PrimitiveLine.delete 一条条删。
        try:
            ids = api.eval_js(
                "(async () => {\n"
                "  try {\n"
                "    const ls = await window._EXTAPI_ROOT_"
                ".pcb_PrimitiveLine.getAll();\n"
                "    if (!ls) return '[]';\n"
                "    return JSON.stringify(ls.map(x => x.primitiveId));\n"
                "  } catch(e) { return '[]'; }\n"
                "})()"
            )
            id_list = json.loads(ids) if ids else []
            if id_list:
                api.call("pcb_PrimitiveLine.delete", id_list)
                time.sleep(2)
        except Exception:  # noqa: BLE001
            # 删不掉不致命，后面照布，只是会有旧线重叠
            pass

    # 2) 导出 DSN
    dsn = wd / f"{stem}.dsn"
    page = api.connect()
    code = (
        "(async () => {\n"
        "  try {\n"
        "    const f = await window._EXTAPI_ROOT_"
        ".pcb_ManufactureData.getDsnFile('AutoRoute_DSN');\n"
        "    if (!f) return JSON.stringify({__err:'getDsnFile 返回空'});\n"
        "    const buf = await f.arrayBuffer();\n"
        "    const u8 = new Uint8Array(buf);\n"
        "    let s = ''; const CH = 8192;\n"
        "    for (let i = 0; i < u8.length; i += CH)\n"
        "      s += String.fromCharCode.apply(null, "
        "u8.subarray(i, i + CH));\n"
        "    return JSON.stringify({__ok: btoa(s), size: u8.length});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"导出 DSN 失败：{out['__err']}")
    dsn.write_bytes(base64.b64decode(out["__ok"]))

    # 给 DSN 打补丁：嘉立创导出时丢了挖槽区域，只能靠加大间距兜底
    if clear_mil:
        changed = patch_dsn_clearance(
            dsn, clear_mil=clear_mil, only_nets=wide_nets)
        if changed:
            print(f"  （DSN 间距调到 {clear_mil}mil，改了 {changed} 行）")

    # 3) Freerouting
    ses = wd / f"{stem}.ses"
    fr = route_with_freerouting(dsn, ses, passes=passes)

    # 4) 导回 SES
    b64 = base64.b64encode(ses.read_bytes()).decode()
    code2 = (
        "(async () => {\n"
        "  try {\n"
        f"    const bin = atob('{b64}');\n"
        "    const u8 = new Uint8Array(bin.length);\n"
        "    for (let i = 0; i < bin.length; i++) "
        "u8[i] = bin.charCodeAt(i);\n"
        "    const f = new File([u8], 'autoroute.ses');\n"
        "    const r = await window._EXTAPI_ROOT_.pcb_Document"
        ".importAutoRouteSesFile(f);\n"
        "    return JSON.stringify({__ok: r});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out2 = json.loads(page.evaluate(code2))
    if "__err" in out2:
        raise LcedaApiError(f"导入 SES 失败：{out2['__err']}")
    time.sleep(5)

    n_after = None
    try:
        lines = api.call("pcb_PrimitiveLine.getAll")
        n_after = len(lines) if lines else 0
    except LcedaApiError:
        pass

    vias = None
    try:
        v = api.call("pcb_PrimitiveVia.getAll")
        vias = len(v) if v else 0
    except LcedaApiError:
        pass

    return {
        "dsn": str(dsn), "dsn_size": dsn.stat().st_size,
        "ses": fr["ses"], "ses_size": fr["size"],
        "elapsed_s": fr["elapsed_s"], "score": fr["score"],
        "unrouted": fr["unrouted"], "violations": fr["violations"],
        "lines_before": n_before, "lines_after": n_after,
        "vias": vias,
        "imported": out2["__ok"],
        "log": fr["log"],
    }

# ---------- 自动布局 ----------

def get_layout_json(api, work_dir=None):
    """导出布局数据（板框、元件、封装、原理图连接关系）。"""
    page = api.connect()
    code = (
        "(async () => {\n"
        "  try {\n"
        "    const f = await window._EXTAPI_ROOT_.pcb_ManufactureData"
        ".getAutoLayoutJsonFile('AutoLayout_Json');\n"
        "    if (!f) return JSON.stringify({__err:'返回空'});\n"
        "    const t = await f.text();\n"
        "    return JSON.stringify({__ok: t});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"导出布局失败：{out['__err']}")
    return out["__ok"]


def enrich_with_3d(api, data):
    """给布局数据补上元件的 3D 模型名（真实本体尺寸）。

    ## 为什么需要

    `getAutoLayoutJsonFile()` 导出**没有** 3D 模型信息：
        {name, footprint, height, value, rotation, nets, location, layer, lock}

    但 3D 模型名里带精确的本体尺寸：
        KEY-TH_4P-L6.0-W6.0-H10.0-LS6.5-P3.9  → 6.0 x 6.0
        BEEP-TH_BD15.0-P7.60-D1.0             → 直径 15.0

    这才是元件**真实占地**。只看焊盘的话，按键焊盘 6.5x3.9、
    键帽却是 6x6——按焊盘摆，键帽就压在一起了（3D 视图里看得见）。

    从 `pcb_PrimitiveComponent.getState_Model3D()` 拿模型名，
    写进每个元件的 `model3d_name`。
    """
    page = api.connect()
    js = (
        "(async () => {"
        "  try {"
        "    const comps = await window._EXTAPI_ROOT_"
        ".pcb_PrimitiveComponent.getAll() || [];"
        "    const out = [];"
        "    for (const c of comps) {"
        "      let nm = '';"
        "      try {"
        "        const m = c.getState_Model3D && c.getState_Model3D();"
        "        nm = (m && m.name) ? m.name : '';"
        "      } catch (e) {}"
        "      out.push(c.designator + '|' + nm);"
        "    }"
        "    return out.join(';');"
        "  } catch (e) {"
        "    return 'ERR:' + e.message;"
        "  }"
        "})()"
    )
    raw = page.evaluate(js)
    if not raw or str(raw).startswith("ERR"):
        return data

    names = {}
    for line in str(raw).split(";"):
        d, _, n = line.partition("|")
        if d:
            names[d.strip()] = n.strip()

    for ref, c in (data.get("components") or {}).items():
        nm = names.get(ref)
        if nm:
            c["model3d_name"] = nm
    return data



def import_layout_json(api, data_text):
    """把改好的布局数据导回嘉立创。"""
    import base64

    page = api.connect()
    b64 = base64.b64encode(
        data_text.encode("utf-8") if isinstance(data_text, str)
        else data_text).decode()
    code = (
        "(async () => {\n"
        "  try {\n"
        f"    const bin = atob('{b64}');\n"
        "    const u8 = new Uint8Array(bin.length);\n"
        "    for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);\n"
        "    const f = new File([u8], 'layout.json', "
        "{type: 'application/json'});\n"
        "    const r = await window._EXTAPI_ROOT_.pcb_Document"
        ".importAutoLayoutJsonFile(f);\n"
        "    return JSON.stringify({__ok: r});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"导入布局失败：{out['__err']}")
    return out["__ok"]


def auto_place(api, pcb_uuid, iterations=150000, dry_run=False,
               work_dir=None, force=True, from_scratch=True,
               use_clusters=True, gap_mm=None, w_density=None,
               analytic_iters=400):
    """自动布局完整流程。

    pcb_uuid    要布局的 PCB
    iterations  模拟退火扰动次数。20000 够 30 个元件（几秒），
                60000 质量更好（十几秒）
    dry_run     True 只计算不导回（返回数据给人看）
    force       总是采纳退火结果。默认 True，
                因为它是全局搜索，不像力导向那样会在局部最优震荡

    返回 dict：优化前后的连线总长、移动了多少元件、数据文件路径。
    """
    from . import pcb_layout as PL

    wd = Path(str(work_dir or (Path.cwd() / "data" / "eprj" / "layout")))
    wd.mkdir(parents=True, exist_ok=True)

    api.call("dmt_EditorControl.openDocument", pcb_uuid)
    time.sleep(5)

    raw = get_layout_json(api)
    data = json.loads(raw)
    # 补 3D 模型名 —— 真实元件尺寸的唯一可靠来源
    data = enrich_with_3d(api, data)

    before = PL.wire_length(data)

    # **从零布局要先做两件事，否则退火只是在乱挪：**
    #
    # 1. 功能聚类（pcb_cluster.py）：串联电阻链、去耦电容、晶振组
    #    绑成块，退火时整块移动。不聚类的话 27 个元件当 27 个独立
    #    个体，出来就是"每个都在该在的位置附近、但整体一盘散沙"。
    # 2. 紧凑初始摆放：按元件实际尺寸排网格。松散起点 HPWL 1118、
    #    60 秒只能降到 485；紧凑起点 747，同样时间能到 382。
    # ## 从零布局的完整流程（实测 HPWL 只比人工布局差 1.4%）
    #
    #   ① 功能聚类 + 紧凑初始摆放    HPWL 1006
    #   ② ePlace 解析式全局定位       HPWL  260（但重叠 198）
    #   ③ 合法化                       HPWL  326（重叠归零）
    #   ④ 模拟退火精修                 HPWL  252
    #
    # 参照：同一块板人工布局 HPWL 249.0。
    #
    # **②③④ 缺一不可**：
    #   - 没有 ②，退火从 1006 起步，30 万次才到 278
    #   - 没有 ③，退火第一步全力解重叠，把 ② 的好结构拆了（296→354）
    clusters_list = []
    if from_scratch:
        try:
            from . import pcb_cluster as PC
            from . import pcb_analytic as PA

            clusters_list = PC.build_clusters(data)
            data = PC.initial_placement(data, clusters_list)

            # ② 解析式全局定位
            data, an_stats = PA.analytic_place(
                data, clusters=clusters_list,
                iterations=int(analytic_iters))
            stats_pre = {"analytic": an_stats}

            # ③ 先合法化——**顺序很关键**
            #    解析式留下的重叠有 190+，直接退火的话退火会
            #    全力解重叠，把刚算好的全局结构拆掉。
            data, _ = PL.legalize(data, passes=250)
        except Exception:  # noqa: BLE001
            pass

    data2, stats = PL.optimize_layout(
        data, iterations=iterations, force=force,
        gap_mm=gap_mm if gap_mm is not None else 0.3,
        w_density=w_density if w_density is not None else 0.0,
        use_clusters=use_clusters)

    # **退火之后必须合法化**：退火留下的布局是好的但不合法
    # （courtyard 互相接触、元件可能伸出板外）。
    # 照 dodplace 的 legalize.c：先 clamp 进板内，再用最小平移向量
    # 反复解重叠。
    data2, legal = PL.legalize(data2, passes=150)
    stats["legalize"] = legal
    after = PL.wire_length(data2)

    # 存一份改好的
    out = wd / f"layout_{pcb_uuid[:8]}.json"
    out.write_text(json.dumps(data2, ensure_ascii=False),
                   encoding="utf-8")

    ok = None
    if not dry_run:
        ok = import_layout_json(
            api, json.dumps(data2, ensure_ascii=False))
        time.sleep(4)

    return {
        "wire_before": before,
        "wire_after": after,
        "improvement_pct": round(
            (before - after) * 100 / before, 1) if before else 0,
        "moved": stats.get("moved", 0),
        "components": stats.get("components", 0),
        "board_mm": stats.get("board_mm"),
        "imported": ok,
        "json_path": str(out),
        "dry_run": bool(dry_run),
    }

# ---------- 画原理图 ----------

def _find_schematic_page(api):
    """找当前工程的原理图页 uuid。

    ⚠ **要打开的是 page，不是 schematic。**
    `dmt_Board.getAllBoardsInfo()` 返回的结构是：

        board.schematic.uuid          = "4bb2899e2630cfc3"（容器）
        board.schematic.page[0].uuid  = "7bc6e3495bc1c0a1"（真正的页）

    实测用容器 uuid 调 `openDocument` 会失败，页面跳回 PCB。
    必须用 page 的 uuid。
    """
    boards = api.call("dmt_Board.getAllBoardsInfo") or []
    for b in boards:
        sch = b.get("schematic") or {}
        for page in (sch.get("page") or []):
            uid = page.get("uuid")
            if uid:
                return uid, sch.get("uuid")
    return None, None


def open_schematic(api):
    """打开当前工程的原理图页。返回 page uuid。"""
    page_uuid, _ = _find_schematic_page(api)
    if not page_uuid:
        raise LcedaApiError("这个工程里没有原理图页")
    api.call("dmt_EditorControl.openDocument", page_uuid)
    time.sleep(6)
    return page_uuid


def schematic_components(api):
    """列出原理图里已有的元件。"""
    page = api.connect()
    code = (
        "(async () => {\n"
        "  try {\n"
        "    const cs = await window._EXTAPI_ROOT_"
        ".sch_PrimitiveComponent.getAll();\n"
        "    return JSON.stringify({__ok: (cs || []).map(c => ({\n"
        "      id: c.primitiveId, name: c.name, designator: c.designator,\n"
        "      x: c.x, y: c.y, rotation: c.rotation\n"
        "    }))});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"读原理图元件失败：{out['__err']}")
    return out["__ok"]


def place_component(api, device_uuid, library_uuid, x, y,
                    rotation=0, mirror=False, add_to_bom=True,
                    add_to_pcb=True):
    """在原理图里放一个元件。

    device_uuid / library_uuid 来自 `sch_image.search_device()`。
    `add_to_pcb=True` 时嘉立创会自动把封装同步到 PCB ——
    这是"原理图 PCB 一次搞定"的关键。

    坐标单位是 mil（嘉立创原理图默认 0.1inch 栅格）。
    """
    page = api.connect()
    code = (
        "(async () => {\n"
        "  try {\n"
        "    const res = await window._EXTAPI_ROOT_.sch_PrimitiveComponent"
        ".create(\n"
        f"      {{libraryUuid: {json.dumps(library_uuid)}, "
        f"uuid: {json.dumps(device_uuid)}}},\n"
        f"      {float(x)}, {float(y)}, undefined, {float(rotation)},\n"
        f"      {str(bool(mirror)).lower()}, "
        f"{str(bool(add_to_bom)).lower()}, "
        f"{str(bool(add_to_pcb)).lower()});\n"
        "    return JSON.stringify({__ok: res ? res.primitiveId : null});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"放元件失败（{device_uuid[:10]}）："
                            f"{out['__err']}")
    return out["__ok"]


def place_wire(api, points):
    """画一根导线。points 是 [[x1,y1],[x2,y2],...] 的坐标列表。"""
    page = api.connect()
    code = (
        "(async () => {\n"
        "  try {\n"
        "    const res = await window._EXTAPI_ROOT_.sch_PrimitiveWire"
        ".create(" + json.dumps(points) + ");\n"
        "    return JSON.stringify({__ok: res ? res.primitiveId : null});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"画导线失败：{out['__err']}")
    return out["__ok"]


def place_net_flag(api, net_name, x, y, kind="power"):
    """放一个电源/地网络标号。

    kind: power(电源) / ground(地)
    这样不用画线就能把多个引脚接到同一网络 —— 原理图会干净很多。
    """
    page = api.connect()
    flag = "ground" if str(kind).lower() in ("ground", "gnd", "地") \
        else "power"
    code = (
        "(async () => {\n"
        "  try {\n"
        "    const res = await window._EXTAPI_ROOT_.sch_PrimitiveComponent"
        f".createNetFlag({json.dumps(flag)}, {json.dumps(net_name)}, "
        f"{float(x)}, {float(y)});\n"
        "    return JSON.stringify({__ok: res ? res.primitiveId : null});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"放网络标号失败：{out['__err']}")
    return out["__ok"]


def delete_schematic_primitive(api, primitive_id):
    """删掉一个原理图图元（元件/导线）。"""
    page = api.connect()
    code = (
        "(async () => {\n"
        "  try {\n"
        "    const r = await window._EXTAPI_ROOT_.sch_PrimitiveComponent"
        f".delete({json.dumps(primitive_id)});\n"
        "    return JSON.stringify({__ok: r});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"删图元失败：{out['__err']}")
    return out["__ok"]


def _auto_layout_positions(items, x0=1000, y0=1000, cols=6,
                           dx=800, dy=600):
    """给要放的元件排个简单的网格位置。

    ## 为什么按网格而不是优化

    原理图和 PCB 不一样：原理图追求**可读性**（一目了然），
    不是走线最短。所以按功能分组排成网格，比力导向更合适。

    dx/dy 单位是 mil。800mil = 20.3mm，600mil = 15.2mm，
    对 LQFP-48 这种大芯片也够放。
    """
    out = []
    for i, it in enumerate(items):
        r, c = divmod(i, cols)
        out.append({
            **it,
            "x": x0 + c * dx,
            "y": y0 + r * dy,
        })
    return out


def build_schematic(api, components, add_to_pcb=True,
                    start_x=1000, start_y=1000, cols=6,
                    dry_run=False, skip_existing=True):
    """把元件清单放进原理图。

    components 是 `sch_image.resolve_components()` 的结果，
    每个要有 `matched`（内含 uuid / library_uuid）。

    ## 只放能确定的

    `status != "matched"` 的直接跳过并在结果里列出来 ——
    **绝不编 uuid 塞个错的元件进去**。

    返回 dict：placed / skipped / failed。
    """
    existing = set()
    if skip_existing:
        try:
            for c in schematic_components(api):
                d = str(c.get("designator") or "").strip()
                if d:
                    existing.add(d)
        except LcedaApiError:
            pass

    ready = []
    skipped = []
    for c in (components or []):
        ref = str(c.get("ref") or "").strip()
        m = c.get("matched")
        if not ref:
            continue
        if c.get("status") != "matched" or not m:
            skipped.append({"ref": ref, "why": "器件没匹配上"})
            continue
        if not m.get("uuid") or not m.get("library_uuid"):
            skipped.append({"ref": ref, "why": "缺 uuid"})
            continue
        if ref in existing:
            skipped.append({"ref": ref, "why": "原理图里已经有了"})
            continue
        ready.append({"ref": ref, "value": c.get("value"),
                      "device": m})

    ready = _auto_layout_positions(
        ready, x0=start_x, y0=start_y, cols=cols)

    if dry_run:
        return {
            "placed": [], "skipped": skipped, "failed": [],
            "plan": [{"ref": r["ref"], "x": r["x"], "y": r["y"],
                      "device": r["device"].get("name")}
                     for r in ready],
            "dry_run": True,
        }

    placed, failed = [], []
    for r in ready:
        try:
            pid = place_component(
                api, r["device"]["uuid"], r["device"]["library_uuid"],
                r["x"], r["y"], add_to_pcb=add_to_pcb)
            placed.append({"ref": r["ref"], "id": pid,
                           "x": r["x"], "y": r["y"],
                           "device": r["device"].get("name")})
        except LcedaApiError as exc:
            failed.append({"ref": r["ref"], "err": str(exc)[:120]})

    return {"placed": placed, "skipped": skipped, "failed": failed,
            "dry_run": False}

# ---------- 铺铜管理 ----------

def list_pours(api):
    """列出当前 PCB 的所有铺铜。"""
    page = api.connect()
    code = (
        "(async () => {\n"
        "  try {\n"
        "    const root = window._EXTAPI_ROOT_;\n"
        "    const ps = await root.pcb_PrimitivePour.getAll();\n"
        "    const ds = await root.pcb_PrimitivePoured.getAll();\n"
        "    const fills = {};\n"
        "    (ds || []).forEach(d => {\n"
        "      try { fills[d.pourPrimitiveId] = (d.pourFills||[]).length; }\n"
        "      catch (e) {}\n"
        "    });\n"
        "    return JSON.stringify({__ok: (ps || []).map(p => {\n"
        "      try {\n"
        "        return {id: p.primitiveId, net: p.net, layer: p.layer,\n"
        "                name: p.pourName, priority: p.pourPriority,\n"
        "                fills: fills[p.primitiveId] || 0};\n"
        "      } catch (e) { return {err: e.message}; }\n"
        "    })});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"读铺铜失败：{out['__err']}")
    return out["__ok"]


def delete_pours(api, pour_ids=None):
    """删掉铺铜。不给 id 就全删。

    ⚠ **这会改真实工程。** 调用方要先确认。
    """
    page = api.connect()
    if pour_ids is None:
        pour_ids = [p["id"] for p in list_pours(api) if p.get("id")]
    if not pour_ids:
        return 0
    code = (
        "(async () => {\n"
        "  try {\n"
        "    const r = await window._EXTAPI_ROOT_.pcb_PrimitivePour"
        f".delete({json.dumps(pour_ids)});\n"
        "    return JSON.stringify({__ok: r});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"删铺铜失败：{out['__err']}")
    return len(pour_ids)


def board_outline_mm(api):
    """拿到板框范围（mm）。从布局数据里读，最可靠。"""
    raw = get_layout_json(api)
    data = json.loads(raw)
    outline = data.get("boardOutline") or {}
    bbox = outline.get("bbox")
    if not bbox or len(bbox) < 4:
        raise LcedaApiError("拿不到板框")
    x0, x1 = min(float(bbox[0]), float(bbox[1])), \
        max(float(bbox[0]), float(bbox[1]))
    y0, y1 = min(float(bbox[2]), float(bbox[3])), \
        max(float(bbox[2]), float(bbox[3]))
    return {"x0": x0, "x1": x1, "y0": y0, "y1": y1,
            "w": x1 - x0, "h": y1 - y0}


def create_pour(api, net, layer, x0, y0, w, h,
                name=None, priority=1, line_width=0.2):
    """建一块矩形铺铜。

    ## 只建边框，铜皮要嘉立创自己算

    `create()` 返回的是 POUR（边框定义）。POURED（实际铜皮多边形）
    由嘉立创在合适的时候生成。实测建完马上查 `pcb_PrimitivePoured`
    返回空 —— 这不代表失败，只是还没算。

    触发重算的办法：在嘉立创里点一下"重新铺铜"，或者保存重开。
    API 没有"重算"接口。
    """
    page = api.connect()
    code = (
        "(async () => {\n"
        "  try {\n"
        "    const root = window._EXTAPI_ROOT_;\n"
        "    const poly = root.pcb_MathPolygon.createPolygon(\n"
        f"      ['R', {float(x0)}, {float(y0)}, "
        f"{float(w)}, {float(h)}, 0, 0]);\n"
        "    if (!poly) return JSON.stringify({__err: '多边形创建失败'});\n"
        "    const p = await root.pcb_PrimitivePour.create(\n"
        f"      {json.dumps(net)}, {int(layer)}, poly, 'solid', false,\n"
        f"      {json.dumps(name or ('POUR_L' + str(layer)))}, "
        f"{int(priority)}, {float(line_width)}, false);\n"
        "    return JSON.stringify({__ok: p ? p.primitiveId : null});\n"
        "  } catch (e) {\n"
        "    return JSON.stringify({__err: (e && e.message) || String(e)});\n"
        "  }\n"
        "})()"
    )
    out = json.loads(page.evaluate(code))
    if "__err" in out:
        raise LcedaApiError(f"建铺铜失败：{out['__err']}")
    return out["__ok"]


def repour(api, net="GND", layers=None, dry_run=False):
    """重铺铜：删掉现有的，按当前板框重建。

    ## 为什么需要这个

    DRC 里 75% 的错误是「铺铜区域到导线/过孔/钻孔」。
    根因：POURED（实际铜皮多边形）是按**布线之前**的走线算的。
    重新布线后走线变了，旧铜皮和新线错位，就全部报间距错误。

    实测：删掉铺铜后 DRC 从 440 降到 298，
    331 个铺铜相关错误全部消失。

    ## 但重建的铜皮不会自动算出来

    实测 `create()` 完立刻查 `pcb_PrimitivePoured` 是空的。
    嘉立创没有"重算铺铜"的 API，得在界面里点一下。

    所以这个函数返回 `needs_ui_repour: True`，
    调用方要告诉用户"去嘉立创里点一下重新铺铜"。
    """
    outline = board_outline_mm(api)
    if layers is None:
        layers = [1, 2]

    before = list_pours(api)
    if dry_run:
        return {
            "before": before,
            "outline": outline,
            "will_create": [{"net": net, "layer": lay} for lay in layers],
            "dry_run": True,
        }

    deleted = delete_pours(api)
    time.sleep(2)

    created = []
    for lay in layers:
        try:
            pid = create_pour(
                api, net, lay,
                outline["x0"], outline["y0"],
                outline["w"], outline["h"])
            created.append({"id": pid, "net": net, "layer": lay})
        except LcedaApiError as exc:
            created.append({"error": str(exc)[:100], "layer": lay})
        time.sleep(1)

    time.sleep(3)
    after = list_pours(api)
    fill_total = sum(p.get("fills", 0) for p in after)

    return {
        "deleted": deleted,
        "created": created,
        "before": before,
        "after": after,
        "fills": fill_total,
        "outline": outline,
        "needs_ui_repour": fill_total == 0,
    }
