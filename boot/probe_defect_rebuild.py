"""端到端：用户报"屋顶歪了" → 机器人真的改 → 真的渲出一张新图。

## 为什么需要
这一轮所有改动都在几何纠偏层，验证方式全是"结构合法 + 看渲染图"。
但用户最初报的问题是**对话里报缺陷、机器人承诺改却不改**。
这条链路（Router.handle → 主控 → blender → 渲染 → 回话）一次都没跑过。

## 测什么
1. 第一句"建一座两层小楼"要有回应，且真出图
2. 第二句"屋顶怎么是歪的"要**触发重建**（新的 job），不能只回一句话
3. 第二条回应里不能出现原始 JSON / 标记
4. 两张图是**不同的文件**

用法：
    python boot/probe_defect_rebuild.py
"""

import re
import sys
import threading
import time
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.config import load_config       # noqa: E402
from bot.main import build               # noqa: E402

SENDER = "OWNER_OPENID"   # 父亲账号，过白名单


def pump(router, seconds=180, until=None):
    """把轮询线程跑起来，直到 until() 为真或超时。"""
    t0 = time.time()
    deadline = t0 + seconds
    while time.time() < deadline:
        try:
            router.poll_tasks()
        except Exception as exc:  # noqa: BLE001
            print(f"  poll_tasks 异常：{type(exc).__name__}: {exc}"[:200])
        try:
            router.poll_blender()
        except Exception as exc:  # noqa: BLE001
            print(f"  poll_blender 异常：{type(exc).__name__}: {exc}"[:200])
        if until and until():
            return True
        time.sleep(2.0)
    return False


def renders():
    base = Path(r"E:\YZP\YZP_work\PCQUICK\output\_临时\Blender")
    return sorted(base.rglob("render_*.png"), key=lambda p: p.stat().st_mtime)


def send(router, text):
    msg = {
        "session_key": "probe_defect_rebuild",
        "chat_name": "探针",
        "is_group": False,
        "sender_id": SENDER,
        "sender_name": "探针",
        "text": text,
        "mentioned": True,
    }
    t0 = time.time()
    out = router.handle(msg)
    return (out or ""), time.time() - t0


def bad(out):
    """回应里有没有泄露原始 JSON / 标记。"""
    problems = []
    if re.search(r'"[a-z_]+"\s*:', out):
        problems.append("含 JSON 键值")
    if re.search(r"[【\[]\s*(建模|实体)[】\]]", out):
        problems.append("含工具标记")
    return problems


def main():
    cfg = load_config()
    _llm, _mem, router, _keeper = build(cfg)
    # 不碰用户账号：这两个模块会真的去点微信/QQ
    router.wxdesk = None
    router.qqdesk = None

    print("=" * 60)
    print("步骤 1：建一座两层小楼")
    before = set(p for p in renders())
    out1, dt1 = send(router, "用blender建一座两层小楼，带阳台")
    print(f"  回应（{dt1:.0f}s）：{out1[:160]!r}")
    p1 = bad(out1)
    if p1:
        print(f"  ❌ 回应泄露：{p1}")
    if not out1:
        print("  ❌ 没有任何回应")
        return 1

    ok = pump(router, 300, until=lambda: set(renders()) - before)
    new1 = set(renders()) - before
    print(f"  新图 {len(new1)} 张：{sorted(p.name for p in new1)}")
    if not new1:
        print("  ❌ 没有渲出新图")
        return 1

    print()
    print("=" * 60)
    print("步骤 2：用户报「这个房子的屋顶怎么是歪的」")
    before2 = set(renders())
    jobs_before = len(getattr(router.engine.tasker, "jobs", {}) or {})
    out2, dt2 = send(router, "这个房子的屋顶怎么是歪的")
    jobs_after = len(getattr(router.engine.tasker, "jobs", {}) or {})
    print(f"  回应（{dt2:.0f}s）：{out2[:200]!r}")
    print(f"  controller.jobs：{jobs_before} → {jobs_after}")

    p2 = bad(out2)
    if p2:
        print(f"  ❌ 回应泄露：{p2}")

    # 关键判据：必须真的开始重建
    rebuilt = jobs_after > jobs_before
    print(f"  {'✅' if rebuilt else '❌'} 触发了重建：{rebuilt}")

    if rebuilt:
        ok2 = pump(router, 420, until=lambda: set(renders()) - before2)
        new2 = set(renders()) - before2
        print(f"  {'✅' if new2 else '❌'} 新图 {len(new2)} 张："
              f"{sorted(p.name for p in new2)}")
        if new2:
            for p in sorted(new2):
                print(f"      {p}")
    else:
        new2 = set()

    print()
    print("=" * 60)
    passed = bool(out1) and bool(new1) and rebuilt and bool(new2) and not p1 and not p2
    print("✅ 端到端通过" if passed else "❌ 端到端失败")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
