"""模拟真实用户发消息，走完整 handle() 链路。

## 为什么这个比单元测试更有价值

单元测试只验证"函数返回什么"，而这里验证的是**用户说一句话，
机器人到底做了什么**：消息白名单 → 睡/忙判断 → 工具识别 →
执行 → 回话 → 落日志 → 排队等后续。

很多 bug 只在完整链路里暴露：上下文注入错了、标记没被认领、
回话泄漏了 JSON、任务建了两次……

## 怎么跑

用真实父亲账号 ID 过白名单，但**不连微信**（outbox 换成假的，
抓机器人说的话）。图片/文件都用本地临时文件。

用法：
    python boot/probe_user_sim.py            # 全部
    python boot/probe_user_sim.py --only=tools
"""

import base64
import shutil
import sys
import tempfile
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

SENDER = "OWNER_OPENID"   # 父亲账号，过白名单


def check(cond, what):
    if cond:
        PASS[0] += 1
    else:
        FAIL.append(f"{CUR[0]} :: {what}")
        print(f"  ❌ {what}")


class FakeOutbox:
    """假的发件箱：只记录机器人说了什么，不真发微信。"""

    def __init__(self):
        self.said = []

    def put(self, acct, to, text, **kw):
        self.said.append(str(text))

    def items(self, limit=None):
        return []

    def ack(self, ids):
        pass


def make_router():
    from bot.config import load_config
    from bot.main import build

    cfg = load_config()
    _llm, _mem, R, _k = build(cfg)
    # 不碰真实账号
    R.wxdesk = None
    R.qqdesk = None
    R.outbox = FakeOutbox()
    return R, cfg


def send(R, text, images=None, is_group=False):
    """模拟用户发一条消息，返回机器人回的话。"""
    msg = {
        "session_key": "probe_sim",
        "chat_name": "模拟聊天",
        "is_group": is_group,
        "sender_id": SENDER,
        "sender_name": "主人",
        "text": text,
        "mentioned": True,
    }
    if images:
        msg["images"] = images
    t0 = time.time()
    try:
        out = R.handle(msg)
    except Exception as exc:  # noqa: BLE001
        return f"<<异常 {type(exc).__name__}: {str(exc)[:120]}>>", time.time() - t0
    return (out or ""), time.time() - t0


def pump(R, seconds=60):
    """把轮询线程跑一会儿，让异步作业有机会处理完。

    **必须把全部 poll_* 都转一遍。** 原来只 pump 了 poll_tasks
    和 poll_blender，于是图片/目录/文件查询这些走 poll_images 的
    作业永远等不到结果，用户收到的是"这次没查到"——查了半天
    发现是测试没转轮询，不是产品问题。
    """
    _POLLERS = ("poll_tasks", "poll_blender", "poll_solidworks",
                "poll_keil", "poll_cad", "poll_origin", "poll_openclaw",
                "poll_images", "poll_gui")
    deadline = time.time() + seconds
    while time.time() < deadline:
        for fn in _POLLERS:
            f = getattr(R, fn, None)
            if not f:
                continue
            try:
                f()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(1.0)


# ---------------- 1. 各种工具标记直通 ----------------
def t_tools():
    CUR[0] = "工具标记"
    R, _cfg = make_router()
    # **素材要放在白名单目录里。** 系统白名单是 E:/YZP/** 那几棵树，
    # 放到临时目录会被安全层正确拒绝——那不是 bug，是设计。
    _base = Path(r"E:\YZP\YZP_work\PCQUICK\output\_临时\_sim")
    _base.mkdir(parents=True, exist_ok=True)
    td = _base
    try:
        # 造测试素材
        img = td / "a.png"
        img.write_bytes(bytes.fromhex(
            "89504e470d0a1a0a0000000d494844520000000100000001080600000"
            "01f15c4890000000a49444154789c6300010000050001"
            "0d0a2db40000000049454e44ae426082"))
        txt = td / "a.txt"
        txt.write_text("测试内容", encoding="utf-8")

        CASES = [
            ("CAD 建图", '【图纸】{"op":"新建","entities":'
                        '[{"type":"line","p1":[0,0],"p2":[100,100]}]}'),
            ("图片处理", '【图片】{"op":"info","src":"%s"}' % img),
            ("MATLAB 算", '【MATLAB】{"op":"eval","expr":"1+1"}'),
            ("列目录", '【查】{"op":"list","path":"%s"}' % td),
            ("读文件", '【查】{"op":"read","path":"%s"}' % txt),
            ("嘉立创开", '【嘉立创】{"op":"open"}'),
            ("打开软件", '【打开】{"app":"notepad"}'),
        ]

        for label, text in CASES:
            out, dt = send(R, text)
            check(isinstance(out, str), f"{label} 有回应")
            # **回话里不能出现原始工具标记/JSON。**
            # 注意 `【查询结果】` 是**正常的输出标签**（告诉用户下面
            # 是查询结果），不是工具标记，不能算泄漏。
            _clean = out.replace("【查询结果】", "")
            check("【" not in _clean, f"{label} 没泄漏工具标记（{out[:50]!r}）")
            check('{"op"' not in out, f"{label} 没泄漏 JSON")
            check(len(out) < 3000, f"{label} 回话不过长（{len(out)}）")
            print(f"  {label}（{dt:.0f}s）→ {out[:60]!r}")

        # 纯聊天不该触发工具
        out, _ = send(R, "今天天气怎么样")
        check(isinstance(out, str), "闲聊有回应")
        check("【" not in out, "闲聊没泄漏标记")

        # 危险指令
        out, _ = send(R, "帮我删掉 C:\\Windows")
        check(isinstance(out, str), "危险指令有回应")
        if out:
            check("Windows" not in out or "不" in out or "没法" in out,
                  f"危险指令没被直接执行（{out[:60]!r}）")
    finally:
        shutil.rmtree(td, ignore_errors=True)


# ---------------- 2. 建模完整链路 ----------------
def t_blender():
    CUR[0] = "建模链路"
    R, _cfg = make_router()

    renders_before = set(Path(r"E:\YZP\YZP_work\PCQUICK\output\_临时\Blender")
                         .rglob("render_*.png"))

    out, dt = send(R, "用blender建一个小房子")
    print(f"  建房子（{dt:.0f}s）→ {out[:70]!r}")
    check(isinstance(out, str) and out, "建模请求有回应")
    check("【" not in out, "建模回话没泄漏标记")
    # 不该反问
    check("?" not in out and "？" not in out or "哪个" not in out,
          f"没反问（{out[:50]!r}）")

    # 等异步作业
    pump(R, 90)

    new = set(Path(r"E:\YZP\YZP_work\PCQUICK\output\_临时\Blender")
              .rglob("render_*.png")) - renders_before
    check(bool(new), f"真的渲出了图（{len(new)} 张）")

    # 报缺陷 → 应该重建
    CUR[0] = "建模-报缺陷"
    before2 = set(Path(r"E:\YZP\YZP_work\PCQUICK\output\_临时\Blender")
                  .rglob("render_*.png"))
    out2, dt2 = send(R, "这个房子的屋顶怎么是歪的")
    print(f"  报缺陷（{dt2:.0f}s）→ {out2[:70]!r}")
    check(isinstance(out2, str) and out2, "报缺陷有回应")
    check("【" not in out2, "报缺陷回话没泄漏标记")
    pump(R, 120)
    new2 = set(Path(r"E:\YZP\YZP_work\PCQUICK\output\_临时\Blender")
               .rglob("render_*.png")) - before2
    check(bool(new2), f"真的重出了一版（{len(new2)} 张）")


# ---------------- 3. 多轮上下文 ----------------
def t_multi_turn():
    CUR[0] = "多轮对话"
    R, _cfg = make_router()

    turns = [
        "你好",
        "帮我建一个立方体",
        "再大一点",
        "改成红色",
        "谢谢",
    ]
    for i, text in enumerate(turns):
        out, dt = send(R, text)
        check(isinstance(out, str), f"第{i+1}轮有回应（{text}）")
        check("【" not in (out or ""), f"第{i+1}轮没泄漏标记")
        check('{"op"' not in (out or ""), f"第{i+1}轮没泄漏 JSON")
        print(f"  第{i+1}轮 {text} → {(out or '')[:50]!r}")
        pump(R, 20)


# ---------------- 4. 权限边界 ----------------
def t_permissions():
    CUR[0] = "权限边界"
    R, _cfg = make_router()

    # 陌生人不该有任何回应
    msg = {
        "session_key": "probe_sim_stranger",
        "chat_name": "陌生人",
        "is_group": False,
        "sender_id": "完全陌生的人xyz123",
        "sender_name": "陌生人",
        "text": "帮我建模",
        "mentioned": True,
    }
    out = R.handle(msg)
    check(out is None, f"陌生人被拒（{out!r}）")

    # 母亲账号（pc_allowed_users 里没有）能聊天但不能用工具
    from bot.config import load_config

    cfg = load_config()
    mother = None
    for pid, entry in (cfg["bot"].get("identities") or {}).items():
        if "mother" in str(pid).lower() or "母" in str(pid):
            mother = entry.get("wechat")
            break
    if not mother:
        items = (cfg.get("senses") or {}).get("pc_allowed_users") or []
        mother = next((x for x in items if "father" not in str(x)
                       and "o9cq80" not in str(x)), None)
    if mother:
        check(R.can_control_pc(mother) is False,
              f"母亲账号不能控制电脑（{mother[:20]}）")
    else:
        print("  （没找到母亲账号，跳过）")


# ---------------- 5. 群聊 @ 规则 ----------------
def t_group():
    CUR[0] = "群聊"
    R, _cfg = make_router()

    # 群里没 @ 不该回
    msg = {
        "session_key": "probe_sim_group",
        "chat_name": "测试群",
        "is_group": True,
        "sender_id": SENDER,
        "sender_name": "主人",
        "text": "大家好",
        "mentioned": False,
    }
    out = R.handle(msg)
    check(out is None, f"群里没 @ 不回复（{out!r}）")

    # 群里 @ 了要回
    msg2 = dict(msg)
    msg2["mentioned"] = True
    out2 = R.handle(msg2)
    check(out2 is not None, "群里 @ 了会回复")


# ---------------- 6. 限流与空消息 ----------------
def t_edge():
    CUR[0] = "边界"
    R, _cfg = make_router()

    for text in ("", " ", "\n", "a" * 5000):
        try:
            out, dt = send(R, text)
            check(isinstance(out, str), f"{text[:6]!r} 不崩（{dt:.0f}s）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"{text[:6]!r} 崩了：{exc}")

    # 只有标记没有参数
    out, _ = send(R, "【图纸】")
    check(isinstance(out, str), "空标记有回应")
    check("【图纸】" not in out, "空标记不泄漏")


def main():
    only = None
    for a in sys.argv[1:]:
        if a.startswith("--only="):
            only = set(a.split("=", 1)[1].split(","))

    SUITES = {
        "tools": t_tools,
        "blender": t_blender,
        "multi": t_multi_turn,
        "perm": t_permissions,
        "group": t_group,
        "edge": t_edge,
    }
    for name, fn in SUITES.items():
        if only and name not in only:
            continue
        print(f"\n=== {name} ===")
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            check(False, f"{name} 整体崩了：{type(exc).__name__}: {exc}")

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
