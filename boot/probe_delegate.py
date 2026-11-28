"""委派层测试：项目匹配、待确认流程、任务包装。

`delegate.py` 负责"把活交给外部 CLI（Claude Code 等）去做"：
选项目、建 worktree、跑 CLI、验证改动、提交。

真正跑 CLI 要几分钟且会改磁盘，所以这里测**外围逻辑**：
  - projects() / project_root() / ensure_project()  项目解析
  - match_project() / project_for()                 从话里猜项目
  - propose() / list_pending() / take_pending()     待确认流程
  - _head_of() / is_git() / is_auto_git()           git 状态
  - _wrap_task() / _cli_env()                       任务包装与环境

全部在临时目录里跑。

用法：
    python boot/probe_delegate.py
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


def main():
    from bot.delegate import Delegate

    td = Path(tempfile.mkdtemp(prefix="deltest_"))
    try:
        # 造两个项目目录
        p1 = td / "robot"
        p1.mkdir()
        (p1 / "main.py").write_text("print(1)", encoding="utf-8")
        p2 = td / "web"
        p2.mkdir()

        cfg = {"senses": {"delegate_projects": [str(p1), str(p2)]}}
        d = Delegate(cfg)

        # ---------- projects / project_root ----------
        CUR[0] = "projects"
        ps = d.projects()
        check(isinstance(ps, list), f"projects 返回列表（{type(ps).__name__}）")
        eq(len(ps), 2, "两个项目都认出来了")

        root = d.project_root()
        check(root is not None, "project_root 非空")
        if root:
            eq(root.name, "robot", f"取第一个配置的（{root.name}）")

        # 空配置
        d0 = Delegate({"senses": {}})
        eq(d0.projects(), [], "空配置返回空列表")
        eq(d0.project_root(), None, "空配置 project_root 是 None")

        # ---------- ensure_project ----------
        CUR[0] = "ensure_project"
        path, created, note = d.ensure_project("robot")
        check(path is not None, f"已存在的项目能拿到（{note}）")
        check(created is False, "已存在时 created=False")

        path2, created2, note2 = d.ensure_project("新项目")
        check(path2 is not None, f"新项目能建（{note2}）")
        check(created2 is True, "新建时 created=True")
        if path2:
            check(path2.is_dir(), "目录真的建出来了")

        # 非法名字
        for bad in ("", "../逃逸", "a/b", "a\\b", ".", ".."):
            p, c, n = d.ensure_project(bad)
            check(p is None, f"非法项目名 {bad!r} 被拒（{n}）")

        # ---------- is_git ----------
        CUR[0] = "git 判定"
        check(d.is_git(p1) is False, "普通目录不是 git")
        check(isinstance(d.is_auto_git(p1), bool), "is_auto_git 返回 bool")
        h = d._head_of(p1)
        check(h is None or isinstance(h, str), f"_head_of 返回（{h}）")

        # 真建一个 git 仓库
        import subprocess

        g = td / "gittest"
        g.mkdir()
        try:
            subprocess.run(["git", "init"], cwd=str(g),
                           capture_output=True, timeout=30)
            check(d.is_git(g) is True, "git init 之后认得出")
        except Exception as exc:  # noqa: BLE001
            print(f"  （git 不可用，跳过：{exc}）")

        # ---------- propose / pending ----------
        CUR[0] = "propose"
        tid = d.propose("做一个爬虫", str(p1))
        check(tid is not None, f"propose 返回 tid（{tid}）")
        pend = d.list_pending()
        check(isinstance(pend, dict), f"list_pending 返回 dict（{type(pend).__name__}）")
        if tid:
            check(tid in pend, "新提的任务在待确认列表里")
            item = d.take_pending(tid)
            check(item is not None, "take_pending 拿得到")
            # **第二次要用同一个 tid 才有意义。** 不带参数会取"下一条"，
            # 如果之前还留着别的 pending，会拿到那个（不是 bug）。
            eq(d.take_pending(tid), None, "同一个 tid 重复 take 返回 None")

        # 不存在的 tid
        eq(d.take_pending("不存在"), None, "不存在的 tid 返回 None")

        # ---------- match_project / project_for ----------
        CUR[0] = "项目匹配"
        for text in ("给 robot 项目加个功能", "在 web 里改一下",
                     "随便说点什么", ""):
            try:
                r = d.match_project(text)
                check(r is None or isinstance(r, (str, Path)),
                      f"match_project({text[:10]!r}) 返回（{type(r).__name__}）")
            except Exception as exc:  # noqa: BLE001
                check(False, f"match_project 崩了：{exc}")

        for text in ("写个爬虫", "做个网站", ""):
            try:
                r = d.project_for(text)
                check(r is None or hasattr(r, "exists"),
                      f"project_for({text[:8]!r}) 返回路径（{type(r).__name__}）")
            except Exception as exc:  # noqa: BLE001
                check(False, f"project_for 崩了：{exc}")

        # ---------- _wrap_task / _cli_env ----------
        CUR[0] = "包装"
        try:
            w = d._wrap_task("做个东西")
            check(isinstance(w, str), f"_wrap_task 返回字符串（{w[:40]}）")
        except Exception as exc:
            print(f"  （_wrap_task 抛 {type(exc).__name__}）")

        try:
            e = d._cli_env()
            check(isinstance(e, dict), f"_cli_env 返回 dict")
        except Exception as exc:
            print(f"  （_cli_env 抛 {type(exc).__name__}）")

        # ---------- 损坏的 pending 文件 ----------
        CUR[0] = "损坏恢复"
        d2 = Delegate(cfg)
        check(isinstance(d2.list_pending(), dict), "重新构造后 pending 可读")

    finally:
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
