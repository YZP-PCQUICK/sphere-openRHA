"""验证：能从一个真实的 Claude 会话文件里取出对话正文。"""

import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.senses import claude_sessions  # noqa: E402

PROJ = "E--YZP-YZP-work-PCQUICK-project"


def main():
    bad = 0
    ses = claude_sessions.list_sessions(PROJ)
    print("找到 %d 个会话" % len(ses))
    for s in ses[:5]:
        size = s["size"] / 1024 / 1024
        print("  %s  %5.1fMB  %s  %s" % (s["mtime"], size, s["id"][:8],
                                         (s["title"] or "(无标题)")[:40]))
    if not ses:
        return 1

    # 挑一个中等大小的，81MB 那个太慢
    target = next((s for s in ses if 1e6 < s["size"] < 3e7), ses[0])
    print("\n=== 读取 %s（%.1fMB）===" % (target["id"][:8],
                                          target["size"] / 1024 / 1024))
    rows = claude_sessions.session_turns(target["path"], limit=200)
    print("取出 %d 轮对话" % len(rows))
    users = [r for r in rows if r["role"] == "user"]
    bots = [r for r in rows if r["role"] == "assistant"]
    print("  用户 %d 条 / Claude %d 条" % (len(users), len(bots)))
    if not users or not bots:
        print("FAIL: 缺一种角色")
        bad += 1

    print("\n--- 前两轮 ---")
    print(claude_sessions.render_turns(rows[:4])[:800])

    print("\n--- 最后两条 Claude 回复 ---")
    for r in bots[-2:]:
        print("[%s] %s" % (r["at"], r["text"][:200].replace("\n", " ")))

    # 检查没有把 thinking / tool_use 混进来
    joined = "\n".join(r["text"] for r in rows)
    for leak in ("tool_use", "signature", "file-history-snapshot", '"type":'):
        if leak in joined:
            print("FAIL: 泄漏了 %r" % leak)
            bad += 1

    print("\n失败 %d 项" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
