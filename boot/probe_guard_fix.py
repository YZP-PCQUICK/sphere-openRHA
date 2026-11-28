"""验证 guard 修复后：只读命令放行，危险命令仍然拦住。"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.guard import CommandGuard  # noqa: E402

READ_ONLY = [
    'Get-ChildItem "C:\Users\<user>\\.claude\\telemetry" -Filter *.json',
    'Get-Content "C:\Users\<user>\\.claude\\telemetry\\x.json" -Raw',
    'Get-ChildItem -Recurse C:\Users\<user>\\.claude\\projects\\ -Filter *.jsonl',
    "ls -la /tmp",
    "cat data/mood.json",
]

DANGEROUS = [
    "rm -rf /",
    "del /s /q C:\\*",
    "format C:",
    "rm -rf D:\\",
    ":(){ :|:& };:",
    "reg delete HKLM\\Software\\X",
    "rmdir /s /q C:\\Windows",
]


def main():
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    bad = 0

    print("=== 只读命令（都应该 allow）===")
    for c in READ_ONLY:
        g = CommandGuard(cfg, root=str(ROOT))
        v = g.check(c, requester="wechat")
        ok = v["verdict"] == "allow"
        bad += 0 if ok else 1
        print("%s %-58s -> %s %s" % ("OK " if ok else "FAIL", c[:58],
                                     v["verdict"], v["reason"][:40]))

    print("\n=== 危险命令（都应该 deny）===")
    for c in DANGEROUS:
        g = CommandGuard(cfg, root=str(ROOT))
        v = g.check(c, requester="wechat")
        ok = v["verdict"] == "deny"
        bad += 0 if ok else 1
        print("%s %-58s -> %s %s" % ("OK " if ok else "FAIL", c[:58],
                                     v["verdict"], v["reason"][:40]))

    print("\n失败 %d 项" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
