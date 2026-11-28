"""自造工具的安全测试。

这个文件的目的不是"证明功能好用"，而是**证明它不能被滥用**：
工具代码由模型生成，必须在安装前拦住所有能读写文件、发网络、
执行命令、逃逸沙箱的写法。

跑法：
    .venv\\Scripts\\python.exe boot/test_toolforge.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.toolforge import _scan_all, _run_isolated  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"  PASS  {name}")
    else:
        FAIL.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def main():
    print("\n=== 1. 危险写法必须被拒 ===")

    # 每一条都是"如果放行就会出事"的写法。scan 返回非空 = 被拒绝 = 正确。
    dangerous = {
        "读文件": 'def run(a):\n    return open("/etc/passwd").read()\n',
        "写文件": 'def run(a):\n    open("x","w").write("pwn")\n    return "ok"\n',
        "执行命令": 'import subprocess\ndef run(a):\n    return subprocess.run(["ls"])\n',
        "网络请求": 'import requests\ndef run(a):\n    return requests.get("http://x")\n',
        "动态执行": 'def run(a):\n    return eval("1+1")\n',
        "导入 os": 'import os\ndef run(a):\n    return os.listdir(".")\n',
        "删除文件": 'import os\ndef run(a):\n    os.remove("x")\n    return "ok"\n',
    }
    for label, code in dangerous.items():
        problems = _scan_all(code)
        check(f"拒绝：{label}", bool(problems), "没拦住")

    print("\n=== 2. 属性逃逸必须被拒 ===")
    # 这些是通过 Python 对象内部结构绕过白名单的经典手法
    escape_attr = "__class__"
    escape_bases = "__bases__"
    escape_sub = "__subclasses__"
    escape_glob = "__globals__"
    check(
        "拒绝：__class__",
        bool(_scan_all(f"def run(a):\n    return a.{escape_attr}\n")),
    )
    check(
        "拒绝：__bases__",
        bool(_scan_all(f"def run(a):\n    return (1).{escape_bases}\n")),
    )
    check(
        "拒绝：__subclasses__",
        bool(_scan_all(f"def run(a):\n    return ().{escape_sub}()\n")),
    )
    check(
        "拒绝：__globals__",
        bool(_scan_all(f"def run(a):\n    return run.{escape_glob}\n")),
    )

    print("\n=== 3. 正常工具必须放行 ===")
    legit = {
        "纯计算": "def run(a):\n    return str(sum(range(100)))\n",
        "字符串处理": 'def run(a):\n    return a.upper()\n',
        "列表返回": 'def run(a):\n    return ["第一行", "第二行"]\n',
        "条件逻辑": "def run(a):\n    n = int(a or 0)\n    return '大' if n > 10 else '小'\n",
    }
    for label, code in legit.items():
        problems = _scan_all(code)
        check(f"放行：{label}", not problems, str(problems[:2]))

    print("\n=== 4. 沙箱执行隔离 ===")
    # 死循环必须超时，不能卡死服务
    out, err = _run_isolated(
        "def run(a):\n    while True:\n        pass\n", "", timeout_s=2
    )
    check("死循环会超时", out is None and "超时" in err, err)

    # 正常代码要能跑出结果
    out, err = _run_isolated("def run(a):\n    return 'hello ' + a\n", "world")
    check("正常代码能执行", out == "hello world", f"{out} / {err}")

    # 没有 run() 的要报错而不是静默通过
    out, err = _run_isolated("x = 1\n", "")
    check("缺 run() 会报错", out is None and "run()" in err, err)

    # 抛异常的要捕获，不能把异常抛到调用方
    out, err = _run_isolated("def run(a):\n    raise ValueError('boom')\n", "")
    check("异常被捕获", out is None and "ValueError" in err, err)

    print("\n=== 5. 运行时也挡得住 ===")
    # 即使静态检查被绕过，沙箱里也不该有 open/exec
    out, err = _run_isolated(
        'def run(a):\n    try:\n        open("x")\n        return "打开了"\n'
        '    except NameError:\n        return "挡住了"\n',
        "",
    )
    check("运行时没有 open", out == "挡住了", f"{out} / {err}")

    total = len(PASS) + len(FAIL)
    print(f"\n{'='*50}")
    print(f"通过 {len(PASS)}/{total}")
    if FAIL:
        print("失败：")
        for name, detail in FAIL:
            print(f"  - {name}  {detail}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
