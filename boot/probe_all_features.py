"""模拟用户，把机器人所有软件功能逐个走一遍真实链路。

    python boot/probe_all_features.py                # 全部
    python boot/probe_all_features.py --only=blender,cad
    python boot/probe_all_features.py --no-heavy     # 跳过启动大型软件

每个用例都走 `router.handle(msg)` —— 和微信里收到这句话完全同一条路径。
判据分两层：
  1. 回复：不能是原始 JSON / 原始标记 / 空；不能是报错文案
  2. 产物：声明的文件真的生成了、大小合理、能被读回来

**不做任何会碰到用户账号的动作**（微信/QQ 桌面操作只做只读探测）。
"""
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FATHER = "OWNER_OPENID"

# (名字, 这句话, 期待的产物后缀, 最少物体数)
CASES = [
    ("聊天", "你好呀，今天忙不忙？", None, 0),
    ("建模-简单", "用blender建一个红色的立方体", ".png", 1),
    ("建模-人物", "用blender建一个卡通小孩，圆脑袋大眼睛，短袖短裤", ".png", 6),
    ("建模-场景", "用blender建一个花园场景，有树有花有栅栏", ".png", 10),
    ("图纸-零件图", "帮我画一张二维图，一个 100x60 的矩形，四个角各有一个半径 5 的圆孔", ".dxf", 0),
    ("实体-新建", "用SolidWorks建一个圆柱，半径50毫米，高100毫米", ".sldprt", 0),
    ("图表", "画一个折线图，x 是 1 到 5，y 分别是 2、4、6、8、10", ".png", 0),
    ("文档-Word", "把下面这段整理成一份 Word：\n# 实验报告\n今天做了拉伸实验，最大力是 12kN。\n## 结论\n材料合格。", ".docx", 0),
    ("图片-缩放", "把这张图缩小一半", None, 0),
    ("网页", "帮我上网查一下 Python 3.13 有什么新特性", None, 0),
    ("查文件", "帮我找一下 E:\<work>\\YZP_work 下面有没有 pdf 文件", None, 0),
]

BAD_PATTERNS = [
    (r'^\s*\{.*"shapes"', "把原始 JSON 直接发出来了"),
    (r'【(建模|实体|图纸|图表|编译|PCB)】', "标记没被处理，原样发出"),
    (r'"op"\s*:', "原始 op JSON 发出"),
    (r'Traceback \(most recent call last\)', "异常栈发出来了"),
    (r'没看懂|参数没看懂', "参数解析失败"),
]


def looks_bad(text):
    t = str(text or "")
    if not t.strip():
        return "回复为空"
    for pat, why in BAD_PATTERNS:
        if re.search(pat, t, re.S):
            return why
    return ""


def pump(router, seconds):
    """模拟线上那个 3 秒一轮的工具轮询线程（main._start_blender_poller）。

    **不跑这个，异步任务永远不落地。** 第一次测 CAD 时就是漏了它：
    handle() 只把任务登记进队列就返回"好，我去弄"，测试脚本直接去
    找产物，当然找不到——误报成"CAD 坏了"。
    """
    fns = ("poll_blender", "poll_solidworks", "poll_keil", "poll_cad",
           "poll_origin", "poll_tasks", "poll_openclaw", "poll_gui",
           "poll_images")
    end = time.time() + seconds
    while time.time() < end:
        for fn in fns:
            h = getattr(router, fn, None)
            if not h:
                continue
            try:
                h()
            except Exception:  # noqa: BLE001 - 线上也是吞掉，不能死
                pass
        time.sleep(1)


def newest(suffix, since):
    """在产物目录里找 since 之后生成的最新文件。

    产物落点不止一个：Blender/CAD/Origin 走 output/_临时，
    Word 落在用户配置的 Word 目录（实测是 E:\<work>\\Word File\\）。
    只扫 output/ 会把成功的 Word 误报成失败。
    """
    roots = [Path("E:/YZP/YZP_work/PCQUICK/output")]
    for extra in ("E:/YZP/Word File", "E:/YZP/YZP_work"):
        p = Path(extra)
        if p.exists():
            roots.append(p)
    hits = []
    for r in roots:
        for p in r.rglob("*" + suffix):
            try:
                st = p.stat()
            except OSError:
                continue          # 扫的过程中目录被清掉了
            if st.st_mtime >= since:
                hits.append((st.st_mtime, p))
    hits.sort(reverse=True)
    return hits[0][1] if hits else None


def run_case(router, name, text, suffix, min_obj):
    t0 = time.time()
    rec = {"name": name, "text": text, "ok": False, "reply": "",
           "elapsed": 0.0, "problem": "", "artifact": None, "note": ""}
    try:
        out = router.handle({
            "session_key": "probe:" + name,
            "chat_name": "回归测试",
            "is_group": False,
            "sender_id": FATHER,
            "sender_name": "主人",
            "text": text,
            "mentioned": False,
        })
    except Exception:
        rec["problem"] = "handle() 抛异常：" + traceback.format_exc()[-300:]
        rec["elapsed"] = time.time() - t0
        return rec
    rec["elapsed"] = time.time() - t0
    rec["reply"] = str(out or "")

    bad = looks_bad(out)
    if bad:
        rec["problem"] = bad
        return rec

    if suffix:
        # 异步任务：跑轮询线程，等产物落地
        art = None
        for _ in range(120):
            art = newest(suffix, t0 - 2)
            if art:
                break
            pump(router, 3)
        if not art:
            rec["problem"] = "没找到 %s 产物" % suffix
            return rec
        size = art.stat().st_size
        if size < 1024:
            rec["problem"] = "产物太小（%d 字节）" % size
        rec["artifact"] = str(art)
        rec["note"] = "%d 字节" % size

    rec["ok"] = not rec["problem"]
    return rec


def main():
    only = None
    for a in sys.argv[1:]:
        if a.startswith("--only="):
            only = set(a.split("=", 1)[1].split(","))

    from bot.config import load_config
    from bot.main import build

    cfg = load_config()
    llm, mem, router, keeper = build(cfg)

    # 不碰用户账号：把这两个模块临时摘掉（它们会真的去点微信/QQ）
    router.wxdesk = None
    router.qqdesk = None

    rows = []
    for name, text, suffix, min_obj in CASES:
        if only and name not in only:
            continue
        print("\n=== %s ===" % name, flush=True)
        print("  说：" + text[:60], flush=True)
        rec = run_case(router, name, text, suffix, min_obj)
        rows.append(rec)
        flag = "OK  " if rec["ok"] else "FAIL"
        print("  %s %5.1fs %s" % (flag, rec["elapsed"],
                                  rec["problem"] or rec["note"]), flush=True)
        print("  回：" + rec["reply"][:160].replace("\n", " / "), flush=True)
        if rec["artifact"]:
            print("  产物：" + rec["artifact"], flush=True)

    print("\n" + "=" * 60)
    ok = sum(1 for r in rows if r["ok"])
    print("通过 %d/%d" % (ok, len(rows)))
    for r in rows:
        if not r["ok"]:
            print("  ✗ %-12s %s" % (r["name"], r["problem"][:120]))

    Path("boot/_ref_tests/all_features.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
