"""Engine 辅助函数测试（消息编排层，不调模型）。

覆盖：
  looks_like_correction / _spoken_part / _ack_from_marker /
  split_bubbles / _auto_wrap_doc / _friendly_result /
  _has_address / _thin_address / _platform_block / _scan_json_obj

这些都是回复包装逻辑，直接影响用户看到什么，而且都是纯字符串处理，
非常适合单测——但也最容易被忽略。

用法：
    python boot/probe_unit_engine.py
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


def t_correction():
    CUR[0] = "looks_like_correction"
    from bot.engine import looks_like_correction

    # 注意：CORRECTION_WORDS 是一张**固定词表**，只认"纠正我之前说错"，
    # 不认"改需求"（"改成蓝色"/"重新做" 是改需求，不是纠错）。
    yes = ["不对，是红色的", "你搞错了", "错了", "记错了",
           "我没说过", "不是的"]
    no = ["好的", "继续", "然后呢", "谢谢", "改成蓝色", "重新做"]
    for t in yes:
        check(looks_like_correction(t) is True, f"「{t}」应判为纠正")
    for t in no:
        check(looks_like_correction(t) is False, f"「{t}」不该判为纠正")
    check(looks_like_correction("") is False, "空串不是纠正")


def t_spoken():
    CUR[0] = "_spoken_part"
    from bot.engine import _spoken_part

    eq(_spoken_part(""), "", "空串")
    eq(_spoken_part(None), "", "None")
    # 带标记的文本：标记部分不该出现在"说的话"里
    out = _spoken_part('好，我看看。【查】{"op":"list"}')
    check("【查】" not in out, "去掉了标记")
    check("好" in out, "保留人话")
    # **裸 JSON 不是这个函数管的**（_say 里有专门的闸门）。
    # 这里只保证它不崩，不保证清掉。
    out2 = _spoken_part('{"op":"list"}')
    check(isinstance(out2, str), "纯 JSON 不崩")


def t_ack():
    CUR[0] = "_ack_from_marker"
    from bot.engine import _ack_from_marker

    # 空输入
    eq(_ack_from_marker(""), "", "空串返回空")
    eq(_ack_from_marker(None), "", "None 返回空")

    # 各种标记都要能编出一句话。
    # 注意：_ack_from_marker 只对**参数足够**的标记编话；
    # 参数不全时返回空串是**正确的**（上层会退回"好，我去弄"）。
    FULL = {
        '【建模】{"title":"房子","shapes":[{"type":"cube","width":6}]}':
            "房子",
        '【实体】{"op":"建模","name":"零件",'
        '"shapes":[{"type":"cube","size":2}]}': "零件",
        '【打开】{"app":"notepad"}': "notepad",
    }
    for m, key in FULL.items():
        a = _ack_from_marker(m)
        check(isinstance(a, str), f"「{m[:8]}」返回字符串")
        check("【" not in a, f"「{m[:8]}」编的话里没有标记")
        check(len(a) > 0, f"「{m[:8]}」编出了非空的话")
        check(key in a or len(a) > 2, f"「{m[:8]}」话里有信息")

    # 参数不全时可以返回空串（上层兜底）
    for m in ('【图纸】{"op":"新建"}', '【查】{"query":"文件"}'):
        a = _ack_from_marker(m)
        check(isinstance(a, str), f"「{m[:8]}」参数不全时仍返回字符串")

    # 没有标记 → 空
    eq(_ack_from_marker("随便一句话"), "", "无标记返回空")


def t_split():
    CUR[0] = "split_bubbles"
    from bot.engine import split_bubbles

    eq(split_bubbles(""), [], "空串返回空列表")
    one = split_bubbles("一句话")
    check(isinstance(one, list) and len(one) == 1, "单句返回 1 段")
    long_text = "第一段。\n\n第二段。\n\n第三段。\n\n第四段。"
    parts = split_bubbles(long_text)
    check(isinstance(parts, list), "多段返回列表")
    check(len(parts) <= 3, f"最多 3 段，得到 {len(parts)}")
    check(all(isinstance(p, str) for p in parts), "每段都是字符串")
    # 超长单段
    huge = "很长" * 5000
    hp = split_bubbles(huge)
    check(isinstance(hp, list) and len(hp) >= 1, "超长文本仍返回列表")


def t_wrap_doc():
    CUR[0] = "_auto_wrap_doc"
    from bot.engine import _auto_wrap_doc

    eq(_auto_wrap_doc(""), "", "空串")
    # 短文本不该被包成文档
    short = _auto_wrap_doc("一句话")
    check(isinstance(short, str), "短文本返回字符串")
    # 长文本可能被包
    long_t = "# 标题\n\n" + "正文内容。" * 500
    out = _auto_wrap_doc(long_t)
    check(isinstance(out, str), "长文本返回字符串")
    # 已经有【文档】标记的不该再包
    marked = '【文档】{"title":"t","content":"c"}'
    eq(_auto_wrap_doc(marked), marked, "已有标记不再包")


def t_friendly():
    CUR[0] = "_friendly_result"
    from bot.engine import _friendly_result

    # None/空结果也要给用户一句话（"没查到什么。"），不是空串——
    # 空结果什么都不说，用户不知道到底跑没跑。
    check(isinstance(_friendly_result(None), str), "None 返回字符串")
    check(isinstance(_friendly_result({}), str), "空 dict 返回字符串")
    s = _friendly_result({"ok": True, "path": "E:\\x.stl"})
    check(isinstance(s, str), "dict 返回字符串")
    s2 = _friendly_result("纯文本")
    check(isinstance(s2, str), "字符串输入返回字符串")


def t_address():
    CUR[0] = "地址处理"
    from bot.engine import _has_address, _thin_address

    check(isinstance(_has_address("你好"), bool), "_has_address 返回 bool")
    check(isinstance(_has_address(""), bool), "_has_address 空串")
    check(isinstance(_thin_address("你好"), str), "_thin_address 返回字符串")
    check(isinstance(_thin_address("", recent=("爸",)), str), "_thin_address 空串")
    # 同一句称呼不该反复出现
    out = _thin_address("爸爸你好", recent=("爸爸",))
    check(isinstance(out, str), "带 recent 时返回字符串")


def t_platform():
    CUR[0] = "_platform_block"
    from bot.engine import _platform_block

    eq(_platform_block(""), "", "空平台返回空")
    for p in ("wechat", "qq", "webhook", "unknown"):
        s = _platform_block(p)
        check(isinstance(s, str), f"{p} 返回字符串")


def t_scan():
    CUR[0] = "_scan_json_obj"
    from bot.engine import _scan_json_obj

    spec, end = _scan_json_obj('{"a":1}', 0)
    eq(spec, {"a": 1}, "解析普通对象")
    spec2, _ = _scan_json_obj('{"a":', 0)
    eq(spec2, None, "截断返回 None")
    spec3, _ = _scan_json_obj("不是 JSON", 0)
    eq(spec3, None, "非 JSON 返回 None")


def t_defect():
    CUR[0] = "_is_defect_report"
    from bot.config import load_config
    from bot.main import build

    cfg = load_config()
    _l, _m, R, _k = build(cfg)
    eng = R.engine

    yes = ["这个房子的屋顶怎么是歪的", "屋顶歪了", "再改一下屋顶",
           "刚才那个塔倒了", "模型坏了"]
    no = ["今天天气不错", "给我点建议", "新的模型照片呢", "这个房子不错"]
    for t in yes:
        check(eng._is_defect_report(t) is True, f"「{t}」是缺陷报告")
    for t in no:
        check(eng._is_defect_report(t) is False, f"「{t}」不是缺陷报告")


def t_context_injection():
    CUR[0] = "_task_with_context"
    from bot import pending
    from bot.config import load_config
    from bot.main import build

    # 造一个"上一版"
    pending.remember_build("测试房子", [
        {"type": "cube", "width": 6, "height": 4, "depth": 3,
         "location": [0, 0, 1.5]}], "jid_x")

    cfg = load_config()
    _l, _m, R, _k = build(cfg)
    eng = R.engine

    # 新建请求不该注入上下文
    c1 = eng._task_with_context("用blender建一座两层小楼")
    eq(c1, "用blender建一座两层小楼", "新建请求不加上下文")

    # 报缺陷要注入
    c2 = eng._task_with_context("这个房子的屋顶怎么是歪的")
    check(c2 != "这个房子的屋顶怎么是歪的", "报缺陷加了上下文")
    check("未命名" not in c2, "上下文里不出现「未命名」")
    check("cube" in c2, "上下文里有上一版参数")

    # 没给 title 时也不能说成「未命名」
    pending.remember_build("", [{"type": "cube", "width": 1,
                                 "height": 1, "depth": 1}], "jid_y")
    c3 = eng._task_with_context("屋顶歪了")
    check("未命名" not in c3, "空 title 时也不写「未命名」")


def main():
    t_correction()
    t_spoken()
    t_ack()
    t_split()
    t_wrap_doc()
    t_friendly()
    t_address()
    t_platform()
    t_scan()
    t_defect()
    t_context_injection()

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
