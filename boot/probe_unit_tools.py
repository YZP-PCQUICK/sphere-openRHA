"""27 个 try_* 工具处理器的测试（用假适配器覆盖全分支）。

## 为什么要注入假适配器
每个 `try_xxx` 开头都是：

    if not getattr(self, "matlab", None):
        return text, False

真实环境里没装这个软件就直接退出，**内部所有分支永远跑不到**。
这正好解释了为什么这些代码覆盖率这么低、bug 这么多——它们从没被
执行过。

所以测试里注入一个"万能假适配器"：任何属性访问都返回一个可调用
对象，调用返回 `(True, "ok")`。这样处理器会走完全部解析/校验/
分发逻辑，而**绝不会真的启动软件**。

用法：
    python boot/probe_unit_tools.py
"""

import sys
import traceback
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS = [0]
FAIL = []
CUR = ["?"]
ERR = []


def check(cond, what):
    if cond:
        PASS[0] += 1
    else:
        FAIL.append(f"{CUR[0]} :: {what}")
        print(f"  ❌ {what}")


def eq(got, want, what=""):
    check(got == want, f"{what} got={got!r} want={want!r}")


def boom(what):
    FAIL.append(f"{CUR[0]} :: {what}")
    print(f"  ❌ {what}")


class FakeAdapter:
    """万能假适配器：任何属性都返回可调用桩。

    **返回值必须按方法名区分类型**——真实适配器的约定不统一：
      - `eval_expr` / `build` / `run` 多数返回 (ok: bool, 说明: str)
      - `list_*` / `get_*` / `read_*` 返回 list 或 dict
      - `available()` / `status()` 返回 bool / str
    原来一律返回 (True, "ok")，vmware/rdp/adobe/gui 拿去做
    `" ".join(...)` / `[...]` / `.get(...)` 就炸了。
    那是**假适配器的错，不是产品代码的错**。
    """

    _LIST_PREFIX = ("list", "get_all", "snapshots", "comps", "devices",
                    "elements", "windows")
    _DICT_PREFIX = ("get", "read", "info", "status_")

    def __init__(self, name="fake"):
        self._name = name

    def available(self):
        return True

    def status(self):
        return "假适配器"

    def __bool__(self):
        return True

    def __getattr__(self, item):
        if item.startswith("__"):
            raise AttributeError(item)
        return _make_stub(item)


# **每个适配器方法的真实返回类型不一样，必须逐个对。**
# 实测踩过的坑：
#   vm.list_running()    → 纯 list[str]     （不是元组！）
#   rd.list_profiles()   → 纯 list[dict]
#   ad.list_comps()      → (list, note) 二元组
#   gui.run_steps()      → (dict, note)
# 一律给 (True,"ok") 会让 `NL.join(running)` 拿到 bool 炸掉，
# 一律给 [] 会让 `comps, note = ...` 解包失败。
_RETURNS = {
    # 纯列表
    "list_running": lambda: ["测试机"],
    "list_profiles": lambda: [{"name": "测试", "host": "1.2.3.4"}],
    "list_snapshots": lambda: ["快照1"],
    "list_pours": lambda: [],
    "list_elements": lambda: [],
    # 二元组 (list, note)
    "list_comps": lambda: ([], "ok"),
    # 二元组 (dict, note)
    "run_steps": lambda: ({}, "ok"),
    # 纯 dict
    "status": lambda: {},
}


def _make_stub(item):
    low = item.lower()

    def _stub(*a, **kw):
        fn = _RETURNS.get(low)
        if fn:
            return fn()
        if low.startswith(("get_all", "devices", "elements", "windows")):
            return []
        if low.startswith(("get", "read", "info", "status_")):
            return {}
        if low in ("is_running", "alive", "exists", "ok"):
            return True
        return (True, "ok")

    return _stub


# (方法名, 标记文本, adapter 属性名, 期望能识别)
CASES = [
    ("try_solidworks", '【实体】{"op":"建模","shapes":[{"type":"cube","size":2}]}',
     "solidworks"),
    ("try_cad", '【图纸】{"op":"新建","path":"x.dxf"}', "cad"),
    ("try_keil", '【编译】{"op":"build"}', "keil"),
    ("try_origin", '【图表】{"op":"plot"}', "origin"),
    ("try_launch", '【打开】{"app":"notepad"}', "launcher"),
    ("try_openclaw", '【外挂】做个东西', "openclaw"),
    ("try_lceda", '【嘉立创】{"op":"open"}', "lceda"),
    ("try_eprj", '【PCB】{"op":"read","path":"x.eprj"}', None),
    ("try_vmware", '【VMware】{"op":"list"}', "vmware"),
    ("try_rdp", '【远程桌面】{"op":"list"}', "rdp"),
    ("try_matlab", '【MATLAB】{"op":"eval","code":"1+1"}', "matlab"),
    ("try_c4d", '【C4D】{"op":"build","shapes":[{"type":"cube"}]}', "c4d"),
    ("try_adobe", '【AE】{"op":"comps","project":"x.aep"}', "adobe"),
    ("try_photoshop", '【PS】{"op":"info","path":"x.png"}', "photoshop"),
    ("try_lingo", '【LINGO】{"op":"run"}', "lingo"),
    ("try_creo", '【Creo】{"op":"replay"}', "creo"),
    ("try_word", '【文档】{"title":"t","content":"c"}', None),
    ("try_images", '【图片】{"op":"info"}', "images"),
    ("try_send_file", '【发文件】{"path":"x"}', None),
    ("try_gui", '【点屏幕】{"op":"click"}', "gui"),
]


def make_router(cfg):
    from bot.main import build

    _llm, _mem, R, _k = build(cfg)
    R.wxdesk = None
    R.qqdesk = None
    return R


def install_fakes(R):
    for _m, _t, attr in CASES:
        if attr:
            try:
                setattr(R, attr, FakeAdapter(attr))
            except Exception:  # noqa: BLE001
                pass


def call(R, meth, text, sender="u1"):
    fn = getattr(R, meth, None)
    if fn is None:
        return None, None, "方法不存在"
    try:
        out, hit = fn(text, sender)
        return out, hit, ""
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc().strip().splitlines()
        return None, None, f"{type(exc).__name__}: {exc} @ {tb[-2] if len(tb) > 1 else ''}"


def main():
    from bot.config import load_config

    cfg = load_config()

    # ============ A. 有假适配器：全覆盖 ============
    R = make_router(cfg)
    install_fakes(R)

    CUR[0] = "有适配器-正常调用"
    for meth, marker, _attr in CASES:
        out, hit, err = call(R, meth, marker + " 补充")
        if err:
            boom(f"{meth} 抛异常 {err}")
            continue
        check(hit is True, f"{meth} 认出标记")
        check(isinstance(out, str), f"{meth} 返回字符串")

    CUR[0] = "不认领普通聊天"
    for meth, _marker, _attr in CASES:
        out, hit, err = call(R, meth, "今天天气真不错，随便聊聊。")
        if err:
            boom(f"{meth} 普通文本抛异常 {err}")
            continue
        check(hit is False, f"{meth} 不认领普通聊天")

    CUR[0] = "空文本"
    for meth, _marker, _attr in CASES:
        out, hit, err = call(R, meth, "")
        if err:
            boom(f"{meth} 空文本抛异常 {err}")
            continue
        check(hit is False, f"{meth} 空文本不认领")

    CUR[0] = "坏JSON"
    for meth, marker, _attr in CASES:
        head = marker.split("{")[0].rstrip("】] ")
        tool = head.replace("[", "").replace("【", "")
        bad = tool + "】{" + '这不是 JSON'
        out, hit, err = call(R, meth, bad)
        if err:
            boom(f"{meth} 坏 JSON 抛异常 {err}")
            continue
        check(isinstance(out, str), f"{meth} 坏 JSON 返回字符串，没崩")

    CUR[0] = "只有标记"
    for meth, marker, _attr in CASES:
        # 只保留标记本身，去掉 JSON
        idx = marker.find("{")
        head = (marker[:idx] if idx > 0 else marker).rstrip()
        out, hit, err = call(R, meth, head)
        if err:
            boom(f"{meth} 只有标记抛异常 {err}")
            continue
        check(isinstance(out, str), f"{meth} 只有标记返回字符串")

    CUR[0] = "空sender"
    for meth, marker, _attr in CASES:
        out, hit, err = call(R, meth, marker, "")
        if err:
            boom(f"{meth} 空 sender 抛异常 {err}")
            continue
        check(isinstance(out, str), f"{meth} 空 sender 返回字符串")

    # ============ B. 无适配器：必须安全退出 ============
    # 注意：try_launch / try_word / try_send_file **本来就不依赖**
    # 外部适配器（启动器是本机的、写文档/发文件是纯文件操作），
    # 它们即使没有 adapter 也会认领自己的标记。这是对的，不算失败。
    CUR[0] = "无适配器安全退出"
    NO_ADAPTER_NEEDED = {"try_launch", "try_word", "try_send_file"}
    R2 = make_router(cfg)
    for _m, _t, attr in CASES:
        if attr:
            try:
                setattr(R2, attr, None)
            except Exception:  # noqa: BLE001
                pass
    for meth, marker, _attr in CASES:
        out, hit, err = call(R2, meth, marker + " 补充")
        if err:
            boom(f"{meth} 无适配器抛异常 {err}")
            continue
        check(isinstance(out, str), f"{meth} 无适配器返回字符串")
        if meth in NO_ADAPTER_NEEDED:
            continue
        check(hit is False, f"{meth} 无适配器不认领（交给别的路）")

    print("\n" + "=" * 60)
    print(f"通过 {PASS[0]}，失败 {len(FAIL)}")
    if FAIL:
        print("\n失败明细：")
        for f in FAIL[:50]:
            print("  " + f)
        if len(FAIL) > 50:
            print(f"  …共 {len(FAIL)} 条")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
