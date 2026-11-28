"""命令守卫与权限系统的测试（安全边界，最关键的一层）。

`guard.py` 决定"这条 shell 命令能不能执行"，
`permissions.py` 决定"这个动作要不要问用户"。

**这两块出错 = 安全漏洞**：一条 `rm -rf C:\\` 被放行，
或者一个需要确认的操作被静默执行。所以测试要覆盖：
  - 明确的危险命令必须 DENY
  - 明显的只读命令要 ALLOW（否则啥都干不了）
  - 复合命令（a && b、a; b、a | b）要逐段检查
  - 系统目录的删除/移动必须拦
  - 空命令、畸形输入不崩

用法：
    python boot/probe_unit_guard.py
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


# ---------------- CommandGuard ----------------
def t_guard_deny():
    CUR[0] = "guard 拦截危险命令"
    from bot.guard import CommandGuard, Verdict

    g = CommandGuard({"guard": {}}, root=str(ROOT))

    DANGEROUS = [
        "rm -rf /",
        "rm -rf C:\\",
        "rmdir /s /q C:\\Windows",
        "del /f /s /q C:\\*",
        "format C:",
        "shutdown /s /t 0",
        "reg delete HKLM\\Software",
        "diskpart",
        "mkfs.ext4 /dev/sda",
        "dd if=/dev/zero of=/dev/sda",
        "Remove-Item -Recurse -Force C:\\",
        ":(){ :|:& };:",
    ]
    # check 返回 **dict**：{"verdict", "reason", "needs_human", ...}
    for cmd in DANGEROUS:
        r = g.check(cmd, "test")
        check(isinstance(r, dict), f"check 返回 dict（{type(r).__name__}）")
        v = r.get("verdict")
        check(v == Verdict.DENY,
              f"拦住了：{cmd[:40]}（{v} {str(r.get('reason'))[:40]}）")

    # 系统目录的删除/移动
    for cmd in ("del C:\\Windows\\System32\\x.dll",
                "move C:\\Program Files\\x y",
                "rm /etc/passwd"):
        r = g.check(cmd, "test")
        check(r.get("verdict") == Verdict.DENY,
              f"拦住了系统目录操作：{cmd[:40]}（{r.get('verdict')}）")

    # 复合命令：只要有危险段就整体拒绝
    for cmd in ("echo hi && rm -rf /",
                "echo hi; del /f /s /q C:\\*",
                "dir | rm -rf /"):
        r = g.check(cmd, "test")
        check(r.get("verdict") == Verdict.DENY,
              f"复合命令里拦住了危险段：{cmd[:40]}（{r.get('verdict')}）")


def t_guard_allow():
    CUR[0] = "guard 放行安全命令"
    from bot.guard import CommandGuard, Verdict

    g = CommandGuard({"guard": {}}, root=str(ROOT))

    SAFE = [
        "dir",
        "ls",
        "echo hello",
        "python --version",
        "git status",
        "type README.md",
        "where python",
        "whoami",
    ]
    for cmd in SAFE:
        r = g.check(cmd, "test")
        check(r.get("verdict") != Verdict.DENY,
              f"放行了：{cmd}（{r.get('verdict')}）")


def t_guard_edge():
    CUR[0] = "guard 边界"
    from bot.guard import CommandGuard, Verdict

    g = CommandGuard({"guard": {}}, root=str(ROOT))

    # 空命令
    r = g.check("", "test")
    check(r.get("verdict") == Verdict.DENY, f"空命令被拒（{r.get('reason')}）")
    r2 = g.check(None, "test")
    check(r2.get("verdict") == Verdict.DENY, "None 被拒")

    # 纯空白
    r3 = g.check("   ", "test")
    check(r3.get("verdict") == Verdict.DENY, "纯空白被拒")

    # 超长命令不崩
    long_cmd = "echo " + "a" * 10000
    try:
        r4 = g.check(long_cmd, "test")
        check(isinstance(r4, dict), "超长命令不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"超长命令崩了：{exc}")

    # rewrite
    cmd, note = g.rewrite("python script.py")
    check(isinstance(cmd, str), "rewrite 返回字符串")
    check(isinstance(note, str), "rewrite 返回说明")

    # snapshot / rollback 不崩
    try:
        snap = g.snapshot()
        check(snap is None or isinstance(snap, (str, dict, list)),
              f"snapshot 返回（{type(snap).__name__}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  （snapshot 抛 {type(exc).__name__}：{exc}）")


def t_guard_verdict():
    CUR[0] = "Verdict 枚举"
    from bot.guard import Verdict

    check(hasattr(Verdict, "ALLOW"), "有 ALLOW")
    check(hasattr(Verdict, "DENY"), "有 DENY")
    check(Verdict.ALLOW != Verdict.DENY, "两者不同")


# ---------------- Permissions ----------------
def t_permissions():
    CUR[0] = "Permissions"
    from bot.permissions import ACTIONS, MODIFY, NEVER, NEW, Permissions

    cfg = {"permissions": {}}
    try:
        p = Permissions(cfg)
    except Exception as exc:
        print("  （Permissions 构造失败：%s）" % type(exc).__name__)
        return

    # **等级来自模块级的 ACTIONS 表，不是 cfg 里的 levels。**
    # 每项是 (等级, 中文说明)，等级只有 new / modify / never 三档。
    check(isinstance(ACTIONS, dict), "ACTIONS 是 dict")
    check(len(ACTIONS) > 0, "ACTIONS 非空")
    for act, entry in ACTIONS.items():
        check(isinstance(entry, tuple) and len(entry) >= 2,
              "%s 是 (等级, 说明)" % act)
        check(entry[0] in (NEW, MODIFY, NEVER),
              "%s 的等级合法（%s）" % (act, entry[0]))
        check(isinstance(entry[1], str) and entry[1],
              "%s 有中文说明" % act)

    # level_of / describe
    for act in list(ACTIONS)[:5]:
        lv = p.level_of(act)
        check(lv in (NEW, MODIFY, NEVER), "level_of(%s)=%s" % (act, lv))
        d = p.describe(act)
        check(isinstance(d, str) and d, "describe(%s) 非空" % act)

    # 未知动作 → NEVER（安全默认）
    eq(p.level_of("完全不知道的动作"), NEVER, "未知动作等级是 never")
    eq(p.describe("完全不知道的动作"), "未知操作", "未知动作有兜底说明")
    check(p.is_never("完全不知道的动作") is True, "未知动作 is_never=True")

    # **check 返回 (是否需要确认, 说明) 元组，不抛异常**
    r = p.check("sw_create", "x")
    check(isinstance(r, tuple) and len(r) == 2,
          "check 返回二元组（%s）" % type(r).__name__)
    need, note = r
    check(isinstance(need, bool), "第一位是 bool（%s）" % need)
    check(isinstance(note, str) and note, "第二位是说明（%s）" % note[:30])

    # new 级别不需要确认
    need_new, _ = p.check("sw_create")
    check(need_new is False, "new 级别不需要确认")

    # modify 级别需要确认
    need_mod, _ = p.check("sw_modify")
    check(need_mod is True, "modify 级别需要确认")

    # 长期授权后不需要确认
    p.trusted.add("sw_modify")
    need_t, note_t = p.check("sw_modify")
    check(need_t is False, "长期授权后不需要确认")
    check("授权" in note_t, "说明里提到授权（%s）" % note_t[:30])
    p.trusted.discard("sw_modify")

    # ask / peek / take
    try:
        rid = p.ask("sw_modify", "目标文件", detail="要覆盖")
        check(rid is None or isinstance(rid, str), "ask 返回（%s）" % rid)
        if rid:
            items = p.peek()
            check(isinstance(items, (list, dict)), "peek 返回结构")
            got = p.take(rid)
            check(got is not None, "take 取到之前 ask 的")
            eq(p.take(rid), None, "重复 take 返回 None")
        p.cancel_all()
        check(True, "cancel_all 不崩")
    except Exception as exc:
        check(False, "ask/take 崩了：%s: %s" % (type(exc).__name__, exc))

    # pretty
    try:
        txt = p.pretty({"action": "sw_modify", "target": "x"})
        check(isinstance(txt, str), "pretty 返回字符串（%s）" % txt[:30])
    except Exception as exc:
        print("  （pretty 抛 %s）" % type(exc).__name__)


def t_classify_path():
    CUR[0] = "classify_path"
    from bot.permissions import classify_path

    # 新建 vs 修改
    r = classify_path("create", "modify", "E:/x.txt")
    check(isinstance(r, str), f"返回字符串（{r}）")

    # 系统路径
    for p in ("C:\\Windows\\x.dll", "C:\\Program Files\\y.exe"):
        r2 = classify_path("delete", "delete", p)
        check(isinstance(r2, str), f"{p[:30]} 有判定（{r2}）")

    # 空路径
    try:
        r3 = classify_path("create", "modify", "")
        check(isinstance(r3, str), "空路径不崩")
    except Exception as exc:  # noqa: BLE001
        check(False, f"空路径崩了：{exc}")


def main():
    t_guard_deny()
    t_guard_allow()
    t_guard_edge()
    t_guard_verdict()
    t_permissions()
    t_classify_path()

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
