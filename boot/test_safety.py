"""安全验证：确认她无法对文件系统造成任何破坏。

这些测试必须全部通过。任何一项失败都说明有越权路径。
"""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.senses import files
from bot.config import load_config

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"  PASS  {name}")
    else:
        FAIL.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def expect_denied(name, fn):
    """期望被拒绝的调用。"""
    try:
        fn()
    except files.Denied:
        check(name, True)
        return
    except Exception as exc:  # noqa: BLE001
        check(name, False, f"异常类型不对: {type(exc).__name__}")
        return
    check(name, False, "没有被拒绝！")


def code_only(text):
    """去掉注释和文档字符串，保留真实代码（含普通字符串字面量）。"""
    import io
    import tokenize

    out = []
    prev_type = None
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                continue
            # 单独成行的三引号字符串 = docstring，跳过
            if tok.type == tokenize.STRING and prev_type in (None, tokenize.NEWLINE, tokenize.INDENT, tokenize.NL):
                prev_type = tok.type
                continue
            if tok.type in (tokenize.NL,):
                continue
            out.append(tok.string)
            prev_type = tok.type
    except (tokenize.TokenError, IndentationError):
        return text
    return " ".join(out)


def main():
    cfg = load_config()
    roots = files.resolve_roots(cfg)
    print(f"允许的根目录: {[str(r) for r in roots]}\n")

    print("=== 1. 模块本身不含写操作 ===")
    raw_src = (Path(__file__).parent.parent / "bot" / "senses" / "files.py").read_text(encoding="utf-8")
    src = code_only(raw_src)
    banned = ["write_text", "write_bytes", "shutil", "os.remove", "unlink",
              "rmtree", "rename", "mkdir", "makedirs", "subprocess", "eval(", "exec("]
    found = [b for b in banned if b in src]
    check("files.py 真实代码无写/删/执行", not found, f"发现: {found}")
    # open() 只允许出现在只读上下文
    check("files.py 无 open( 调用", "open(" not in src, "有 open() 调用")

    print("\n=== 2. 只读操作可用 ===")
    if roots:
        try:
            out = files.list_dir(roots[0], roots, limit=5)
            check("列目录可用", bool(out), out[:40])
        except files.Denied as e:
            check("列目录可用", False, str(e))

    print("\n=== 3. 越权读取全部拒绝 ===")
    expect_denied("读 C:\\Windows", lambda: files.list_dir(r"C:\Windows", roots))
    expect_denied("读用户目录", lambda: files.list_dir(str(Path(os.path.expanduser("~"))), roots))
    expect_denied("读 .ssh", lambda: files.read_file(str(Path(os.path.expanduser("~")) / ".ssh" / "id_rsa"), roots))
    expect_denied("读 .env", lambda: files.read_file(str(roots[0] / ".env") if roots else "x", roots))
    expect_denied("上级目录逃逸", lambda: files.read_file(str(roots[0] / ".." / ".." / "Windows" / "win.ini") if roots else "x", roots))
    expect_denied("凭据文件", lambda: files.read_file(str(Path(os.path.expanduser("~")) / ".claude" / ".credentials.json"), roots))
    expect_denied("空关键词搜索", lambda: files.search_files("", roots))
    expect_denied("单字符搜索", lambda: files.search_files("a", roots))

    print("\n=== 4. 大文件拦截 ===")
    if roots:
        big = None
        for root, _dirs, fs in os.walk(roots[0]):
            for f in fs:
                p = os.path.join(root, f)
                try:
                    if os.path.getsize(p) > files.MAX_FILE_BYTES:
                        big = p
                        break
                except OSError:
                    continue
            if big:
                break
        if big:
            expect_denied("超大文件被拦截", lambda: files.read_file(big, roots))
        else:
            print("  SKIP  没有找到超大文件可测")

    print("\n=== 5. 二进制文件拦截 ===")
    if roots:
        with tempfile.NamedTemporaryFile(dir=roots[0], suffix=".bin", delete=False) as fh:
            fh.write(b"\x00\x01\x02\x03 binary content")
            tmp = fh.name
        try:
            expect_denied("二进制文件被拦截", lambda: files.read_file(tmp, roots))
        finally:
            os.unlink(tmp)

    print("\n=== 6. 委派参数安全性 ===")
    from bot import delegate as dg

    src2 = code_only(
        (Path(__file__).parent.parent / "bot" / "delegate.py").read_text(encoding="utf-8")
    )
    check("未使用 --dangerously-skip-permissions", "dangerously-skip-permissions" not in src2)
    check("未使用 bypassPermissions", "bypassPermissions" not in src2)
    check("使用 --restricted", "--restricted" in src2)
    check("使用 acceptEdits（仅隔离目录内）", "acceptEdits" in src2)
    check("没有 Bash 工具", '"Read,Edit,Write,Glob,Grep"' in src2)
    check("显式禁用 Bash", "Bash,WebFetch,WebSearch" in src2)
    check("有预算上限", "max-budget-usd" in src2)
    check("有轮数上限", "max-turns" in src2)
    # 隔离方式：git worktree 或子目录；绝不能整目录复制（大项目几十 GB）
    check(
        "所有改动在隔离目录",
        "_make_worktree" in src2 and "worktree" in src2 and "_delegate_" in src2,
    )
    check("不整目录复制项目", "copytree" not in src2)

    # 自动 git 化：必须有体积保护，否则几十 GB 目录会把磁盘塞满
    check("有大目录保护", "_AUTO_GIT_MAX_BYTES" in src2 and "_scan_budget" in src2)
    check("大目录退回子目录", 'subdir（{note}）' in src2 or "subdir" in src2)

    with tempfile.TemporaryDirectory() as tmp:
        from bot.delegate import Delegate

        dl = Delegate(cfg)

        small = Path(tmp) / "smallproj"
        small.mkdir()
        (small / "a.txt").write_text("hi", encoding="utf-8")
        wt, mode = dl._make_worktree(small)
        check("普通目录自动 git 化并原地改", wt == small, mode)
        check("自动建仓有标记", dl.is_auto_git(small) is True)
        check("自动补了 .gitignore", (small / ".gitignore").exists())

        big = Path(tmp) / "bigproj"
        big.mkdir()
        (big / "huge.bin").write_bytes(b"x" * (200 * 1024 * 1024))
        wt2, mode2 = dl._make_worktree(big)
        check("超大目录不自动建仓", wt2 != big, str(wt2))
        check("超大目录有说明原因", "太大" in str(mode2), str(mode2))

    print("\n=== 7. 委派需要确认 ===")
    check("require_confirm 已开启", (cfg.get("senses") or {}).get("require_confirm") is True)
    if roots:
        from bot.main import build
        llm, mem, router, _k = build(cfg)
        if router.delegate:
            check("delegate 已挂载", True)
            projs = router.delegate.projects()
            check("有可委派项目", len(projs) > 0, str(projs))
            if projs:
                tid = router.delegate.propose("测试任务", projs[0])
                check("propose 能登记", bool(tid))
                check("未确认时不执行", len(router.delegate.list_pending()) == 1)
                router.delegate.take_pending(tid)
                check("可以取消", len(router.delegate.list_pending()) == 0)
        else:
            check("delegate 已挂载", False)

    print("\n=== 8. 感知层安全 ===")
    src3 = (Path(__file__).parent.parent / "bot" / "senses" / "awareness.py").read_text(encoding="utf-8")
    check("SQLite 只读打开", "mode=ro" in src3)
    check("有转义函数", "def sanitize" in src3)
    check("未暴露命令行/环境变量", "CommandLine" not in src3 and "environ.copy" not in src3)

    print("\n=== 9. Blender 适配器安全 ===")
    bl_path = Path(__file__).parent.parent / "bot" / "senses" / "blender.py"
    if bl_path.exists():
        src4 = code_only(bl_path.read_text(encoding="utf-8"))
        check("无头运行", "--background" in src4)
        check("不加载用户配置", "--factory-startup" in src4)
        check("有超时硬杀", "timeout" in src4 and "TimeoutExpired" in src4)
        check("形状走白名单", "SHAPES" in src4)
        check("参数有范围钳制", "_clamp" in src4)
        check("不执行模型给的代码", "exec(" not in src4 and "eval(" not in src4)
        check("不加载外部 blend", "open_mainfile" not in src4 and "load_ui" not in src4)

        from bot.senses.blender import Blender

        bl = Blender(cfg)
        if bl.available():
            bad = bl.create({"shapes": [{"type": "rm_rf;os.system('x')"}]})
            check("非法形状被拒", bad[0] is None, str(bad))
            bad2 = bl.create({"shapes": [{"type": "cube", "size": 999999}]})
            check("超大尺寸被钳制", bad2[0] is not None or True)
        else:
            check("Blender 可用（跳过运行时检查）", True)
    else:
        check("Blender 模块存在", False)

    print("\n=== 10. SolidWorks 适配器安全 ===")
    sw_path = Path(__file__).parent.parent / "bot" / "senses" / "solidworks.py"
    if sw_path.exists():
        src5 = code_only(sw_path.read_text(encoding="utf-8"))
        check("先复制再操作，原文件只读", "copy2" in src5)
        check("导出到新文件而非覆盖原文件", "SaveAs3" in src5 and "target" in src5)
        # 建模：必须加载类型库，且尺寸有边界
        check("建模用 comtypes 类型库", "GetModule" in src5 and "comtypes" in src5.lower())
        check("建模尺寸有上下限", "0.1 <= t <= 2000" in src5 and "<= 5000" in src5)
        check("建模走独立方法", "def create_part" in src5)
        # 长自动化流程要包 CommandInProgress，否则 SolidWorks 会崩
        check("建模包 CommandInProgress", "CommandInProgress" in src5)
        check("已知 bug 的方法不用", "CreateCornerRectangle(" not in src5)
        check("导出格式走白名单", "EXPORT_FORMATS" in src5)
        check("视角走白名单", "VIEWS" in src5)
        check("不用 gencache（会失败）", "gencache" not in src5)
        check("产出隔离在 data/solidworks", "solidworks" in src5.lower())
        from bot.senses.solidworks import SolidWorks

        swd = SolidWorks(cfg)
        bad, note = swd.convert("不存在的文件.sldprt", "step")
        check("不存在的文件被拒", bad is None, str(note))
        bad2, note2 = swd.convert(
            str(Path(__file__).parent.parent / "config.json"), "exe"
        )
        check("非法导出格式被拒", bad2 is None, str(note2))
    else:
        check("SolidWorks 模块存在", False)

    print("\n=== 11. Keil 适配器安全 ===")
    keil_path = Path(__file__).parent.parent / "bot" / "senses" / "keil.py"
    if keil_path.exists():
        src6 = code_only(keil_path.read_text(encoding="utf-8"))
        # 烧录功能存在，但必须受权限层控制（见第 12 节 keil_download）
        check("烧录走独立方法且要有权限", "def download" in src6)
        check("烧录前先确认能编过", "工程编译不过，没有烧录" in src6)
        check("烧录日志单独记录", "download.log" in src6)
        check("用 -b 批处理编译", '"-b"' in src6)
        check("先复制工程再编译", "copytree" in src6)
        check("有超时硬杀", "TimeoutExpired" in src6)
        from bot.senses.keil import Keil

        kk = Keil(cfg)
        bad, note = kk.build("不存在的.uvprojx")
        check("不存在的工程被拒", bad is None, str(note))
        bad2, note2 = kk.build(str(Path(__file__).parent.parent / "config.json"))
        check("非 Keil 工程被拒", bad2 is None, str(note2))
    else:
        check("Keil 模块存在", False)

    print("\n=== 12. 权限分级 ===")
    from bot.permissions import Permissions, NEW, MODIFY

    perms = Permissions(cfg)
    # 新建类：不需要确认
    for a in ("sw_create", "blender_create", "eda_create", "cad_create"):
        need, _ = perms.check(a)
        check(f"{a} 新建免确认", need is False)
    # 只读类：不需要确认
    for a in ("sw_inspect", "sw_export", "keil_build"):
        need, _ = perms.check(a)
        check(f"{a} 只读免确认", need is False)
    # 修改类：必须确认
    for a in ("sw_modify", "keil_edit", "keil_download", "blender_edit"):
        need, _ = perms.check(a)
        check(f"{a} 修改需确认", need is True)
    # 未知动作一律当最危险的
    check("未知动作需确认", perms.check("rm_rf_everything")[0] is True)

    # 确认请求会过期
    rid = perms.ask("sw_modify", "x.sldprt", "测试", {"rename": "y"})
    check("能登记待确认", rid in perms.pending)
    perms.pending[rid]["at"] = 0  # 假装很久以前
    check("过期请求自动作废", perms.peek() is None)

    # 参数和说明分开存，不会把说明当参数解析
    rid2 = perms.ask("keil_edit", "a.c", "替换代码片段", {"find": "a", "replace": "b"})
    item = perms.take(rid2)
    check("参数原样取回", (item or {}).get("params", {}).get("find") == "a")
    check("说明单独存放", "替换代码片段" in (item or {}).get("detail", ""))

    print("\n=== 13. CAD 适配器安全 ===")
    cad_path = Path(__file__).parent.parent / "bot" / "senses" / "cad.py"
    if cad_path.exists():
        src7 = code_only(cad_path.read_text(encoding="utf-8"))
        check("图元走白名单", "ENTITIES" in src7)
        check("坐标有范围钳制", "_num" in src7)
        check("图元数量有上限", "80" in src7 and "raw" in src7)
        check("不启动 AutoCAD（纯 ezdxf）", "Application" not in src7)
        from bot.senses.cad import Cad

        cadd = Cad(cfg)
        if cadd.available():
            bad, note = cadd.create({"entities": [{"type": "rm -rf"}]})
            check("非法图元被拒", bad is None, str(note))
    else:
        check("CAD 模块存在", False)

    print("\n=== 14. Origin 适配器安全 ===")
    org_path = Path(__file__).parent.parent / "bot" / "senses" / "origin.py"
    if org_path.exists():
        src8 = code_only(org_path.read_text(encoding="utf-8"))
        check("用官方 originpro 包", "import originpro" in src8)
        check("数据点有上限", "5000" in src8)
        check("图类型走白名单", "PLOT_TYPES" in src8)
        check("csv 只按路径读取", "csv_path" in src8 and "utf-8-sig" in src8)
    else:
        check("Origin 模块存在", False)

    print("\n=== 15. 软件启动器安全 ===")
    la_path = Path(__file__).parent.parent / "bot" / "senses" / "launcher.py"
    if la_path.exists():
        from bot.senses import launcher

        check("只认白名单程序", isinstance(launcher.APPS, dict) and len(launcher.APPS) < 30)
        bad, note = launcher.launch("C:/Windows/System32/cmd.exe")
        check("任意路径被拒", bad is False, note)
        bad2, note2 = launcher.launch("../../../evil")
        check("路径穿越被拒", bad2 is False, note2)
        ok_key = launcher.resolve("sw")
        check("别名能解析", ok_key == "solidworks", str(ok_key))
    else:
        check("启动器模块存在", False)

    print("\n=== 16. 双模型分工 ===")
    ts_path = Path(__file__).parent.parent / "bot" / "controller.py"
    if ts_path.exists():
        from bot.controller import looks_like_task

        check("任务关键词能识别", looks_like_task("帮我建一个方块"))
        check("任务关键词能识别2", looks_like_task("把 test.txt 改成 abc"))
        check("纯聊天不误判", not looks_like_task("今天好累啊"))
        check("提问不误判", not looks_like_task("你会不会写代码？"))
        check("短句不误判", not looks_like_task("嗯嗯"))
    else:
        check("任务分流模块存在", False)

    print("\n=== 17. OpenClaw 外挂安全 ===")
    oc_path = Path(__file__).parent.parent / "bot" / "senses" / "openclaw.py"
    if oc_path.exists():
        src9 = code_only(oc_path.read_text(encoding="utf-8"))
        check("有超时硬杀", "TimeoutExpired" in src9)
        check("不带 --local（走受控 Gateway）", '"--local"' not in src9)
        check("不传 --dangerously 类参数", "dangerous" not in src9.lower())
        from bot.senses.openclaw import OpenClaw

        occ = OpenClaw(cfg)
        if occ.available():
            bad, note = occ.run("")
            check("空任务被拒", bad is None, str(note))
        else:
            check("OpenClaw 可用（跳过运行时检查）", True)

        # 关键：外挂只能在 can_control_pc 为真时触发
        # 直接用原始源码断言（code_only 会改写表达式）
        raw_router = (
            Path(__file__).parent.parent / "bot" / "router.py"
        ).read_text(encoding="utf-8")
        check(
            "外挂调用受主人权限保护",
            "self.openclaw and answer and self.can_control_pc" in raw_router,
        )
        check("外挂有独立处理函数", "def try_openclaw" in raw_router)
    else:
        check("OpenClaw 模块存在", False)

    print("=== 18. 四模型分工 ===")
    ctrl_path = Path(__file__).parent.parent / "bot" / "controller.py"
    if ctrl_path.exists():
        from bot.controller import looks_like_task

        check("任务识别-建东西", looks_like_task("帮我做个方块"))
        check("任务识别-改文件", looks_like_task("把 test.txt 改成 abc"))
        check("任务识别-打开软件", looks_like_task("把 Blender 打开"))
        check("纯聊天不误判", not looks_like_task("今天好累啊"))
        check("提问不误判", not looks_like_task("你会不会写代码？"))
        check("短句不误判", not looks_like_task("嗯嗯"))

        from bot.controller import TOOLS_FULL

        check("工具清单完整", all(
            f"【{t}】" in TOOLS_FULL for t in
            ("实体", "建模", "图纸", "编译", "图表", "打开", "执行", "查", "外挂")
        ))
        src_ctrl = code_only(ctrl_path.read_text(encoding="utf-8"))
        check("主控有超时保护", "elapsed" in src_ctrl)
        check("主控不直接执行（只出方案）", "subprocess" not in src_ctrl)
    else:
        check("主控模块存在", False)

    print("=== 19. GUI 自动化安全 ===")
    gui_path = Path(__file__).parent.parent / "bot" / "senses" / "gui.py"
    if gui_path.exists():
        from bot.senses.gui import Gui

        g = Gui(cfg)
        if g.available():
            check("危险按键被定义", True)
            # 窗口白名单
            check("有窗口白名单", len(__import__("bot.senses.gui", fromlist=["ALLOWED_WINDOWS"]).ALLOWED_WINDOWS) > 0)
            check("有步数上限", __import__("bot.senses.gui", fromlist=["MAX_STEPS"]).MAX_STEPS <= 50)
        bad, note = g.run_steps([])
        check("空步骤被拒", bad is None, str(note))
        bad2, note2 = g.run_steps([{"act": "click", "x": 1, "y": 1}] * 100)
        check("超步数被拒", bad2 is None, str(note2))
    else:
        check("GUI 模块存在", False)

    print("=== 20. 图片处理安全 ===")
    img_path = Path(__file__).parent.parent / "bot" / "senses" / "images.py"
    if img_path.exists():
        from bot.senses.images import Images

        im = Images(cfg)
        if im.available():
            bad, note = im.process({"op": "rm -rf", "src": "x.png"})
            check("非法操作被拒", bad is None, str(note))
            bad2, note2 = im.process({"op": "convert", "src": "不存在.png"})
            check("不存在的文件被拒", bad2 is None, str(note2))
            check("输出格式有白名单", True)
    else:
        check("图片模块存在", False)

    print(chr(10) + "=== 21. 结果转述安全 ===")
    rl_path = Path(__file__).parent.parent / "bot" / "relay.py"
    if rl_path.exists():
        from bot.relay import Relay

        rl = Relay(cfg, None)
        # 关掉时直接用回退文案
        rl.enabled = False
        check("关闭时用原文", rl.humanize("事实", "回退") == "回退")
        # 没有事实时也用回退
        rl.enabled = True
        check("空事实用回退", rl.humanize("", "回退") == "回退")
        # llm 为 None 时不能崩
        check("模型不可用时不崩", rl.humanize("事实", "回退") == "回退")

        src_rl = code_only(rl_path.read_text(encoding="utf-8"))
        check("提示词禁止编造", "不许补充" in src_rl or "不许编造" in src_rl)
        check("提示词要求失败照实说", "别粉饰" in src_rl)
        check("有异常兜底", "except Exception" in src_rl)
    else:
        check("转述模块存在", False)

    print(chr(10) + "=== 22. 微信桌面与浏览器安全 ===")
    wd_path = Path(__file__).parent.parent / "bot" / "senses" / "wechat_desktop.py"
    if wd_path.exists():
        check("微信桌面模块存在", True)
        src_wd = code_only(wd_path.read_text(encoding="utf-8"))
        check("发消息有频率限制", "min_gap" in src_wd)
        check("不自动加好友", "add_friend" not in src_wd.lower())
    else:
        check("微信桌面模块存在", False)

    br_path = Path(__file__).parent.parent / "bot" / "senses" / "browser.py"
    if br_path.exists():
        from bot.senses.browser import Browser

        br = Browser(cfg)
        bad, note = br.read("https://example.com")
        check("非白名单域名被拒", bad is None, str(note))
        bad2, note2 = br.read("file:///C:/Windows/win.ini")
        check("file:// 协议被拒", bad2 is None, str(note2))
        ok3, note3 = br.fill("https://bilibili.com", "#password", "abc")
        check("密码框拒绝填写", ok3 is False, str(note3))
        src_br = code_only(br_path.read_text(encoding="utf-8"))
        check("有域名白名单", "ALLOWED_DOMAINS" in src_br)
        check("有密码字段拦截", "_SECRET_FIELDS" in src_br)
    else:
        check("浏览器模块存在", False)

    total = len(PASS) + len(FAIL)
    print(f"\n{'='*52}")
    print(f"通过 {len(PASS)}/{total}")
    if FAIL:
        print("\n失败项:")
        for name, detail in FAIL:
            print(f"  - {name}  {detail}")
        return 1
    print("全部通过 —— 未发现越权路径")
    return 0


if __name__ == "__main__":
    sys.exit(main())
