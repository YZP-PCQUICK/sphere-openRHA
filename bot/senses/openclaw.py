from ..jobtable import JobTable
"""OpenClaw 委派：把复杂任务交给生态更强的外部 Agent。

设计原则：
1. **只允许用户用**。OpenClaw 官方明确不提供多用户隔离，
   所以没有电脑权限的账号一律不转发，这层判断在我们这边做。
2. **不接进主流程**。它是外挂：任务失败不影响聊天和现有工具链。
3. **超时硬杀**。OpenClaw 可能跑很久，超时就放弃，不让微信那头干等。
4. **结果先过我们自己**。回来的文字不直接发给用户，
   而是当作「一个外部工具的输出」交给大肥鱼转述。

调用方式：`openclaw agent -m "<任务>" --json`，走它自己的 Gateway。

## Gateway 按需启动

`openclaw agent` 默认走 Gateway（`--local` 也不行：它要靠 Gateway
解析 `WORKBUDDY_API_KEY` 这类 secret，Gateway 没起就直接报
"failed to resolve secrets from the active gateway snapshot"）。

所以 Gateway 必须存在，但**没必要开机就占内存**。用户明确要求
"等用到再启动，启动完成后再使用"：这里在真正派任务时探一下
18789 端口，没起就隐藏启动一个，轮询到端口通了再下发任务。

开机自启的 `OpenClaw Gateway (hidden)` 计划任务已被禁用，
备份在 `data/logs/OpenClaw-Gateway-hidden.task.xml`。

已知边界（实测）：
- exec 策略是 allowlist + ask on miss，无头运行没法交互批准，
  所以需要审批的命令会被直接拒掉
- fs 限制在 ~/.openclaw/workspace 内，出界会被拒
- 这两条是我们要的：它不能乱动用户电脑
"""

import json
import re
import os
import socket
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

GATEWAY_PORT = 18789
# 冷启动实测：进程起到端口可连约 40s，但 Gateway 还要跑启动检查
# （state-snapshot 45s、webhook-readiness 38s、agent-admission 73s），
# 整条链路到「能真正干活」实测 257s。所以超时给 300s，别按端口通就算。
# 这台机器上不设开机自启就是为了省开机时间——代价就是第一次用要等。
GATEWAY_BOOT_TIMEOUT = 300


class _GatewayDown(RuntimeError):
    """Gateway 起不来，任务没法下发。"""


def gateway_port_open(port=GATEWAY_PORT):
    sock = socket.socket()
    sock.settimeout(1.5)
    try:
        return sock.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False
    finally:
        sock.close()


def _gateway_pids(port=GATEWAY_PORT):
    """所有 gateway 主进程的 PID（按 dist/index.js ... gateway 命令行识别）。

    只看端口不够：gateway 的**主进程**可能还活着（持有 state 目录锁），
    但端口已经关掉了。这种僵尸会让我们新起的实例直接拒绝启动：
    "Another gateway (pid X) already owns this state directory"。
    """
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
        "Where-Object { $_.CommandLine -like '*openclaw*index.js*gateway*' } | "
        "ForEach-Object { $_.ProcessId }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True, text=True, timeout=20,
            creationflags=_NO_WINDOW,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(x) for x in out.split() if x.isdigit()]


def _kill_gateway_wait(timeout=20.0):
    """停掉残留 gateway 并等它真退出。返回是否已干净。"""
    try:
        subprocess.run(
            [str(_find_node_static()), str(_find_entry_static()),
             "gateway", "stop", "--force"],
            capture_output=True, timeout=60,
            creationflags=_NO_WINDOW,
        )
    except Exception:  # noqa: BLE001
        pass

    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _gateway_pids() and not gateway_port_open():
            return True
        time.sleep(1)

    # 官方 stop 没杀掉就强杀。**只在它已经不听使唤时**才用，
    # 正常退出走 ExitApp 那一套。
    for pid in _gateway_pids():
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True, timeout=15,
                           creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            pass
    for _ in range(20):
        if not _gateway_pids() and not gateway_port_open():
            return True
        time.sleep(0.5)
    return False


def _find_node_static():
    for c in (r"F:\software\node\node.exe",
              r"C:\Program Files\nodejs\node.exe",
              r"C:\Program Files (x86)\nodejs\node.exe"):
        if Path(c).is_file():
            return Path(c)
    return Path("node")


def _find_entry_static():
    appdata = os.environ.get("APPDATA")
    if appdata:
        cand = Path(appdata) / "npm" / "node_modules" / "openclaw" / "openclaw.mjs"
        if cand.is_file():
            return cand
    return Path.home() / "AppData" / "Roaming" / "npm" / "node_modules" / \
        "openclaw" / "openclaw.mjs"


def find_openclaw():
    """找 openclaw 入口。npm 全局装的通常在 %APPDATA%\\npm。"""
    appdata = os.environ.get("APPDATA")
    if appdata:
        cand = Path(appdata) / "npm" / "node_modules" / "openclaw" / "openclaw.mjs"
        if cand.is_file():
            return cand
    for p in (
        Path.home() / "AppData" / "Roaming" / "npm" / "node_modules"
        / "openclaw" / "openclaw.mjs",
    ):
        if p.is_file():
            return p
    return None


def find_node():
    for c in (
        r"F:\software\node\node.exe",
        r"C:\Program Files\nodejs\node.exe",
        r"C:\Program Files (x86)\nodejs\node.exe",
    ):
        if Path(c).is_file():
            return c
    return None


class OpenClaw:
    """调 OpenClaw 干活。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("openclaw") or {}
        self.entry = find_openclaw()
        self.node = find_node()
        self.enabled = bool(self.cfg.get("enabled", True))
        self.timeout = int(self.cfg.get("timeout_s", 300))
        self.workspace = Path(
            self.cfg.get("workspace") or (Path.home() / ".openclaw" / "workspace")
        )
        self.jobs = JobTable(keep=self.cfg.get('keep_jobs', 60))
        self.lock = threading.RLock()

    # ---------- 可用性 ----------

    def available(self):
        return bool(self.enabled and self.entry and self.node)

    def status(self):
        if not self.enabled:
            return "OpenClaw 已关闭"
        if not self.entry:
            return "找不到 openclaw"
        if not self.node:
            return "找不到 node.exe"
        return f"OpenClaw 可用（{self.entry.parent.name}）"

    # ---------- Gateway 生命周期 ----------

    def _gateway_env(self):
        env = dict(os.environ)
        env.update({
            "OPENCLAW_SERVICE_MANAGED_ENV_KEYS": "WORKBUDDY_API_KEY",
            "OPENCLAW_GATEWAY_PORT": str(GATEWAY_PORT),
            "HOME": os.environ.get("USERPROFILE") or str(Path.home()),
            "NODE_USE_SYSTEM_CA": "1",
            "NODE_OPTIONS": "",
        })
        # 密钥放 data/openclaw.json，不写进代码。
        # 格式：{"env": {"WORKBUDDY_API_KEY": "..."}}
        try:
            p = Path(__file__).resolve().parent.parent.parent / "data" / "openclaw.json"
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                extra = data.get("env") or {}
                if isinstance(extra, dict):
                    env.update({k: str(v) for k, v in extra.items()})
        except Exception:  # noqa: BLE001
            pass
        return env

    def ensure_gateway(self, timeout=GATEWAY_BOOT_TIMEOUT):
        """Gateway 没起就隐藏启动它，等到它**真的能干活**才返回。

        返回 (ok, 说明)。没有 Gateway 时 `openclaw agent` 会报
        "failed to resolve secrets from the active gateway snapshot"，
        所以这一步是任务能否执行的前提。

        ## 为什么要清理僵尸
        实测：`gateway stop` 之后主进程可能还活着并占着 state 目录，
        此时新实例启动会立刻退出：
        "Another gateway (pid X) already owns this state directory"。
        这种残留必须先清掉，否则永远起不来。
        """
        if gateway_port_open():
            return True, "Gateway 已在运行"

        # 端口没开但可能有僵尸占着 state 目录
        stale = _gateway_pids()
        if stale:
            if not _kill_gateway_wait():
                return False, "残留 Gateway 进程清不掉：%s" % stale

        cmd = [str(self.node), "--max-old-space-size=8024",
               str(self._index_js()), "gateway", "--port", str(GATEWAY_PORT)]
        try:
            self._gw_proc = subprocess.Popen(
                cmd, env=self._gateway_env(), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=_NO_WINDOW, close_fds=True,
                cwd=str(self.workspace) if self.workspace.exists() else None,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"启动 Gateway 失败：{type(exc).__name__}: {exc}"

        deadline = time.time() + timeout
        while time.time() < deadline:
            # 进程提前退出说明启动失败（多半是 state 目录冲突）
            if self._gw_proc.poll() is not None:
                return False, f"Gateway 启动后立即退出（code={self._gw_proc.returncode}）"
            if gateway_port_open():
                # **端口通 ≠ 能干活。** 实测端口 40s 就开了，但 gatewway
                # 还要跑启动检查（inspection / writable admission），
                # 这期间 `agent` 报 "has not completed startup inspection"。
                # 这里真发一次最小任务探活，通了才算就绪。
                if self._probe_ready():
                    return True, "Gateway 已就绪"
            time.sleep(2)
        return False, f"Gateway {timeout} 秒内没就绪"

    _READY_MARKERS = (
        "has not completed startup inspection",
        "SECRET_SURFACE_UNAVAILABLE",
        "Gateway not reachable",
        "ECONNREFUSED",
    )

    def _probe_ready(self):
        """真正下发一个最小任务，判断 Gateway 是否已经能干活。

        只看端口会误判：端口开了但启动检查没跑完时，任务照样失败。
        """
        try:
            p = subprocess.run(
                [str(self.node), str(self.entry), "agent",
                 "-m", "只回复两个字：就绪", "--json"],
                capture_output=True, text=True, timeout=180,
                creationflags=_NO_WINDOW, encoding="utf-8", errors="replace",
                cwd=str(self.workspace) if self.workspace.exists() else None,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        blob = (p.stdout or "") + (p.stderr or "")
        if p.returncode == 0 and '"status": "ok"' in blob:
            return True
        return not any(m in blob for m in self._READY_MARKERS)

    def _index_js(self):
        cand = self.entry.parent / "dist" / "index.js"
        return cand if cand.is_file() else self.entry

    def gateway_running(self):
        return gateway_port_open()

    # ---------- 委派 ----------

    def run(self, task, model=None):
        """把任务交给 OpenClaw。异步，返回 (任务id, 说明)。"""
        if not self.available():
            return None, self.status()

        task = str(task or "").strip()
        if not task:
            return None, "没说要做什么"

        jid = uuid.uuid4().hex[:8]
        with self.lock:
            self.jobs[jid] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "task": task[:400],
            }
        threading.Thread(
            target=self._work, args=(jid, task, model), daemon=True
        ).start()
        # 冷启动要几分钟，先说清楚，免得用户以为卡住了
        if gateway_port_open():
            return jid, "交给 OpenClaw 了"
        return jid, "外挂还没启动，我先把它拉起来（第一次要三四分钟），好了就干活"

    @staticmethod
    def _wrap_task(task):
        """给外挂任务套上环境说明，否则它按 Linux 习惯瞎跑。"""
        try:
            from ..prompt_pack import OPENCLAW_TASK, UNIVERSAL

            return f"{OPENCLAW_TASK}\n\n{UNIVERSAL}\n\n【具体任务】\n{task}"
        except Exception:  # noqa: BLE001
            return task

    def _work(self, jid, task, model):
        t0 = time.time()
        result = {}
        try:
            # 用户要的是"用到再启动、启动完再用"：这里先把 Gateway
            # 拉起来（通常 20~40 秒），端口就绪后才真正下发任务。
            # 机器人那边是异步的，不会干等。
            with self.lock:
                self.jobs[jid]["stage"] = "启动 Gateway"
            ok, note = self.ensure_gateway()
            if not ok:
                result["error"] = note
                result["ok"] = False
                raise _GatewayDown(note)

            with self.lock:
                self.jobs[jid]["stage"] = "执行任务"
            cmd = [
                str(self.node),
                str(self.entry),
                "agent",
                "-m", self._wrap_task(task),
                "--json",
            ]
            if model:
                cmd += ["--model", str(model)]

            # Gateway 刚起来时可能还在跑启动检查，任务会被拒；
            # 这种是暂时性的，隔一会儿重试即可，别直接报失败。
            out = ""
            p = None
            for attempt in range(4):
                p = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout,
                    creationflags=_NO_WINDOW,
                    encoding="utf-8",
                    errors="replace",
                    cwd=str(self.workspace) if self.workspace.exists() else None,
                )
                out = (p.stdout or "").strip()
                blob = out + (p.stderr or "")
                if "has not completed startup inspection" not in blob:
                    break
                if attempt < 3:
                    with self.lock:
                        self.jobs[jid]["stage"] = "等 Gateway 初始化（%d/3）" % (attempt + 1)
                    time.sleep(15)
            # --json 会在前面混入日志行，找最后一个 JSON 对象
            text = _extract_text(out)
            result["raw_len"] = len(out)
            result["text"] = text
            result["exit"] = p.returncode
            result["ok"] = bool(text) or p.returncode == 0
            if p.returncode != 0 and not text:
                result["error"] = (p.stderr or out or "执行失败")[:300]
        except _GatewayDown:
            pass
        except subprocess.TimeoutExpired:
            result["error"] = f"超时（>{self.timeout}s）"
            result["ok"] = False
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            result["ok"] = False

        result["elapsed"] = round(time.time() - t0, 1)
        with self.lock:
            self.jobs[jid].update(
                {
                    "status": "done" if result.get("ok") else "failed",
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )

    def take(self, jid):
        with self.lock:
            return self.jobs.pop(jid, None)


def _extract_text(raw):
    """从 openclaw --json 的输出里取回复正文。

    输出里可能混日志行，也可能一次打印多个 JSON 片段。
    策略：逐个扫描所有以 { 开头的行，尝试解析到行尾，
    取最后一个带正文的。再不行就给个干净的单层 JSON 骨架。
    """
    if not raw:
        return ""
    lines = raw.splitlines()

    # 从后往前找能完整解析的 JSON 块
    for i in range(len(lines) - 1, -1, -1):
        chunk = "\n".join(lines[i:]).strip()
        if not chunk.startswith("{"):
            continue
        try:
            data = json.loads(chunk)
        except ValueError:
            continue
        text = _pick_text(data)
        if text:
            return text

    # 兜底：把所有行拼起来，用正则抓 "text": "..." 的值
    joined = "\n".join(lines)
    m = re.search(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"', joined, re.S)
    if m:
        try:
            return json.loads('"' + m.group(1) + '"').strip()
        except ValueError:
            return m.group(1).strip()

    # 再兜底：返回可读的尾部
    tail = [
        l for l in lines
        if l.strip()
        and not l.lstrip().startswith(("[", "\x1b", "{", "}", '"'))
        and "provider-transport" not in l
        and "agent-db" not in l
    ]
    return "\n".join(tail[-8:]).strip()


def _pick_text(data, depth=0):
    """从 JSON 结构里递归找最像回复正文的字符串。"""
    if depth > 6 or not isinstance(data, dict):
        return ""
    for key in ("text", "reply", "message", "content", "result", "output"):
        v = data.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, dict):
            got = _pick_text(v, depth + 1)
            if got:
                return got
    # 再看嵌套的常见容器
    for key in ("response", "data", "payload", "reply"):
        v = data.get(key)
        if isinstance(v, dict):
            got = _pick_text(v, depth + 1)
            if got:
                return got
    return ""
