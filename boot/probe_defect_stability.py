"""连跑多次"报缺陷→重建"，统计成功率。

用户原话："这问题好几次了，能不能彻底杜绝"。
单次通过不算数——主控模型不稳定，必须压出成功率。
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

from bot.config import load_config       # noqa: E402
from bot.main import build               # noqa: E402

SENDER = "OWNER_OPENID"
N = int(sys.argv[1]) if len(sys.argv) > 1 else 3

DEFECTS = [
    "这个房子的屋顶怎么是歪的",
    "屋顶是歪的，重新做一版",
    "刚才那个房子屋顶不行，改一下",
]


def pump(router, seconds, until):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            router.poll_tasks()
        except Exception:  # noqa: BLE001
            pass
        try:
            router.poll_blender()
        except Exception:  # noqa: BLE001
            pass
        if until():
            return True
        time.sleep(2.0)
    return False


def renders():
    base = Path(r"E:\YZP\YZP_work\PCQUICK\output\_临时\Blender")
    return set(base.rglob("render_*.png"))


def main():
    cfg = load_config()
    _llm, _mem, router, _k = build(cfg)
    router.wxdesk = None
    router.qqdesk = None
    eng = router.engine

    ok = 0
    for i in range(N):
        print(f"\n{'='*58}\n第 {i+1} 轮")
        msg = dict(session_key=f"probe_stab_{i}", chat_name="探针",
                   is_group=False, sender_id=SENDER, sender_name="探针",
                   text="用blender建一座两层小楼，带阳台", mentioned=True)
        r = router.handle(msg)
        print("  建：", repr(r)[:90])
        before = renders()
        if not pump(router, 300, lambda: renders() - before):
            print("  ❌ 首图没出")
            continue
        print("  ✅ 首图", sorted(p.name for p in renders() - before))

        before2 = renders()
        jb = len(eng.tasker.jobs)
        d = DEFECTS[i % len(DEFECTS)]
        r2 = router.handle({**msg, "text": d})
        ja = len(eng.tasker.jobs)
        print(f"  报缺陷「{d}」→ {repr(r2)[:80]}")
        # **判据只看"新图出没出"，不看 jobs 计数。**
        # 引擎有一条"强制重建"兜底路径，它直接调 blender.create，
        # 不经过 tasker.jobs —— 用 jobs 判会把成功误判成失败。
        got = pump(router, 420, lambda: renders() - before2)
        if got:
            ok += 1
            print(f"  ✅ 重建成功 {sorted(p.name for p in renders() - before2)}"
                  f"（jobs {jb}→{ja}）")
        else:
            print(f"  ❌ 没重建（jobs {jb}→{ja}）")

    print(f"\n{'='*58}\n成功率 {ok}/{N}")
    return 0 if ok == N else 1


if __name__ == "__main__":
    sys.exit(main())
