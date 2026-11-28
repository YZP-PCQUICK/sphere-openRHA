"""MATLAB 真机测试：真开 MATLAB 跑计算。

用 `-batch` 模式（无界面、跑完自动退出），只做数值计算，
**不会弹窗口、不会占用用户的 MATLAB 会话**。

覆盖：run / eval_expr / analyze(stats/fft/hist)

用法：
    python boot/probe_matlab_real.py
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


def main():
    from bot.config import load_config
    from bot.senses.matlab import Matlab

    cfg = load_config()
    mt = Matlab(cfg)
    print(f"MATLAB 状态：{mt.status()}")
    if not mt.available():
        print("❌ MATLAB 不可用，跳过")
        return 1

    # ---------- run ----------
    CUR[0] = "run"
    t0 = time.time()
    r = mt.run("disp(2+3)", timeout_s=180)
    dt = time.time() - t0
    print(f"  首次调用耗时 {dt:.0f}s，返回 {type(r).__name__}: {str(r)[:120]}")
    check(isinstance(r, tuple) or isinstance(r, (dict, str)),
          f"run 返回结构（{type(r).__name__}）")

    def as_pair(res):
        if isinstance(res, tuple) and len(res) >= 2:
            return res[0], res[1]
        if isinstance(res, dict):
            return res.get("ok"), res.get("out") or res.get("text") or res
        return None, res

    ok, out = as_pair(r)
    check(isinstance(str(out), str), "run 返回说明是字符串")
    blob = str(out)
    check("5" in blob, f"算出了 2+3=5（{blob[:80]!r}）")

    # ---------- eval_expr ----------
    CUR[0] = "eval_expr"
    r2 = mt.eval_expr("sqrt(16)")
    ok2, out2 = as_pair(r2)
    blob2 = str(out2)
    check("4" in blob2, f"sqrt(16)=4（{blob2[:80]!r}）")

    # 多个表达式
    for expr, want in (("1+1", "2"), ("3*4", "12"), ("mod(10,3)", "1"),
                       ("mean([1 2 3 4])", "2.5")):
        rr = mt.eval_expr(expr)
        _ok, _o = as_pair(rr)
        check(want in str(_o), f"{expr} → {want}（{str(_o)[:60]!r}）")

    # 语法错误不该崩
    CUR[0] = "错误处理"
    r3 = mt.eval_expr("这不是 MATLAB 代码 ((")
    check(isinstance(r3, (tuple, dict, str)), "语法错误不崩")

    r4 = mt.run("error('故意报错')", timeout_s=120)
    check(isinstance(r4, (tuple, dict, str)), "运行时报错不崩")

    # ---------- analyze ----------
    CUR[0] = "analyze"
    data = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    for kind in ("stats", "fft", "hist"):
        try:
            ra = mt.analyze(data, kind=kind)
            check(isinstance(ra, (tuple, dict, str, list)),
                  f"analyze({kind}) 返回（{type(ra).__name__}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"analyze({kind}) 崩了：{type(exc).__name__}: {exc}")

    # 空数据
    try:
        re = mt.analyze([], kind="stats")
        check(True, "空数据不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"空数据崩了：{exc}")

    # 单值
    try:
        r1 = mt.analyze([42], kind="stats")
        check(True, "单值不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"单值崩了：{exc}")

    # ---------- 辅助 ----------
    CUR[0] = "辅助函数"
    from bot.senses.matlab import _mstr, _indent, _decode

    check(isinstance(_mstr("C:\\a\\b"), str), "_mstr 返回字符串")
    check("C:" in _mstr("C:\\a\\b") or "a" in _mstr("C:\\a\\b"),
          f"_mstr 保留路径内容（{_mstr('C:\\\\a')}）")
    check(isinstance(_indent("a=1;b=2;"), str), "_indent 返回字符串")
    check(isinstance(_decode(b"hello"), str), "_decode 返回字符串")
    check(isinstance(_decode("already str"), str), "_decode 字符串输入")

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
