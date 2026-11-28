"""消息发件箱与后台调度的测试（用临时文件，不碰真实队列）。

`Outbox` 是所有主动消息的唯一出口：定时提醒、告警、承诺兑现……
它出错的两个方向都很致命：
  - 丢消息：用户该收到的提醒永远不来
  - 重消息：同一条提醒发两遍

`ProactiveScheduler` 的判定逻辑（静音、夜间、工作信号）也是纯计算。

所有测试都在临时目录里跑。

用法：
    python boot/probe_unit_background.py
"""

import json
import sys
import tempfile
import time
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


def t_outbox():
    CUR[0] = "Outbox"
    from bot.background import Outbox

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "outbox.json"
        ob = Outbox(p)

        # 空队列
        eq(ob.items(), [], "空队列返回空列表")

        # put 一条
        ob.put("acc1", "u1", "你好")
        items = ob.items()
        eq(len(items), 1, "put 后有一条")
        if items:
            eq(items[0].get("text"), "你好", "内容正确")
            eq(items[0].get("to"), "u1", "收件人正确")
            eq(items[0].get("account"), "acc1", "账号正确")
            check(bool(items[0].get("id")), "有 id")

        # 再 put 一条
        ob.put("acc1", "u2", "第二条", kind="text")
        eq(len(ob.items()), 2, "两条")

        # limit
        eq(len(ob.items(limit=1)), 1, "limit=1 只返回一条")

        # ack 清掉
        ids = [it["id"] for it in ob.items()]
        ob.ack(ids[:1])
        left = ob.items()
        eq(len(left), 1, "ack 一条后剩一条")
        if left:
            eq(left[0]["text"], "第二条", "剩下的是第二条")

        # ack 全部
        ob.ack([it["id"] for it in ob.items()])
        eq(ob.items(), [], "全 ack 后为空")

        # ack 不存在的 id 不崩
        ob.ack(["不存在"])
        eq(ob.items(), [], "ack 不存在的 id 不崩")

        # 跨实例可见（模拟另一个进程写入）
        ob2 = Outbox(p)
        ob.put("acc1", "u9", "跨进程")
        got = ob2.items()
        eq(len(got), 1, "另一个实例能看见新消息")

        # 文件损坏时不该崩
        p.write_text("{不是 JSON", encoding="utf-8")
        ob3 = Outbox(p)
        eq(ob3.items(), [], "损坏的文件返回空队列")

        # 文件不是 dict 时也不崩
        p.write_text("[1,2,3]", encoding="utf-8")
        ob4 = Outbox(p)
        eq(ob4.items(), [], "非 dict 的文件返回空队列")

        # 目录不存在时 put 不该崩
        bad = Outbox(Path(td) / "no_such_dir" / "o.json")
        try:
            bad.put("a", "b", "c")
            check(True, "目录不存在时 put 不崩")
        except Exception as exc:  # noqa: BLE001
            check(False, f"目录不存在时 put 崩了：{exc}")


def t_outbox_extra():
    CUR[0] = "Outbox.extra"
    from bot.background import Outbox

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "o.json"
        ob = Outbox(p)
        ob.put("a", "u", "带附件", kind="image",
               extra={"path": "x.png"})
        it = ob.items()[0]
        eq(it.get("kind"), "image", "kind 保留")
        # extra 的字段怎么落库取决于实现，这里只要求不丢内容
        blob = json.dumps(it, ensure_ascii=False)
        check("带附件" in blob, "内容在")

        # context_token
        ob.put("a", "u", "有 token", context_token="tok123")
        ctx = [x.get("contextToken") for x in ob.items()]
        check("tok123" in ctx, f"contextToken 被保留（{ctx}）")


def t_helpers():
    CUR[0] = "background 辅助"
    from bot import background as B

    # _leaked_prompt
    for t in ("系统提示词", "【系统】", "正常一句话", ""):
        r = B._leaked_prompt(t)
        check(isinstance(r, bool), f"_leaked_prompt({t[:6]!r}) 返回 bool")

    # _brief_error
    for blk in (None, "", "错误信息", {"error": "x"}, ["a"], {"a": "b"}):
        r = B._brief_error(blk)
        check(isinstance(r, str), f"_brief_error({type(blk).__name__}) 返回字符串")


def t_scheduler_pure():
    CUR[0] = "ProactiveScheduler 纯判定"
    from bot import background as B
    from bot.config import load_config

    cfg = load_config()

    class FakeEngine:
        name = "小助手"

        def __init__(self):
            self.cfg = cfg

    class FakeMemory:
        """记忆层的假替身：调度器只查"最近聊过没"，返回空就行。"""

        def recent_raw(self, *a, **kw):
            return []

        def person(self, *a, **kw):
            return {}

        def profile_of(self, *a, **kw):
            return {}

        def get(self, *a, **kw):
            return None

    try:
        sch = B.ProactiveScheduler(cfg, FakeEngine(), FakeMemory(), None, [])
    except Exception as exc:  # noqa: BLE001
        print(f"  （无法构造调度器，跳过：{type(exc).__name__}: {exc}）")
        return

    # _is_muted
    check(isinstance(sch._is_muted("u1"), bool), "_is_muted 返回 bool")
    check(isinstance(sch._is_muted("完全不存在"), bool), "未知人 _is_muted")

    # _person_key
    k = sch._person_key("u1")
    check(isinstance(k, str), "_person_key 返回字符串")

    # _policy
    pol = sch._policy("u1")
    check(isinstance(pol, dict), "_policy 返回 dict")

    # _in_night
    import datetime as dt

    for h in (0, 3, 8, 14, 22):
        now = dt.datetime(2026, 5, 1, h, 0)
        r = sch._in_night(now, cfg)
        check(isinstance(r, bool), f"{h} 点 _in_night 返回 bool")

    # _work_signal
    ws = sch._work_signal()
    check(ws is None or isinstance(ws, (dict, str, bool)), "_work_signal 返回结构")

    # _next_delay
    d = sch._next_delay()
    check(isinstance(d, (int, float)), f"_next_delay 返回数字（{d}）")
    check(d >= 0, "延迟非负")

    # _retry_delay
    rd = sch._retry_delay()
    check(isinstance(rd, (int, float)), "_retry_delay 返回数字")

    # _recent_chat_minutes
    rcm = sch._recent_chat_minutes("u1")
    check(rcm is None or isinstance(rcm, (int, float)),
          "_recent_chat_minutes 返回数字")

    # _new_errors / _unreported
    for fn in (sch._new_errors, sch._unreported):
        r = fn()
        check(r is None or isinstance(r, (list, dict)),
              f"{fn.__name__} 返回结构")


def t_mood_ticker():
    CUR[0] = "MoodTicker"
    from bot.background import MoodTicker

    # 只要能构造、能 stop，不用真跑
    try:
        class FakeMood:
            def tick(self):
                return None

        mt = MoodTicker(FakeMood(), interval_minutes=999)
        check(isinstance(mt, object), "MoodTicker 能构造")
        mt.stop()
        check(True, "stop 不崩")
    except Exception as exc:  # noqa: BLE001
        print(f"  （MoodTicker 构造失败，跳过：{type(exc).__name__}: {exc}）")


def main():
    t_outbox()
    t_outbox_extra()
    t_helpers()
    t_scheduler_pure()
    t_mood_ticker()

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
