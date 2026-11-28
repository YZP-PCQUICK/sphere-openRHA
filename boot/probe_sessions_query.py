"""端到端验证：【查】op=sessions 能列出会话、读会话正文。"""

import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.config import load_config  # noqa: E402
from bot.engine import ChatEngine  # noqa: E402


class Fake:
    pass


def build_engine():
    """只为了测 try_file_query，绕开完整初始化。"""
    cfg = load_config()
    eng = ChatEngine.__new__(ChatEngine)
    eng.cfg = cfg
    eng.file_roots = [Path.home()]
    return eng


def main():
    eng = build_engine()
    bad = 0

    print("=== 1) 列出会话 ===")
    spec = json.dumps({"op": "sessions", "limit": 5})
    out, hit = eng.try_file_query("好，我查一下。\n【查】" + spec)
    print(out[:600])
    if not hit or "最近的会话" not in out:
        print("FAIL: 没列出会话")
        bad += 1

    print("\n=== 2) 读某个会话的 Claude 回复 ===")
    spec = json.dumps({"op": "sessions", "id": "8b534cdd",
                       "who": "assistant", "limit": 6})
    out, hit = eng.try_file_query("【查】" + spec)
    print(out[:900])
    if not hit or "Claude：" not in out:
        print("FAIL: 没读出 Claude 回复")
        bad += 1
    for leak in ("tool_use", '"type":', "signature", "FullName"):
        if leak in out:
            print("FAIL: 泄漏 %r" % leak)
            bad += 1

    print("\n失败 %d 项" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
