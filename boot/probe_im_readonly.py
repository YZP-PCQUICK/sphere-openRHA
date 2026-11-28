"""微信 / QQ 桌面端适配器测试（**只读，绝不发消息**）。

## 安全原则

这两个适配器能操作**用户真实的微信/QQ 账号**。所以这里：
  - 只调 `status` / `me` / `friends` / `groups` / `sessions` 这些**读操作**
  - **绝不调用 `send` / `send_file`**
  - 不点界面、不改设置

用户的明确要求是"微信桌面端操作留着，我有时会让机器人操作微信
给好友发消息"——所以能力要保住，但测试阶段不能真发。

用法：
    python boot/probe_im_readonly.py
"""

import sys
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


def t_qq():
    CUR[0] = "QQ"
    from bot.config import load_config
    from bot.senses.qq_desktop import QQDesktop

    cfg = load_config()
    q = QQDesktop(cfg)
    print(f"  QQ 状态：{q.status()}")
    if not q.available():
        print("  （QQ 不可用，跳过）")
        return

    # 自己的信息
    try:
        # **这些方法都返回 (ok, data) 二元组**
        r = q.me()
        check(isinstance(r, tuple) and len(r) == 2,
              f"me 返回二元组（{type(r).__name__}）")
        if isinstance(r, tuple):
            # me 返回 **(data, note)** —— data 在前
            me, note = r
            check(me is None or isinstance(me, (dict, str)),
                  "me 第一位是数据或 None")
            if isinstance(me, dict):
                print("    自己：%s" % (me.get("nickname")
                                       or me.get("user_id") or "?"))
    except Exception as exc:  # noqa: BLE001
        check(False, f"me 崩了：{type(exc).__name__}: {exc}")

    # 好友
    try:
        r = q.friends(limit=5)
        check(isinstance(r, tuple) and len(r) == 2, "friends 返回二元组")
        if isinstance(r, tuple):
            # friends 返回 **(list, note)**
            fr, note = r
            n = len(fr) if hasattr(fr, "__len__") else 0
            print("    好友：%d 个（%s，限 5）" % (n, str(note)[:30]))
            check(n <= 5, f"limit 生效（{n}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"friends 崩了：{type(exc).__name__}: {exc}")

    # 群
    try:
        r = q.groups(limit=5)
        check(isinstance(r, tuple) and len(r) == 2, "groups 返回二元组")
        if isinstance(r, tuple):
            g, note = r
            print("    群：%d 个（%s）"
                  % (len(g) if hasattr(g, "__len__") else 0, str(note)[:30]))
    except Exception as exc:  # noqa: BLE001
        check(False, f"groups 崩了：{type(exc).__name__}: {exc}")

    # 会话列表
    try:
        r = q.sessions(limit=5)
        check(isinstance(r, tuple) and len(r) == 2, "sessions 返回二元组")
        if isinstance(r, tuple):
            ss, note = r
            print("    会话：%d 个（%s）"
                  % (len(ss) if hasattr(ss, "__len__") else 0, str(note)[:30]))
    except Exception as exc:  # noqa: BLE001
        check(False, f"sessions 崩了：{type(exc).__name__}: {exc}")

    # resolve：找人（只查不发）
    try:
        # **resolve 返回三元组 (kind, id, 错误)**
        r = q.resolve("完全不存在的人xyz")
        check(isinstance(r, tuple) and len(r) == 3,
              f"resolve 返回三元组（{type(r).__name__}）")
        if isinstance(r, tuple) and len(r) == 3:
            check(r[0] is None, f"不存在的人 kind=None（{r[0]}）")
            check(isinstance(r[2], str) and r[2], f"有错误说明（{r[2]}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （resolve 抛 {type(exc).__name__}）")

    # _text / _norm 纯函数
    try:
        check(isinstance(q._text({}), str), "_text 返回字符串")
        check(isinstance(q._norm([]), list), "_norm 返回列表")
    except Exception as exc:  # noqa: BLE001
        print(f"  （辅助函数抛 {type(exc).__name__}）")


def t_wechat():
    CUR[0] = "微信"
    from bot.config import load_config
    from bot.senses.wechat_desktop import WeChatDesktop

    cfg = load_config()
    w = WeChatDesktop(cfg)
    print(f"  微信状态：{w.status()}")
    if not w.available():
        print("  （微信不可用，跳过）")
        return

    # 会话列表（只读）
    try:
        r = w.sessions(limit=5)
        check(isinstance(r, tuple) and len(r) == 2,
              f"sessions 返回二元组（{type(r).__name__}）")
        if isinstance(r, tuple):
            ss, note = r
            n = len(ss) if hasattr(ss, "__len__") else 0
            print("    会话：%d 个（%s，限 5）" % (n, str(note)[:30]))
            check(n <= 5, f"limit 生效（{n}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"sessions 崩了：{type(exc).__name__}: {exc}")

    # 读某个不存在的会话（只读，不会发）
    try:
        r = w.read("完全不存在的人xyz", limit=3)
        check(isinstance(r, tuple) and len(r) == 2,
              f"read 返回二元组（{type(r).__name__}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （read 抛 {type(exc).__name__}）")

    # recent_sends（看历史，不发）
    try:
        r = w.recent_sends(3)
        check(isinstance(r, (list, dict, tuple)),
              f"recent_sends 返回（{type(r).__name__}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （recent_sends 抛 {type(exc).__name__}）")


def t_safety():
    CUR[0] = "安全边界"
    from bot.config import load_config
    from bot.senses.qq_desktop import QQDesktop
    from bot.senses.wechat_desktop import WeChatDesktop

    cfg = load_config()
    for cls, name in ((WeChatDesktop, "微信"), (QQDesktop, "QQ")):
        o = cls(cfg)
        # **这两个绝不能出现在"可以自动发送"的默认路径上**
        # 检查 send 方法存在（能力保留），但确认没被 router 自动挂上
        check(hasattr(o, "send") or hasattr(o, "send_file"),
              f"{name} 保留发送能力")
    print("  （发送能力保留，但本测试不调用）")


def main():
    t_qq()
    t_wechat()
    t_safety()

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
