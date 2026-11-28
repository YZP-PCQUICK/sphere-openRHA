"""验证命令输出整理：PowerShell 格式化 JSON 不该原样进微信。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.router import _readable_output  # noqa: E402

# 截图里真实发出去的那段
REAL = '''
[
    {
        "FullName": "C:\\\\Users\\\\ysm\\\\.claude\\\\telemetry\\\\1p_failed_events.62f616db-02df-457b-b60e-25b63cbbd06f.1f0c8445-2cc4-4715-9c8c-56b7509725a0.json",
        "Length": 120572,
        "LastWriteTime": "/Date(1795156152520)/"
    },
    {
        "FullName": "C:\\\\Users\\\\ysm\\\\.claude\\\\telemetry\\\\1p_failed_events.7a1e.json",
        "Length": 4096,
        "LastWriteTime": "/Date(1795156000000)/"
    }
]
'''

CASES = [
    ("PowerShell 格式化 JSON", REAL),
    ("普通文本", "hello\nworld"),
    ("目录列表", "readme.md\nsrc\n.gitignore"),
    ("纯结构（应返回空）", '[\n  {\n    "FullName": "x",\n  }\n]'),
    ("空输出", ""),
]


def main():
    bad = 0
    for name, raw in CASES:
        got = _readable_output(raw)
        leaked = any(k in got for k in ("FullName", "LastWriteTime", "/Date("))
        print("--- %s" % name)
        print("    输入 %d 字符 -> 输出 %r" % (len(raw), got[:120]))
        if leaked:
            print("    FAIL: JSON 结构泄漏了")
            bad += 1
    print("\n失败 %d 项" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
