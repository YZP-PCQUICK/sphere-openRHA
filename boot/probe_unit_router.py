"""Router / Engine 的纯逻辑单元测试（不启动服务、不发消息）。

Router 里大量方法只做判断和字符串处理，不需要真连微信。
这些正是最容易出错、又最难在端到端测试里覆盖到的部分。

用法：
    python boot/probe_unit_router.py
"""

import sys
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


def mk_msg(text="你好", sender="u1", group=False, mentioned=True):
    return {"session_key": "s1", "chat_name": "c1", "is_group": group,
            "sender_id": sender, "sender_name": "测试",
            "text": text, "mentioned": mentioned}


def t_router_module_fns():
    CUR[0] = "router模块函数"
    from bot import router as R

    # _mentioned
    check(R._mentioned("你好呀", "你好"), "_mentioned 命中")
    check(not R._mentioned("再见", "你好"), "_mentioned 未命中")
    check(not R._mentioned("", "x"), "_mentioned 空文本")
    check(not R._mentioned("任意文本"), "_mentioned 无关键词返回 False")
    check(R._mentioned("包含 甲 和 乙", "甲", "乙"), "_mentioned 多关键词")

    # _is_placeholder
    check(isinstance(R._is_placeholder("xxx"), bool), "_is_placeholder 返回 bool")
    check(R._is_placeholder("") in (True, False), "_is_placeholder 空串")

    # _soft_deny
    s = R._soft_deny("没权限")
    check(isinstance(s, str) and s, "_soft_deny 返回非空字符串")

    # _fix_paths
    d = R._fix_paths({"path": "E:\\PCB\\tenman"})
    check(isinstance(d, dict), "_fix_paths 返回 dict")
    eq(d.get("path"), "E:\\PCB\\tenman", "_fix_paths 保住路径")

    # _prep
    p = R._prep({"shapes": []})
    check(isinstance(p, dict), "_prep 返回 dict")

    # _strip_marker
    import re
    m = re.search(r"【建模】", "好的【建模】{}")
    if m:
        out = R._strip_marker("好的【建模】{}", m, None)
        check("【建模】" not in out, "_strip_marker 去掉标记")


def t_router_instance():
    CUR[0] = "router实例"
    from bot.config import load_config
    from bot.main import build

    cfg = load_config()
    _llm, _mem, R, _k = build(cfg)
    R.wxdesk = None
    R.qqdesk = None

    # is_allowed
    check(isinstance(R.is_allowed("u1"), bool), "is_allowed 返回 bool")
    father = "OWNER_OPENID"
    check(R.is_allowed(father) is True, "父亲账号被允许")
    check(R.is_allowed("陌生人xyz") is False, "陌生人被拒绝")

    # can_control_pc
    check(R.can_control_pc(father) is True, "父亲能控制电脑")
    check(R.can_control_pc("陌生人xyz") is False, "陌生人不能控制电脑")
    check(R.can_control_pc("") is False, "空 id 不能控制")

    # strip_mention：按 self.aliases 里的名字去 @
    _alias = (R.aliases or ["机器人"])[0]
    eq(R.strip_mention(f"@{_alias} 你好"), "你好", "去掉 @ 前缀")
    eq(R.strip_mention("你好"), "你好", "无 @ 原样")
    eq(R.strip_mention(f"@{_alias}"), "", "只有 @ 时为空")

    # should_reply
    check(isinstance(R.should_reply(False, "你好", True), bool),
          "私聊 should_reply 返回 bool")
    check(R.should_reply(False, "你好", True) is True, "私聊正常回复")
    check(R.should_reply(True, "你好", False) is False, "群里没 @ 不回复")

    # _rate_limited
    check(isinstance(R._rate_limited("新会话xyz"), bool), "_rate_limited 返回 bool")
    check(R._rate_limited("全新会话abc") is False, "首次不限流")

    # _in_night / _asleep / _is_away
    check(isinstance(R._in_night(), bool), "_in_night 返回 bool")
    check(isinstance(R._asleep("s_test"), bool), "_asleep 返回 bool")
    check(isinstance(R._is_away("s_test"), bool), "_is_away 返回 bool")
    check(isinstance(R._busy_until("s_test"), (int, float)), "_busy_until 返回数字")

    # _target_account（无参）
    _ = R._target_account()
    check(True, "_target_account 不崩")

    # _owner_ids
    ids = R._owner_ids()
    check(isinstance(ids, (list, set, tuple)), "_owner_ids 返回集合")

    # _tidy_list_result
    out = R._tidy_list_result("[目录] a\n[目录] b")
    check(isinstance(out, str), "_tidy_list_result 返回字符串")

    # _describe_model / _describe_cad 空输入
    check(isinstance(R._describe_model({}), str), "_describe_model 空 dict")
    check(isinstance(R._describe_cad({}), str), "_describe_cad 空 dict")


def t_engine_pure():
    CUR[0] = "engine纯函数"
    from bot import engine as E

    # _wants_model
    check(E._wants_model("建个模型") is True, "建个模型 → 要建模")
    check(E._wants_model("按这个工程图建") is True, "按图建 → 要建模")
    check(E._wants_model("今天天气不错") is False, "闲聊 → 不建模")
    check(E._wants_model("") is False, "空文本 → 不建模")

    # _needs_pc_context
    check(isinstance(E._needs_pc_context("打开电脑上的文件"), bool),
          "_needs_pc_context 返回 bool")

    # _clean_reply
    eq(E._clean_reply("正常一句话"), "正常一句话", "clean_reply 保留正常话")
    eq(E._clean_reply(""), "", "clean_reply 空串")
    eq(E._clean_reply(None), "", "clean_reply None")
    out = E._clean_reply("主人你好")
    check("主人" not in out, "clean_reply 去掉「主人」")
    out2 = E._clean_reply("]minimax[> 你好")
    check("minimax" not in out2, "clean_reply 去掉协议碎片")

    # _auto_wrap_doc
    check(isinstance(E._auto_wrap_doc("正文"), str), "_auto_wrap_doc 返回字符串")


def t_controller_pure():
    CUR[0] = "controller纯函数"
    from bot import controller as C
    from bot.config import load_config

    # looks_like_task
    tasks = ["建一座两层小楼", "画个齿轮", "用blender建一个城堡",
             "这个房子的屋顶怎么是歪的", "屋顶歪了", "重新建一版房子"]
    nots = ["给我点建议", "今天天气不错", "再来点建议", "你好呀"]
    for t in tasks:
        check(C.looks_like_task(t) is True, f"「{t}」应判为任务")
    for t in nots:
        check(C.looks_like_task(t) is False, f"「{t}」不该判为任务")

    # Controller 的标记识别
    c = C.Controller({"models": {}}, "x")
    eq(c._empty_payload("建模！"), True, "只有「建模！」算空载荷")
    eq(c._empty_payload('【建模】{"shapes":[{"type":"cube"}]}'), False,
       "带参数不算空")
    eq(c._empty_payload("普通一句话"), False, "无关文本不算空")
    # 四种标记写法
    for p in ('【建模】{"shapes":[{"type":"cube"}]}',
              '[建模]{"shapes":[{"type":"cube"}]}',
              '建模：{"shapes":[{"type":"cube"}]}',
              '建模{"shapes":[{"type":"cube"}]}'):
        check(c._empty_payload(p) is False, f"标记形态 {p[:8]}… 被识别")

    # _too_thin
    thin = '【建模】{"shapes":[{"type":"plane"}]}'
    check(c._too_thin("建一个花园场景", thin) is True, "只有地面算单薄")
    rich = ('【建模】{"shapes":[' + ",".join(
        ['{"type":"cube"}'] * 12) + ']}')
    check(c._too_thin("建一个花园场景", rich) is False, "12 件不算单薄")
    check(c._too_thin("建一个立方体", thin) is False, "单件请求不判单薄")


def t_gate_pure():
    CUR[0] = "router收尾闸门"
    from bot.config import load_config
    from bot.main import build

    cfg = load_config()
    _llm, _mem, R, _k = build(cfg)
    R.wxdesk = None
    R.qqdesk = None

    # 用一个假 outbox 抓 _say 的输出
    class FakeOut:
        def __init__(self):
            self.said = []

        def put(self, acct, to, text):
            self.said.append(text)

    fo = FakeOut()
    R.outbox = fo

    # 正常话要发出去
    R._say("acc", "to", "行，我建好了")
    eq(len(fo.said), 1, "正常话发出去了")
    eq(fo.said[-1], "行，我建好了", "内容没被改")

    # 工具标记不能泄漏
    R._say("acc", "to", '【查】{"op":"list","path":"E:\\\\3D CAD"}')
    if len(fo.said) > 1:
        check("【查】" not in fo.said[-1], "工具标记被挡")
        check('"op"' not in fo.said[-1], "JSON 键值被挡")

    # 截断标记残骸
    n_before = len(fo.said)
    R._say("acc", "to", '好，我看一下。\n型】{"op":"list","path":"E:\\\\3D CAD"}')
    if len(fo.said) > n_before:
        last = fo.said[-1]
        check('"op"' not in last, "残骸 JSON 被挡")
        check("好" in last, "前面的人话保留")

    # 模型的停止标记
    n2 = len(fo.said)
    R._say("acc", "to", "<EOF>")
    check(len(fo.said) == n2, "纯 EOF 不发出去")
    R._say("acc", "to", "<EOF>\n行，我改。")
    if len(fo.said) > n2:
        check("EOF" not in fo.said[-1], "EOF 被剥掉")
        check("行，我改" in fo.said[-1], "人话保留")

    # 空白不发
    n3 = len(fo.said)
    R._say("acc", "to", "   \n\n  ")
    check(len(fo.said) == n3, "纯空白不发")

    # 没有 outbox 不崩
    R.outbox = None
    R._say("acc", "to", "测试")
    check(True, "无 outbox 不崩")


def t_pending_restore():
    CUR[0] = "pending恢复"
    from bot import pending

    # restore 空表
    r = pending.restore("t_nonexistent_xyz")
    check(isinstance(r, (dict, list)), "restore 返回集合")
    # prune 不该崩
    pending.prune(max_age=0)
    check(True, "prune 不崩")
    # summary
    s = pending.summary()
    check(isinstance(s, (dict, str)), "summary 返回 dict/str")


def main():
    t_router_module_fns()
    t_router_instance()
    t_engine_pure()
    t_controller_pure()
    t_gate_pure()
    t_pending_restore()

    print("\n" + "=" * 60)
    print(f"通过 {PASS[0]}，失败 {len(FAIL)}")
    if FAIL:
        print("\n失败明细：")
        for f in FAIL:
            print("  " + f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
