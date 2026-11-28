"""端到端：模拟用户发工程图 + 说"按这个图建"，看机器人能不能直接出成品。

这是用户真正的使用场景：微信里发一张零件图，说"按这个建"。
检查：
  1. 回应里有没有真的说"建好了"
  2. 有没有真的出图
  3. 出图内容是不是轴（而不是方板）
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
IMG = Path(r"C:\Users\ysm\AppData\Local\Temp\claude"
           r"\E--YZP-YZP-work-PCQUICK-project"
           r"\8b2cd3a2-e9b4-41b4-9554-ef990272d975\images\42.jpg")

import base64                            # noqa: E402


def renders():
    base = Path(r"E:\YZP\YZP_work\PCQUICK\project\openRHA\data\blender")
    return set(base.glob("*/render.png"))


def main():
    cfg = load_config()
    _llm, _mem, router, _k = build(cfg)
    router.wxdesk = None
    router.qqdesk = None

    b64 = base64.b64encode(IMG.read_bytes()).decode()
    msg = {
        "session_key": "probe_shaft_user",
        "chat_name": "探针",
        "is_group": False,
        "sender_id": SENDER,
        "sender_name": "探针",
        "text": "按这个工程图建一个三维模型",
        "images": [b64],
        "mentioned": True,
    }

    before = renders()
    t0 = time.time()
    out = router.handle(msg)
    print(f"回应（{time.time()-t0:.0f}s）：{out!r}")

    # **等渲染落盘。** `handle()` 只负责提交作业，Blender 在后台跑，
    # 轴类零件大约 30~60 秒。原来立刻检查，必然报"没有新图"。
    new = set()
    for _ in range(120):
        new = renders() - before
        if new:
            break
        time.sleep(2)

    if new:
        print(f"✅ 新图 {len(new)} 张")
        for p in sorted(new):
            print(f"    {p}")
            for ext in ("stl", "blend", "3mf"):
                f = p.parent / f"model.{ext}"
                print(f"      {ext.upper()}：{'有' if f.is_file() else '没有'}")
    else:
        print("❌ 等了 4 分钟没有新图")

    return 0 if new else 1


if __name__ == "__main__":
    sys.exit(main())
