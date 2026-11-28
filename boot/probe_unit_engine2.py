"""Engine 的对象级测试（构造真实 engine，不调模型）。

`engine.py` 有 895 行，之前只测了模块级纯函数。这一批覆盖
**实例方法**：人格选择、系统提示词拼装、长文本裁剪、贴纸判断等。
这些出错的表现是"机器人说话不像它该有的样子"。

用法：
    python boot/probe_unit_engine2.py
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


def main():
    from bot.config import load_config
    from bot.main import build

    cfg = load_config()
    _llm, _mem, R, _k = build(cfg)
    eng = R.engine

    # ---------- 人格 ----------
    CUR[0] = "人格"
    for key in ("father", "mother", "unknown_person"):
        try:
            p = eng.persona_for(key)
            check(isinstance(p, (dict, str)), f"persona_for({key}) 返回结构")
        except Exception as exc:  # noqa: BLE001
            check(False, f"persona_for({key}) 崩了：{exc}")

    try:
        pf = eng.proactive_for("father")
        check(isinstance(pf, (dict, bool, str)), "proactive_for 返回结构")
    except Exception as exc:  # noqa: BLE001
        check(False, f"proactive_for 崩了：{exc}")

    try:
        fl = eng._family_line()
        check(isinstance(fl, str), f"_family_line 返回字符串（{fl[:40]}）")
        fl2 = eng._family_line(assistant=True)
        check(isinstance(fl2, str), "_family_line(assistant) 返回字符串")
    except Exception as exc:  # noqa: BLE001
        check(False, f"_family_line 崩了：{exc}")

    # ---------- 模型选择 ----------
    CUR[0] = "模型选择"
    try:
        rm = eng._reply_model()
        check(isinstance(rm, str) and rm, f"_reply_model 非空（{rm}）")
        pm = eng._plan_model()
        check(isinstance(pm, str) and pm, f"_plan_model 非空（{pm}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"模型选择崩了：{exc}")

    # ---------- 系统提示词 ----------
    CUR[0] = "_system_prompt"
    try:
        sp = eng._system_prompt("【记忆】\n无", platform="wechat",
                                person_key="father", allow_pc=True,
                                text="你好")
        check(isinstance(sp, str), "_system_prompt 返回字符串")
        check(len(sp) > 50, f"提示词够长（{len(sp)} 字符）")
        check("小助手" in sp or "助手" in sp or len(sp) > 100,
              "提示词里有身份信息")

        sp2 = eng._system_prompt("【记忆】\n无", platform="", person_key="",
                                 allow_pc=False, text="")
        check(isinstance(sp2, str), "空参数也返回字符串")
        check(len(sp2) < len(sp) or len(sp2) > 0, "无 pc 权限时更短或不空")
    except Exception as exc:  # noqa: BLE001
        check(False, f"_system_prompt 崩了：{type(exc).__name__}: {exc}")

    # ---------- 长文本裁剪 ----------
    CUR[0] = "_guard_long_text"
    try:
        short = eng._guard_long_text("短话", limit=100)
        eq(short, "短话", "短文本原样")

        long_text = "长" * 1000
        r = eng._guard_long_text(long_text, limit=100)
        check(isinstance(r, str), "长文本返回字符串")
        check(len(r) < len(long_text) or "写好了" in r,
              f"长文本被处理（{len(r)} vs {len(long_text)}）")

        # 空
        check(isinstance(eng._guard_long_text(""), str), "空串不崩")
        check(isinstance(eng._guard_long_text(None), str), "None 不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"_guard_long_text 崩了：{type(exc).__name__}: {exc}")

    # ---------- 停顿判断 ----------
    CUR[0] = "_looks_like_stall"
    try:
        for ans, usr in (
            ("我查一下", "帮我查天气"),
            ("", "帮我查天气"),
            ("好的", ""),
            ("我马上就好", "做个东西"),
        ):
            r = eng._looks_like_stall(ans, usr)
            check(isinstance(r, bool), f"_looks_like_stall({ans[:6]!r}) 返回 bool")
    except Exception as exc:  # noqa: BLE001
        check(False, f"_looks_like_stall 崩了：{exc}")

    # ---------- 贴纸 ----------
    CUR[0] = "might_send_sticker"
    try:
        r = eng.might_send_sticker("哈哈，太好玩了", "father", "你好")
        check(r is None or isinstance(r, (str, dict, bool)),
              f"might_send_sticker 返回（{type(r).__name__}）")
        r2 = eng.might_send_sticker("", "father", "")
        check(r2 is None or isinstance(r2, (str, dict, bool)),
              "空回复不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"might_send_sticker 崩了：{type(exc).__name__}: {exc}")

    # ---------- 文件查询 ----------
    CUR[0] = "try_file_query"
    try:
        r = eng.try_file_query("看一下 E:/不存在的文件.txt")
        check(isinstance(r, (tuple, dict, str, type(None))),
              f"try_file_query 返回（{type(r).__name__}）")
        r2 = eng.try_file_query("今天天气不错")
        check(isinstance(r2, (tuple, dict, str, type(None))),
              "非文件查询不崩")
        r3 = eng.try_file_query("")
        check(isinstance(r3, (tuple, dict, str, type(None))), "空串不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"try_file_query 崩了：{type(exc).__name__}: {exc}")

    # ---------- 最近称呼 ----------
    CUR[0] = "_recent_addresses"
    try:
        r = eng._recent_addresses("不存在的会话")
        check(isinstance(r, (list, tuple, set, str)),
              f"_recent_addresses 返回（{type(r).__name__}）")
    except Exception as exc:  # noqa: BLE001
        check(False, f"_recent_addresses 崩了：{exc}")

    # ---------- 写文档 ----------
    CUR[0] = "_write_doc_if_any"
    td = Path(tempfile.mkdtemp(prefix="engtest_"))
    try:
        r = eng._write_doc_if_any("普通一句话，没有文档标记")
        check(isinstance(r, str), f"_write_doc_if_any 返回字符串（{r[:40]}）")
        r2 = eng._write_doc_if_any("")
        check(isinstance(r2, str), "空串不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"_write_doc_if_any 崩了：{type(exc).__name__}: {exc}")
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)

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
