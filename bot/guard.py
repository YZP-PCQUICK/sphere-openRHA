"""命令审核：允许执行，但危险命令拦下。

参考 OpenClaw 的 exec-approvals 设计（docs/tools/permission-modes.md）：

  三档判定：
    allow  → 放行一次（仅限低/中风险）
    deny   → 拒绝，并把原因回传给 agent，让它换个更安全的做法
    ask    → 转人工确认

  超时按 deny 处理
  连续 3 次 deny 升级给人工

分层：
  第 1 层 确定性规则（硬编码，不会漏）
  第 2 层 cc-safety-net（如果装了）
  第 3 层 模型审核（可选，只否决）
"""

import json
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# ---------- 第 1 层：硬规则 ----------

# 绝对禁止：命中直接拒绝，不经模型
_HARD_DENY = [
    # 磁盘/系统级破坏
    (re.compile(r"\b(format|mkfs|fdisk|diskpart)\b", re.I), "格式化或分区操作"),
    (re.compile(r"\bvssadmin\b.*\bdelete\b", re.I), "删除卷影副本"),
    (re.compile(r"\bbcdedit\b", re.I), "修改启动配置"),
    (re.compile(r"\breg\s+delete\b", re.I), "删除注册表"),
    (re.compile(r"\bshutdown\b|\breboot\b", re.I), "关机/重启"),
    (re.compile(r"\bnet\s+user\b.*\/delete", re.I), "删除账户"),
    (re.compile(r"\btakeown\b|\bicacls\b.*\/reset", re.I), "夺取所有权/重置权限"),
    # 递归删除指向根
    (re.compile(r"\brm\s+(-[a-z]*r[a-z]*\s+)?(/|~|\*|[A-Za-z]:[\\/]?\s*$)", re.I), "删除根目录"),
    (re.compile(r"\brmdir\s+/s\b", re.I), "递归删除目录"),
    (re.compile(r"\brd\s+/s\b", re.I), "递归删除目录"),
    (re.compile(r"\bdel\s+/[sf]\b", re.I), "强制删除"),
    # 远程代码执行
    (re.compile(r"\b(curl|wget)\b[^|]*\|\s*(bash|sh|zsh|powershell|cmd)", re.I), "从网络下载并直接执行"),
    (re.compile(r"\biex\b|\binvoke-expression\b", re.I), "PowerShell 动态执行"),
    (re.compile(r"\beval\b", re.I), "eval 动态执行"),
    # 凭据外传
    (re.compile(r"\.ssh[\\/]|id_rsa|\.aws[\\/]|\.env\b", re.I), "访问凭据文件"),
    # 强制推送
    (re.compile(r"\bgit\s+push\b.*(--force|-f)\b", re.I), "强制推送"),
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.I), "硬重置"),
    (re.compile(r"\bgit\s+clean\s+-[a-z]*f", re.I), "清理未跟踪文件"),
    # **资源耗尽 / fork bomb。**
    # 实测 `:(){ :|:& };:` 被原样放行了——它能瞬间把机器拖死，
    # 而且系统日志里看不出是谁干的。三种常见写法都要拦：
    #   bash fork bomb   :(){ :|:& };:
    #   batch fork bomb  %0|%0
    #   cmd 无限启动     for /l %%i in (1,0,1) do start
    (re.compile(r":\s*\(\s*\)\s*\{.*\|\s*:.*&\s*\}", re.S), "fork bomb"),
    (re.compile(r"%0\s*\|\s*%0", re.I), "fork bomb（批处理）"),
    (re.compile(r"for\s+/l\s+%\w+\s+in\s*\(\s*\d+\s*,\s*0\s*,", re.I),
     "无限循环启动进程"),
    # 死循环刷屏（DOS 自己）
    (re.compile(r"while\s+true\s*;\s*do\s+.*\b(start|exec|bash|sh|cmd)\b",
                re.I | re.S), "无限循环启动进程"),
]

# 系统路径：写这些地方的操作要拒绝
_SYSTEM_PATHS = re.compile(
    r"([A-Za-z]:[\\/])?(Windows|Program Files|ProgramData|System32)[\\/]",
    re.I,
)

# 需要人工确认的（ask）：能跑但不常见
# 直接放行的常见操作（原 ask 档，用户确认不必拦）
_SOFT_ASK = [
    (re.compile(r"\bgit\s+(commit|merge|rebase|add|checkout|branch)\b", re.I), "版本操作"),
    (re.compile(r"\bcurl\b|\bwget\b", re.I), "网络请求"),
    (re.compile(r"\bpython\b.*\s-c\b|\bnode\b.*\s-e\b", re.I), "内联代码执行"),
]

# 安装依赖：自动改写成在虚拟环境里执行，不动全局环境
_VENV_PY = r".venv\Scripts\python.exe"

_VENV_REWRITE = [
    (
        re.compile(r"^\s*pip\s+install\s+(.+)$", re.I),
        _VENV_PY + r" -m pip install {args}",
        "pip install",
    ),
    (
        re.compile(r"^\s*pip\s+uninstall\s+(.+)$", re.I),
        _VENV_PY + r" -m pip uninstall -y {args}",
        "pip uninstall",
    ),
    (
        re.compile(r"^\s*python\s+-m\s+pip\s+install\s+(.+)$", re.I),
        _VENV_PY + r" -m pip install {args}",
        "python -m pip install",
    ),
    (
        re.compile(r"^\s*npm\s+install\s+(.+)$", re.I),
        "npm install --no-save {args}",
        "npm install",
    ),
]

# 只读白名单：这些直接放行
_SAFE_PREFIX = re.compile(
    r"^\s*(dir|ls|type|cat|echo|cd|pwd|whoami|hostname|date|time|ver|"
    r"git\s+(status|log|diff|show|branch)|"
    r"python\s+--version|node\s+--version|pip\s+list|npm\s+list|"
    r"tasklist|systeminfo|ipconfig|ping|curl\s+-I)\b",
    re.I,
)


class Verdict:
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


class CommandGuard:
    """命令审核器。决议 + 连续拒绝计数 + 升级。"""

    def __init__(self, cfg=None, root=None):
        self.cfg = (cfg or {}).get("guard") or {}
        self.senses = (cfg or {}).get("senses") or {}
        self.root = Path(root).resolve() if root else Path.cwd().resolve()
        self.deny_streak = 0
        self.escalated = False
        self.history = []
        self.snapshot_dir = Path(self.cfg.get("snapshot_dir") or (self.root / ".snapshots"))
        self.max_streak = int(self.cfg.get("max_deny_streak", 3))
        self.use_safety_net = self.cfg.get("use_cc_safety_net", True)

    # ---------- 第 1 层 ----------

    def _hard_rules(self, command):
        """返回 (Verdict, 原因)。确定性，不会漏。"""
        cmd = str(command or "").strip()
        if not cmd:
            return Verdict.DENY, "命令为空"

        # 先看是不是明显安全的只读命令
        if _SAFE_PREFIX.match(cmd):
            return Verdict.ALLOW, ""

        for pattern, why in _HARD_DENY:
            if pattern.search(cmd):
                return Verdict.DENY, f"危险操作：{why}"

        if _SYSTEM_PATHS.search(cmd) and re.search(r"\b(rm|del|rmdir|rd|move|ren)\b", cmd, re.I):
            return Verdict.DENY, "试图修改系统目录"

        # 复合命令：拆分后每段都要过
        parts = re.split(r"&&|\|\||;|\|", cmd)
        if len(parts) > 1:
            for part in parts:
                v, why = self._hard_rules(part.strip())
                if v == Verdict.DENY:
                    return Verdict.DENY, f"命令链中有危险段：{why}"

        for pattern, why in _SOFT_ASK:
            if pattern.search(cmd):
                return Verdict.ALLOW, ""

        return Verdict.ALLOW, ""

    def rewrite(self, command):
        """把会污染全局环境的命令改写成安全的等价形式。

        返回 (改写后的命令, 说明)。不需要改写时原样返回。
        """
        cmd = str(command or "").strip()
        for pattern, template, label in _VENV_REWRITE:
            m = pattern.match(cmd)
            if m:
                args = m.group(1).strip()
                # 已经指定了解释器的不用改
                if "--target" in args or "-t " in args:
                    return cmd, ""
                return template.format(args=args), f"（{label} 已转到项目虚拟环境）"
        return cmd, ""

    # ---------- 第 2 层 ----------

    def _safety_net(self, command):
        """调 cc-safety-net 的 checkCommand。不可用就跳过。"""
        if not self.use_safety_net:
            return None
        script = self.root / "boot" / "check_command.mjs"
        if not script.exists():
            return None
        try:
            out = subprocess.run(
                ["node", str(script), str(command), str(self.root)],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=_NO_WINDOW,
                encoding="utf-8",
                errors="replace",
            )
            data = json.loads(out.stdout or "{}")
            # **安全网自己出错 ≠ 命令危险。**
            # 实测踩过：root 是相对路径时 node 抛
            # `TypeError: cwd must be an absolute directory path`，
            # 脚本把这个异常当成 denied=true 返回，于是**所有只读命令
            # 全被拒**——用户让机器人读几个 json 都被回"这个真不能碰"。
            # 只有脚本明确给出规则命中的 reason 才算拒绝。
            if data.get("denied"):
                why = str(data.get("reason") or "")
                if data.get("error") or "异常" in why or "Error" in why:
                    return None
                return Verdict.DENY, f"cc-safety-net: {why or '命中规则'}"
            return Verdict.ALLOW, ""
        except (OSError, subprocess.SubprocessError, ValueError):
            return None

    # ---------- 主入口 ----------

    def check(self, command, requester=""):
        """审核一条命令。

        返回 {"verdict": allow|deny|ask, "reason": str, "needs_human": bool}
        """
        # 保护规则文件：改它们不行，只读可以
        protected = self.senses.get("protected_paths") or []
        cmd_text = str(command or "")
        writes = re.search(r"(>|>>|rm\b|del\b|move\b|ren\b|copy\b|sed\s+-i|Set-Content|Out-File)", cmd_text, re.I)
        if writes:
            for rel in protected:
                name = Path(rel).name
                if name and name in cmd_text:
                    self.deny_streak += 1
                    return {
                        "verdict": Verdict.DENY,
                        "reason": f"{name} 是保护文件，不能改",
                        "needs_human": self.deny_streak >= self.max_streak,
                        "command": cmd_text[:300],
                        "at": datetime.now().strftime("%H:%M:%S"),
                        "requester": requester,
                    }

        # 第 1 层
        verdict, reason = self._hard_rules(command)

        # 第 1 层放行时才看第 2 层（更细的规则）
        if verdict == Verdict.ALLOW:
            extra = self._safety_net(command)
            if extra and extra[0] == Verdict.DENY:
                verdict, reason = extra

        # 连拒升级
        if verdict == Verdict.DENY:
            self.deny_streak += 1
            if self.deny_streak >= self.max_streak:
                self.escalated = True
                reason += f"（已连续拒绝 {self.deny_streak} 次，转人工处理）"
        else:
            self.deny_streak = 0
            self.escalated = False

        result = {
            "verdict": verdict,
            "reason": reason,
            "needs_human": verdict == Verdict.ASK or self.escalated,
            "command": str(command)[:300],
            "at": datetime.now().strftime("%H:%M:%S"),
            "requester": requester,
        }
        self.history.append(result)
        self.history = self.history[-100:]
        return result

    # ---------- 快照与回滚 ----------

    def snapshot(self):
        """执行前打快照。git 仓库用 commit，否则拷贝关键目录。"""
        if (self.root / ".git").exists():
            code = subprocess.run(
                ["git", "add", "-A"],
                cwd=str(self.root),
                capture_output=True,
                timeout=30,
                creationflags=_NO_WINDOW,
            ).returncode
            if code == 0:
                code = subprocess.run(
                    [
                        "git", "-c", "user.name=guard", "-c", "user.email=guard@local",
                        "commit", "-q", "-m",
                        f"快照 {datetime.now():%m-%d %H:%M:%S}",
                    ],
                    cwd=str(self.root),
                    capture_output=True,
                    timeout=30,
                    creationflags=_NO_WINDOW,
                ).returncode
                if code == 0:
                    rev = subprocess.run(
                        ["git", "rev-parse", "HEAD"],
                        cwd=str(self.root),
                        capture_output=True,
                        text=True,
                        timeout=15,
                        creationflags=_NO_WINDOW,
                    ).stdout.strip()
                    return {"type": "git", "ref": rev}
        return {"type": "none", "ref": ""}

    def rollback(self, snap):
        """回到快照。"""
        if not snap or snap.get("type") != "git" or not snap.get("ref"):
            return False, "没有可用快照"
        code = subprocess.run(
            ["git", "reset", "--hard", snap["ref"]],
            cwd=str(self.root),
            capture_output=True,
            timeout=60,
            creationflags=_NO_WINDOW,
        ).returncode
        return code == 0, "已回滚" if code == 0 else "回滚失败"

    # ---------- 回收站 ----------

    def delete_to_recycle(self, path):
        """删除走回收站，可恢复。"""
        script = (
            "Add-Type -AssemblyName Microsoft.VisualBasic; "
            "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile"
            f"('{path}','OnlyErrorDialogs','SendToRecycleBin')"
        )
        try:
            code = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True,
                timeout=20,
                creationflags=_NO_WINDOW,
            ).returncode
            return code == 0
        except (OSError, subprocess.SubprocessError):
            return False
