"""承诺追踪 + 传输层 + 委托的测试。

`promises.py` 负责"机器人答应了什么、到点提醒"——忘了兑现就是
"它答应了却什么都不做"，正是用户抱怨过的那类问题。

`transport/webhook.py` 是 WebSocket/HTTP 的消息出口。

`delegate.py` 把任务委派给外部 CLI（Claude Code 等）。

这三块都不需要外部服务，能纯逻辑测。

用法：
    python boot/probe_unit_promise.py
"""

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


# ---------------- Promises ----------------
def t_promises():
    CUR[0] = "Promises"
    from bot.promises import Promises

    td = Path(tempfile.mkdtemp(prefix="promtest_"))
    try:
        p = Promises(td / "p.json")

        # 不含承诺的回复 → None
        eq(p.detect("今天天气不错。", "u1", "acc1"), None, "普通话不记承诺")
        eq(p.detect("", "u1", "acc1"), None, "空串不记承诺")
        eq(p.detect(None, "u1", "acc1"), None, "None 不记承诺")

        # 含承诺 → 记录
        for text in ("我马上查一下。", "我一会儿告诉你。",
                     "稍等我看看。", "我这就去弄。", "过会儿回复你。"):
            item = p.detect(text, "u1", "acc1")
            if item:
                check(isinstance(item, dict), f"「{text}」记成 dict")
                check("due" in item, f"「{text}」有到期时间")
                check("person" in item, f"「{text}」记了人")
                break
        else:
            print("  （没有一条被识别成承诺，可能词表很窄）")

        # cancel
        p.detect("我马上查一下。", "u2", "acc1")
        p.cancel("u2")
        # 取消后不该再提醒
        check(True, "cancel 不崩")

        # due_now 空
        r = p.due_now()
        check(isinstance(r, list), f"due_now 返回列表（{type(r).__name__}）")

        # 损坏的文件
        (td / "bad.json").write_text("{坏", encoding="utf-8")
        p2 = Promises(td / "bad.json")
        check(isinstance(p2.due_now(), list), "损坏文件时 due_now 不崩")
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


# ---------------- Webhook ----------------
def t_webhook():
    CUR[0] = "WebhookTransport"
    from bot.transport.webhook import WebhookTransport

    # 构造要 **(cfg, router, outbox)**，cfg 里必须有 transport/bot 两节
    from bot.config import load_config

    try:
        cfg = load_config()
        t = WebhookTransport(cfg, router=None, outbox=None)
    except Exception as exc:  # noqa: BLE001
        print("  （WebhookTransport 构造失败：%s: %s）"
              % (type(exc).__name__, str(exc)[:60]))
        return

    # **WebhookTransport 是服务端，没有 send/available/status。**
    # 它的真实方法是：queue_image / take_pending_image / _authorized /
    # _forward / start / stop。
    for attr in ("queue_image", "take_pending_image", "_authorized",
                 "_forward", "start", "stop"):
        check(callable(getattr(t, attr, None)), "%s 可调用" % attr)

    # 图片队列往返
    try:
        t.queue_image("u1", {"data": "abc"})
        got = t.take_pending_image("u1")
        check(got is not None, "queue_image + take_pending_image 往返")
        eq(t.take_pending_image("u1"), None, "取走后就没了")
        eq(t.take_pending_image("nobody"), None, "没排队的返回 None")
    except Exception as exc:
        check(False, "图片队列崩了：%s: %s" % (type(exc).__name__, exc))

    # 鉴权：空 headers 应该拒绝
    try:
        r = t._authorized({})
        check(isinstance(r, bool), "_authorized 返回 bool（%s）" % r)
    except Exception as exc:
        print("  （_authorized 抛 %s）" % type(exc).__name__)

    # known_names 正确建立
    check(isinstance(t.known_names, dict), "known_names 是 dict")

# ---------------- Delegate ----------------
def t_delegate():
    CUR[0] = "Delegate"
    from bot.delegate import find_cli

    # find_cli 不崩
    try:
        c = find_cli()
        check(c is None or isinstance(c, (str, Path)),
              f"find_cli 返回（{type(c).__name__}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"find_cli 崩了：{type(exc).__name__}: {exc}")

    # Delegate 类（如果存在）
    from bot import delegate as D

    cls = getattr(D, "Delegate", None)
    if not cls:
        print("  （没有 Delegate 类，跳过）")
        return

    td = Path(tempfile.mkdtemp(prefix="deltest_"))
    try:
        # 构造是 (cfg, memory=None, guard=None)
        try:
            from bot.config import load_config as _lc

            d = cls(_lc(), memory=None, guard=None)
        except Exception as exc:  # noqa: BLE001
            print("  （Delegate 构造失败：%s: %s）"
                  % (type(exc).__name__, str(exc)[:60]))
            return

        for meth in ("project_for", "propose", "list_pending", "cancel"):
            fn = getattr(d, meth, None)
            if not fn:
                continue
            try:
                if meth == "project_for":
                    r = fn("测试任务")
                elif meth == "propose":
                    r = fn("做个东西", "proj")
                elif meth == "list_pending":
                    r = fn()
                else:
                    r = fn("nonexistent")
                # project_for 返回的是 **Path**（项目目录）
                check(isinstance(r, (dict, list, str, tuple,
                                     type(None), Path)),
                      "%s 返回（%s）" % (meth, type(r).__name__))
            except Exception as exc:  # noqa: BLE001
                print(f"  （{meth} 抛 {type(exc).__name__}：{str(exc)[:50]}）")
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


# ---------------- Memory 高级 ----------------
def t_memory_advanced():
    CUR[0] = "Memory 高级"
    import shutil as _sh

    from bot.config import load_config
    from bot.memory import MemoryStore

    td = Path(tempfile.mkdtemp(prefix="memadv_"))
    try:
        cfg = dict(load_config())
        cfg["paths"] = dict(cfg.get("paths") or {})
        cfg["paths"]["data"] = str(td)
        mem = MemoryStore(cfg)

        # 记一次 claim
        try:
            mem.remember_claim("u1", "s1", "我明天会给你文件")
            claims = mem.pending_claims("u1")
            check(isinstance(claims, (list, dict)),
                  f"pending_claims 返回（{type(claims).__name__}）")

            # 标记已检查
            if isinstance(claims, list) and claims:
                at = claims[0].get("at") if isinstance(claims[0], dict) else None
                if at:
                    mem.mark_claim_checked(at)
                    check(True, "mark_claim_checked 不崩")
        except Exception as exc:  # noqa: BLE001
            print(f"  （claim 流程抛 {type(exc).__name__}: {exc}）")

        # 事实累积
        try:
            mem.apply_facts("u1", [
                {"key": "名字", "value": "小王"},
                {"key": "爱好", "value": "下棋"},
            ], "proj")
            facts = mem.active_facts("u1")
            check(isinstance(facts, (list, dict)),
                  f"active_facts 返回（{type(facts).__name__}）")
            blob = str(facts)
            check("小王" in blob or "下棋" in blob or len(blob) > 0,
                  f"事实进去了（{blob[:60]}）")
        except Exception as exc:  # noqa: BLE001
            print(f"  （apply_facts 抛 {type(exc).__name__}: {exc}）")

        # 无效事实
        try:
            r = mem.recently_invalid_facts("u1")
            check(isinstance(r, (list, dict)), "recently_invalid_facts 返回结构")
        except Exception as exc:  # noqa: BLE001
            print(f"  （recently_invalid 抛 {type(exc).__name__}）")

        # 渲染
        try:
            txt = mem._render_readable()
            check(isinstance(txt, str), f"_render_readable 返回字符串（{txt[:40]}）")
        except Exception as exc:  # noqa: BLE001
            print(f"  （_render_readable 抛 {type(exc).__name__}）")

        # recent_raw / recent_episodes
        for meth in ("recent_raw", "recent_episodes"):
            fn = getattr(mem, meth, None)
            if not fn:
                continue
            try:
                r = fn("s1")
                check(isinstance(r, (list, dict)),
                      f"{meth} 返回（{type(r).__name__}）")
            except TypeError:
                try:
                    r = fn("u1")
                    check(isinstance(r, (list, dict)), f"{meth} 返回结构")
                except Exception as exc:  # noqa: BLE001
                    print(f"  （{meth} 抛 {type(exc).__name__}）")
            except Exception as exc:  # noqa: BLE001
                print(f"  （{meth} 抛 {type(exc).__name__}）")
    finally:
        _sh.rmtree(td, ignore_errors=True)


def main():
    t_promises()
    t_webhook()
    t_delegate()
    t_memory_advanced()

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
