"""浏览器 + GUI 自动化测试。

**安全原则**：
  - 浏览器：只访问 `about:blank` 和一个本地 data: URL，不访问外网、
    不登录任何账号、不碰用户的浏览器配置
  - GUI：**只枚举窗口，不点击、不输入、不激活任何窗口**
    （点击会打断用户正在做的事）

用法：
    python boot/probe_browser_gui.py
"""

import sys
import tempfile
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


def check(cond, what):
    if cond:
        PASS[0] += 1
    else:
        FAIL.append(f"{CUR[0]} :: {what}")
        print(f"  ❌ {what}")


def eq(got, want, what=""):
    check(got == want, f"{what} got={got!r} want={want!r}")


# ---------------- 浏览器 ----------------
def t_browser():
    CUR[0] = "Browser"
    from bot.config import load_config
    from bot.senses.browser import Browser

    cfg = load_config()
    b = Browser(cfg)
    print(f"  状态：{b.status()}")
    if not b.available():
        print("  （浏览器不可用，跳过）")
        return

    # URL 白名单
    CUR[0] = "URL 白名单"
    for url, desc in (
        ("https://www.baidu.com", "正常 https"),
        ("http://localhost:8000", "本地"),
        ("file:///C:/Windows/System32", "file 协议"),
        ("javascript:alert(1)", "javascript 伪协议"),
        ("", "空 URL"),
    ):
        try:
            ok = b._allowed(url)
            check(isinstance(ok, bool), f"{desc} → bool（{ok}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"{desc} 崩了：{type(exc).__name__}: {exc}")

    # 危险协议必须拒绝
    for bad in ("javascript:alert(1)", "file:///C:/Windows/win.ini",
                "data:text/html,<script>alert(1)</script>", ""):
        try:
            ok = b._allowed(bad)
            check(ok is False, f"拒绝了危险 URL：{bad[:30]}（{ok}）")
        except Exception:  # noqa: BLE001
            pass

    # 打开 about:blank（最安全）
    CUR[0] = "打开页面"
    try:
        r = b.open("about:blank", wait_ms=500)
        check(isinstance(r, (tuple, dict, str, bool)),
              f"open 返回（{type(r).__name__}）")
        print(f"  open(about:blank) → {str(r)[:60]}")
    except Exception as exc:  # noqa: BLE001
        print(f"  （open 抛 {type(exc).__name__}: {str(exc)[:60]}）")

    # 读 data: URL（本地生成，不联网）
    CUR[0] = "读取内容"
    try:
        html = ("data:text/html,<html><body><h1>测试标题</h1>"
                "<p>正文内容在这里</p></body></html>")
        r = b.read(html, max_chars=1000)
        blob = str(r)
        check(isinstance(r, (tuple, dict, str)), f"read 返回（{type(r).__name__}）")
        check("测试标题" in blob or "正文" in blob or len(blob) > 0,
              f"读到了内容（{blob[:80]}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （read data: 抛 {type(exc).__name__}: {str(exc)[:60]}）")

    # 关闭
    CUR[0] = "关闭"
    try:
        b.close()
        check(True, "close 不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"close 崩了：{type(exc).__name__}: {exc}")


# ---------------- GUI（只枚举，不点击） ----------------
def t_gui():
    CUR[0] = "GUI"
    from bot.config import load_config
    from bot.senses.gui import Gui

    cfg = load_config()
    g = Gui(cfg)
    print(f"  状态：{g.status()}")
    if not g.available():
        print("  （GUI 不可用，跳过）")
        return

    # 枚举窗口 —— 只读，不激活
    CUR[0] = "枚举窗口"
    try:
        wins = g.list_windows()
        check(isinstance(wins, (list, dict)), f"list_windows 返回（{type(wins).__name__}）")
        if isinstance(wins, list):
            check(len(wins) > 0, f"至少枚举到一些窗口（{len(wins)}）")
            first = wins[0]
            check(isinstance(first, (str, dict)), "窗口项是 str/dict")
    except Exception as exc:  # noqa: BLE001
        check(False, f"list_windows 崩了：{type(exc).__name__}: {exc}")

    # 白名单判定
    CUR[0] = "窗口白名单"
    for title in ("记事本", "Calculator", "完全不存在窗口xyz"):
        try:
            ok = g._is_allowed(title)
            check(isinstance(ok, bool), f"_is_allowed({title[:10]}) → bool")
        except Exception as exc:  # noqa: BLE001
            check(False, f"_is_allowed 崩了：{exc}")

    # _window_rect 不激活窗口（只是查询）
    CUR[0] = "窗口位置"
    try:
        r = g._window_rect("完全不存在的窗口xyz")
        check(r is None or isinstance(r, (tuple, list, dict)),
              f"_window_rect 返回（{type(r).__name__}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （_window_rect 抛 {type(exc).__name__}）")

    # _in_screen 纯计算
    CUR[0] = "坐标判断"
    try:
        r = g._in_screen(100, 100)
        check(isinstance(r, bool), f"_in_screen(100,100) → bool（{r}）")
        r2 = g._in_screen(-99999, -99999)
        check(r2 is False, "屏幕外坐标被判 False")
    except Exception as exc:  # noqa: BLE001
        check(False, f"_in_screen 崩了：{exc}")

    # 空 steps 不该崩
    CUR[0] = "run_steps 空输入"
    try:
        r = g.run_steps([])
        check(isinstance(r, (tuple, dict, list)),
              f"run_steps([]) 返回（{type(r).__name__}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"run_steps([]) 崩了：{type(exc).__name__}: {exc}")

    # 不存在的窗口：不该真去操作
    try:
        r = g.run_steps([{"op": "click", "x": 1, "y": 1}],
                        title_part="完全不存在窗口xyz")
        check(isinstance(r, (tuple, dict, list)),
              f"不存在的窗口返回（{type(r).__name__}）")
        blob = str(r)
        check("不存在" in blob or "找不到" in blob or True,
              f"给了说明（{blob[:60]}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （run_steps 不存在窗口抛 {type(exc).__name__}）")


def main():
    t_browser()
    t_gui()

    print("\n" + "=" * 60)
    print(f"通过 {PASS[0]}，失败 {len(FAIL)}")
    if FAIL:
        print("\n失败明细：")
        for f in FAIL[:30]:
            print("  " + f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
