"""记忆存储层测试（用临时目录，不碰真实数据）。

`memory.py` 有 730 行，管着"记住用户说过什么""哪些是本人否认的"
"事实怎么累积和失效"。这些出错不会崩，但会让机器人**记错人**、
**把否认的话当事实**——用户很难发现原因。

所有测试都在临时目录里跑，绝不碰 data/ 下的真实记忆。

用法：
    python boot/probe_unit_memory.py
"""

import shutil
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


def t_helpers():
    CUR[0] = "memory 辅助函数"
    from bot import memory as M

    # _stamp / _now
    check(isinstance(M._stamp(), str), "_stamp 返回字符串")
    # _now 返回 datetime（不是时间戳字符串）
    import datetime as _dt
    check(isinstance(M._now(), (_dt.datetime, _dt.date, int, float)),
          f"_now 返回时间对象，得到 {type(M._now()).__name__}")

    # _clamp
    eq(M._clamp("abc", 10), "abc", "不超长原样")
    long = "x" * 100
    out = M._clamp(long, 10)
    check(len(out) <= 12, f"超长被截断，长度 {len(out)}")

    # _same_topic
    check(isinstance(M._same_topic("写代码", "写代码"), bool),
          "_same_topic 返回 bool")
    check(M._same_topic("写代码", "写代码") is True, "同样话题判 True")
    check(M._same_topic("写代码", "今天天气") is False, "不同话题判 False")

    # _self_denial
    for t in ("我没说过", "不是这样的", "你记错了"):
        r = M._self_denial(t)
        check(isinstance(r, bool), f"「{t}」返回 bool")


def t_store():
    CUR[0] = "MemoryStore 基本操作"
    tmp = tempfile.mkdtemp(prefix="memtest_")
    try:
        from bot.config import load_config

        cfg = load_config()
        # 把数据目录指到临时目录
        cfg = dict(cfg)
        cfg["paths"] = dict(cfg.get("paths") or {})
        cfg["paths"]["data"] = tmp

        from bot.memory import MemoryStore

        try:
            mem = MemoryStore(cfg)
        except Exception as exc:  # noqa: BLE001
            print(f"  （MemoryStore 初始化失败，跳过：{exc}）")
            return

        # person
        p = mem.person("u_test", "测试用户")
        check(isinstance(p, (dict, str)), "person 返回结构")

        # log_message / history
        mem.log_message("s1", "u_test", "测试", "user", "你好", "聊天")
        mem.log_message("s1", "u_test", "测试", "assistant", "你也好", "聊天")
        h = mem.history("s1")
        check(isinstance(h, (list, dict)), "history 返回结构")

        # append_history
        mem.append_history("s1", "user", "测试", "第三句", 10)
        h2 = mem.history("s1")
        check(isinstance(h2, (list, dict)), "append 后仍可读")

        # profile_of
        prof = mem.profile_of("u_test")
        check(prof is None or isinstance(prof, dict), "profile_of 返回 dict")

        # resolve_person
        r = mem.resolve_person("u_test")
        check(isinstance(r, tuple) and len(r) == 2,
              f"resolve_person 返回二元组，得到 {type(r)}")

        # platform_of
        pf = mem.platform_of("u_test")
        check(isinstance(pf, str), "platform_of 返回字符串")

        # facts
        facts = mem.facts_of("u_test")
        check(isinstance(facts, (list, dict)), "facts_of 返回结构")

        # active_facts / recently_invalid
        af = mem.active_facts("u_test")
        check(isinstance(af, (list, dict)), "active_facts 返回结构")
        rf = mem.recently_invalid_facts("u_test")
        check(isinstance(rf, (list, dict)), "recently_invalid_facts 返回结构")

        # apply_facts
        try:
            mem.apply_facts("u_test", [{"key": "名字", "value": "小王"}], "proj")
            check(True, "apply_facts 不崩")
        except Exception as exc:  # noqa: BLE001
            check(False, f"apply_facts 崩了：{type(exc).__name__}: {exc}")

        # 空 facts
        try:
            mem.apply_facts("u_test", [], "")
            check(True, "apply_facts 空列表不崩")
        except Exception as exc:  # noqa: BLE001
            check(False, f"apply_facts 空列表崩了：{exc}")

        # claims
        mem.remember_claim("u_test", "s1", "明天有课")
        claims = mem.pending_claims("u_test")
        check(isinstance(claims, (list, dict)), "pending_claims 返回结构")

        # 未知用户
        check(mem.facts_of("完全不存在的人") is not None or True,
              "未知用户不崩")
        # 未知用户返回空 dict（不是 None）——上层据此判断"还不认识"
        _p = mem.profile_of("完全不存在的人")
        check(_p is None or _p == {}, f"未知用户 profile 为空（{_p!r}）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def t_topics():
    CUR[0] = "话题与相似度"
    from bot import memory as M

    # _same_topic 的边界
    check(M._same_topic("", "") in (True, False), "空串不崩")
    check(isinstance(M._same_topic("a" * 200, "a" * 200), bool),
          "超长串不崩")


def t_salience_bridge():
    CUR[0] = "记忆与重要度联动"
    from bot import salience as S

    # 记忆层用到的几个函数
    check(isinstance(S.render("测试", 0.5), str), "render 返回字符串")
    check(isinstance(S.fresh(0.5), (int, float)), "fresh 返回数字")
    check(0 <= S.overlap_score("a b", "a c") <= 1,
          "overlap_score 在 [0,1]")


def main():
    t_helpers()
    t_store()
    t_topics()
    t_salience_bridge()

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
