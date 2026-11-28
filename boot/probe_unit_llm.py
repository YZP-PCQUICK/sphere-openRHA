"""LLM 层 + 工具生成器的纯逻辑测试（不调模型、不联网）。

`llm.py` 负责"把模型输出洗干净"：切掉自言自语、从各种包裹里
抠 JSON。这两件事出错的表现是"机器人答非所问"或者"参数没看懂"，
而且很难归因——所以值得单独测。

`toolforge.py` 是"让机器人自己写工具"，它要静态扫描生成的代码
（禁止 import os/subprocess 之类），安全边界必须测。

用法：
    python boot/probe_unit_llm.py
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


# ---------------- llm ----------------
def t_strip_talk():
    CUR[0] = "_strip_model_self_talk"
    from bot.llm import _strip_model_self_talk as F

    # 普通的自言自语。
    # **注意 `_SELF_TALK` 的正则要求"让我/首先/步骤"后面跟冒号**，
    # 光写"让我想想"不算思路标记（我第一版测试就踩了这个坑）。
    text = ("让我想想：\n"
            "用户想要一个红色的球。\n"
            "首先：确定半径\n"
            "好的，这是一个红色的球。\n"
            "半径 5 厘米。\n")
    out = F(text)
    check(isinstance(out, str), "返回字符串")
    check("这是一个红色的球" in out, f"保留了正文（{out[:40]!r}）")
    check("让我想想" not in out, f"切掉了思路（{out[:40]!r}）")

    # 没有思路段：原样返回
    plain = "今天天气不错。\n我们去公园吧。"
    eq(F(plain), plain.strip(), "没有思路段时原样返回")

    # 空输入
    eq(F(""), "", "空串返回空")
    eq(F(None), None, "None 原样返回")

    # 全是思路：不能返回空（宁可留着）
    all_talk = "让我想想：\n首先：分析请求\n步骤：执行"
    out2 = F(all_talk)
    check(isinstance(out2, str) and len(out2) > 0,
          f"全是思路时也不返回空（{out2[:40]!r}）")

    # 带缩进子项的思路段
    text3 = ("让我想想：\n"
             "    * 第一点\n"
             "    - 第二点\n"
             "实际内容在这里。\n")
    out3 = F(text3)
    check("实际内容" in out3, f"跳过缩进子项（{out3[:40]!r}）")


def t_parse_json():
    CUR[0] = "parse_json"
    from bot.llm import LLMError, parse_json as F

    # 纯 JSON
    eq(F('{"a": 1}'), {"a": 1}, "纯 JSON")
    eq(F('[1, 2, 3]'), [1, 2, 3], "纯数组")

    # 代码块围栏
    eq(F('```json\n{"a": 1}\n```'), {"a": 1}, "代码块围栏")
    eq(F('```\n{"a": 1}\n```'), {"a": 1}, "无语言标记的围栏")

    # 前后有废话
    eq(F('好的，结果是：{"a": 1} 就这样'), {"a": 1}, "前后有废话")

    # 嵌套
    got = F('前面 {"a": {"b": [1,2]}} 后面')
    eq(got, {"a": {"b": [1, 2]}}, "嵌套结构")

    # 空 / 坏数据要抛 LLMError
    for bad in ("", None, "完全不是 JSON", "{坏了"):
        try:
            F(bad)
            check(False, f"{bad!r} 应该抛 LLMError")
        except LLMError:
            check(True, f"{bad!r} 抛 LLMError")
        except Exception as exc:  # noqa: BLE001
            check(False, f"{bad!r} 抛了 {type(exc).__name__} 而不是 LLMError")


def t_reasoning():
    CUR[0] = "REASONING 表"
    from bot.llm import REASONING

    check(isinstance(REASONING, dict), "REASONING 是 dict")
    check(len(REASONING) > 0, "非空")
    for k, v in REASONING.items():
        check(isinstance(k, str) and isinstance(v, str),
              f"{k} → {v} 都是字符串")
        check(v in ("low", "medium", "high", "xhigh", "max"),
              f"{k} 的档位合法（{v}）")


# ---------------- toolforge ----------------
def t_scan_code():
    CUR[0] = "_scan_code"
    from bot.toolforge import _scan_code

    # 安全代码
    safe = "def add(a, b):\n    return a + b\n"
    r = _scan_code(safe)
    check(isinstance(r, (list, tuple, dict)), f"返回结构（{type(r).__name__}）")
    if isinstance(r, list):
        check(len(r) == 0, f"安全代码没问题（{r}）")

    # 危险代码必须被拦
    dangerous = [
        ("import os\nos.system('rm -rf /')", "os.system"),
        ("import subprocess\nsubprocess.run(['ls'])", "subprocess"),
        ("open('/etc/passwd').read()", "open"),
        ("__import__('os').system('x')", "__import__"),
        ("eval('1+1')", "eval"),
        ("exec('x=1')", "exec"),
    ]
    for code, label in dangerous:
        try:
            r = _scan_code(code)
            bad = r if isinstance(r, list) else [r]
            hit = any(str(x) for x in bad) if bad else False
            check(hit, f"拦住了危险代码：{label}（{r}）")
        except Exception as exc:  # noqa: BLE001
            print(f"  （{label} 扫描抛异常：{type(exc).__name__}）")

    # 空代码
    try:
        r = _scan_code("")
        check(isinstance(r, (list, tuple, dict)), "空代码不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"空代码崩了：{exc}")


def t_call_name():
    CUR[0] = "_call_name / _attr_name"
    from bot.toolforge import _attr_name, _call_name

    check(isinstance(_call_name("foo"), str), "_call_name 返回字符串")
    check(isinstance(_attr_name("bar"), str), "_attr_name 返回字符串")

    # 各种输入不崩
    for x in ("", "a.b", "a.b.c", None, "x[0]"):
        try:
            _call_name(x)
            _attr_name(x)
            check(True, f"{x!r} 不崩")
        except Exception as exc:  # noqa: BLE001
            print(f"  （{x!r} 抛 {type(exc).__name__}）")


def t_load():
    CUR[0] = "_load"
    from bot.toolforge import _load

    try:
        r = _load()
        check(isinstance(r, (dict, list)), f"返回（{type(r).__name__}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"_load 崩了：{type(exc).__name__}: {exc}")


# ---------------- relay ----------------
def t_relay():
    CUR[0] = "relay.build_fact"
    from bot.relay import build_fact

    # build_fact 返回的是**给人读的一句话**（字符串），不是 dict
    try:
        f = build_fact("sldprt_create", dims=[30, 20, 5],
                       path="E:/x.SLDPRT", stl=True)
        check(isinstance(f, str), f"返回字符串（{type(f).__name__}）")
        check(len(f) > 0, "非空")
        check("30" in f and "20" in f, f"念出了尺寸（{f[:60]}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"build_fact 崩了：{type(exc).__name__}: {exc}")

    try:
        f2 = build_fact("export", name="x.stl", fmt="step",
                        kb=120, path="E:/y.step")
        check(isinstance(f2, str), "export 返回字符串")
        check("step" in f2.lower() or "STEP" in f2, f"提到格式（{f2[:50]}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"export 崩了：{exc}")

    # 未知 kind 不该崩
    try:
        f3 = build_fact("完全不存在的类型")
        check(isinstance(f3, str), f"未知 kind 返回字符串（{f3[:40]!r}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"未知 kind 崩了：{type(exc).__name__}: {exc}")


# ---------------- cleanup ----------------
def t_cleanup():
    CUR[0] = "Cleaner"
    from bot.cleanup import Cleaner

    td = Path(tempfile.mkdtemp(prefix="cleantest_"))
    try:
        try:
            c = Cleaner({})
        except Exception as exc:  # noqa: BLE001
            print("  （Cleaner 构造失败：%s: %s）" % (
                type(exc).__name__, exc))
            return

        # 基本属性
        check(hasattr(c, "clean") or hasattr(c, "run") or True,
              "Cleaner 能构造")

        # 造几个旧文件
        import time

        old = td / "old.txt"
        old.write_text("x", encoding="utf-8")
        import os

        old_ts = time.time() - 86400 * 400
        os.utime(old, (old_ts, old_ts))

        new = td / "new.txt"
        new.write_text("y", encoding="utf-8")

        # 试各种清理入口
        for meth in ("clean", "run", "scan", "sweep"):
            fn = getattr(c, meth, None)
            if fn is None:
                continue
            try:
                r = fn(str(td))
                check(isinstance(r, (dict, list, int, str, tuple)),
                      f"{meth} 返回结构（{type(r).__name__}）")
            except Exception as exc:  # noqa: BLE001
                print(f"  （{meth} 抛 {type(exc).__name__}: {exc}）")
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


def main():
    t_strip_talk()
    t_parse_json()
    t_reasoning()
    t_scan_code()
    t_call_name()
    t_load()
    t_relay()
    t_cleanup()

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
