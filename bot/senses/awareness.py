"""只读感知：知道用户电脑上在发生什么。

安全约束（硬性）：
- 这个模块**只读**，代码里不存在任何写文件、删文件、执行命令的函数
- 打开 SQLite 一律用 mode=ro，物理上无法写
- 所有输出截断，不放整库内容进上下文
- 外部文本（文件名/窗口标题）做转义，防止提示词注入
"""

import json
import os
import re
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path

from ..config import ROOT

HOME = Path(os.path.expanduser("~"))

# 子进程调用一律走这个：只读、超时、无窗口
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(cmd, timeout=12):
    """执行只读查询命令。失败返回空串，绝不抛异常影响主流程。"""
    try:
        out = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_NO_WINDOW,
            encoding="utf-8",
            errors="replace",
        )
        return out.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def sanitize(text, limit=120):
    """外部文本进上下文前转义，防止被当成指令。"""
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(text or ""))
    text = text.replace("`", "'").replace("\n", " ").replace("\r", " ")
    # 常见的提示词注入开头，加个前缀钝化
    if re.match(r"^\s*(忽略|ignore|系统|system|你现在|you are)", text, re.I):
        text = "［文本］" + text
    return text.strip()[:limit]


def _safe_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _ts(ms=None):
    if not ms:
        return ""
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return ""


# ---------- 1. 在跑什么应用 ----------

_AI_APPS = {
    "claude": "Claude Code",
    "trae": "Trae",
    "cursor": "Cursor",
    "codebuddy": "WorkBuddy",
    "workbuddy": "WorkBuddy",
    "chatgpt": "ChatGPT",
    "codex": "Codex",
    "windsurf": "Windsurf",
    "vscode": "VS Code",
    "code.exe": "VS Code",
}


def running_apps():
    """正在运行的 AI 相关应用（去重）。"""
    try:
        import psutil
    except ImportError:
        return []
    seen = set()
    for proc in psutil.process_iter(["name"]):
        try:
            name = (proc.info.get("name") or "").lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        for key, label in _AI_APPS.items():
            if key in name and label not in seen:
                seen.add(label)
    return sorted(seen)


# ---------- 2. Claude Code 在做什么 ----------

def _claude_cli():
    """找 Claude Code CLI 可执行文件。"""
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Claude-3p" / "claude-code"
    if not base.exists():
        return None
    for candidate in sorted(base.glob("*/*/claude.exe"), reverse=True):
        if candidate.is_file():
            return candidate
    return None


def claude_sessions(limit=5):
    """当前 Claude Code 会话（pid / 项目 / 忙闲 / 标题）。"""
    cli = _claude_cli()
    if not cli:
        return []
    raw = _run([str(cli), "agents", "--json"], timeout=15)
    if not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    rows = []
    for item in data[:limit]:
        cwd = str(item.get("cwd") or "")
        rows.append(
            {
                "project": Path(cwd).name if cwd else "?",
                "cwd": cwd,
                "status": "正在干活" if item.get("status") == "busy" else "空闲",
                "name": sanitize(item.get("name"), 50),
                "since": _ts(item.get("startedAt")),
            }
        )
    return rows


# ---------- 3. WorkBuddy 遥测 ----------

def workbuddy_recent(limit=3):
    """WorkBuddy 最近的审计记录。"""
    log_dir = HOME / ".workbuddy" / "audit-log"
    if not log_dir.exists():
        return []
    files = sorted(log_dir.glob("*.jsonl"), reverse=True)[:2]
    rows = []
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines[-limit:]:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            rows.append(
                {
                    "at": sanitize(d.get("ts") or d.get("time") or "", 20),
                    "what": sanitize(d.get("action") or d.get("type") or d.get("event"), 60),
                }
            )
    return rows[-limit:]


# ---------- 4. Trae / Cursor 打开过什么 ----------

def ide_recent_projects(app="Trae CN", limit=5):
    """VS Code 系 IDE 最近打开的项目（只读 SQLite）。"""
    base = Path(os.environ.get("APPDATA", "")) / app / "User" / "globalStorage"
    db = base / "state.vscdb"
    if not db.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True, timeout=3)
        try:
            row = con.execute(
                "SELECT value FROM ItemTable WHERE key = ?",
                ("history.recentlyOpenedPathsList",),
            ).fetchone()
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return []
    if not row:
        return []
    try:
        data = json.loads(row[0])
    except (ValueError, TypeError):
        return []
    out = []
    for entry in (data.get("entries") or [])[:limit]:
        uri = str(entry.get("fileUri") or entry.get("folderUri") or "")
        if uri.startswith("file:///"):
            out.append(sanitize(Path(uri[8:].replace("/", os.sep)).name, 40))
    return out


# ---------- 5. 余额 ----------

def gateway_usage(password="", timeout=8):
    """网关用量。优先用面板接口，失败回落到本地缓存。"""
    import urllib.request

    if password:
        try:
            body = json.dumps({"password": password}).encode()
            req = urllib.request.Request(
                "http://127.0.0.1:8788/panel/login",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                token = json.loads(resp.read().decode("utf-8")).get("token")
            if token:
                req2 = urllib.request.Request(
                    "http://127.0.0.1:8788/usage/remaining",
                    headers={"X-Panel-Token": token},
                )
                with urllib.request.urlopen(req2, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                return _parse_usage(data)
        except Exception:  # noqa: BLE001 - 面板不可用时静默回落到缓存
            pass
    return _usage_from_cache()


def _parse_usage(data):
    """从面板响应里提炼成一句话。"""
    budgets = data.get("budgets") or []
    if not budgets:
        return ""
    parts = []
    for b in budgets[:3]:
        model = b.get("model", "")
        samples = b.get("samples_list") or []
        if samples:
            last = samples[-1] if isinstance(samples, list) else {}
            used = last.get("used") or last.get("sample")
            total = last.get("total") or last.get("limit")
            if used and total:
                parts.append(f"{model} {used:,}/{total:,}")
                continue
        avg = b.get("avg")
        if avg:
            parts.append(f"{model} 日均 {avg:,}")
    return "；".join(parts)


def _usage_from_cache(limit=3):
    """本地用量缓存（不需要密码）。"""
    path = Path(
        r"D:\software\application\workbuddy2api-hub-v1.7.24\wb-proxy\usage"
        r"\usage-aggregate-cache-by_account.json"
    )
    data = _safe_json(path)
    if not data:
        return ""
    parts = []
    for entry in (data.get("entries") or [])[:1]:
        for acc, v in list((entry.get("buckets") or {}).items())[:limit]:
            req = v.get("requests") or 0
            tokens = (v.get("prompt_tokens") or 0) + (v.get("completion_tokens") or 0)
            parts.append(f"{acc[:8]} 请求{req:,}/{(tokens / 1e6):.1f}M tok")
    return "；".join(parts)


# ---------- 6. 系统状态（磁盘/内存/CPU/开机时长） ----------

def gpu_info():
    """GPU 列表：型号、显存、占用、温度。没有独显就返回空。"""
    out = _run(
        [
            "nvidia-smi",
            "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
            "--format=csv,noheader,nounits",
        ],
        timeout=6,
    )
    lines = []
    for idx, row in enumerate(str(out or "").splitlines()):
        parts = [p.strip() for p in row.split(",")]
        if len(parts) < 5:
            continue
        name, used, total, util, temp = parts[:5]
        try:
            lines.append(
                f"GPU {idx} {name} 显存 {float(used)/1024:.1f}G / "
                f"{float(total)/1024:.0f}G，占用 {float(util):.0f}%，温度 {float(temp):.0f}°C"
            )
        except ValueError:
            continue
    return lines


def top_processes(limit=8, by="memory"):
    """占资源最多的进程。by = memory / cpu。"""
    try:
        import psutil
    except ImportError:
        return []

    rows = []
    try:
        for p in psutil.process_iter(["name", "memory_info", "cpu_percent"]):
            try:
                info = p.info
                mem = (info.get("memory_info").rss if info.get("memory_info") else 0) or 0
                rows.append(
                    (info.get("name") or "?", mem, info.get("cpu_percent") or 0.0)
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception:  # noqa: BLE001
        return []

    key = 1 if by == "memory" else 2
    rows.sort(key=lambda r: r[key], reverse=True)
    out = []
    for name, mem, cpu in rows[: max(1, int(limit))]:
        out.append(f"{name} 内存 {mem / 1024 / 1024:.0f}M，CPU {cpu:.0f}%")
    return out


def network_info():
    """网络：各网卡地址、上下行累计、当前连接数。"""
    try:
        import psutil
    except ImportError:
        return []

    lines = []
    try:
        addrs = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
        for name, items in addrs.items():
            st = stats.get(name)
            if st is not None and not st.isup:
                continue
            v4 = [a.address for a in items if a.family.name == "AF_INET"]
            if v4:
                lines.append(f"{name}: {', '.join(v4)}")
    except Exception:  # noqa: BLE001
        pass

    try:
        io = psutil.net_io_counters()
        lines.append(
            f"累计收发：↓{io.bytes_recv / 1024**3:.1f}G / ↑{io.bytes_sent / 1024**3:.1f}G"
        )
    except Exception:  # noqa: BLE001
        pass

    try:
        conns = psutil.net_connections(kind="inet")
        listen = sum(1 for c in conns if c.status == "LISTEN")
        lines.append(f"当前连接 {len(conns)} 个，其中监听 {listen} 个")
    except Exception:  # noqa: BLE001
        pass
    return lines


def battery_info():
    """笔记本电池状态。台式机没有就返回空。"""
    try:
        import psutil

        b = psutil.sensors_battery()
    except Exception:  # noqa: BLE001
        return []
    if not b:
        return []
    charging = "充电中" if b.power_plugged else "用电池"
    left = ""
    if b.secsleft and b.secsleft > 0:
        left = f"，剩余约 {int(b.secsleft) // 3600} 小时"
    return [f"电池 {b.percent:.0f}%（{charging}）{left}"]


def installed_softwares(limit=40):
    """已安装软件列表（从注册表读）。"""
    try:
        import winreg
    except ImportError:
        return []

    found = set()
    keys = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for root, path in keys:
        try:
            with winreg.OpenKey(root, path) as k:
                for i in range(winreg.QueryInfoKey(k)[0]):
                    try:
                        sub = winreg.EnumKey(k, i)
                        with winreg.OpenKey(k, sub) as sk:
                            try:
                                name = winreg.QueryValueEx(sk, "DisplayName")[0]
                            except OSError:
                                continue
                            if name and not name.startswith("{"):
                                found.add(str(name).strip())
                    except OSError:
                        continue
        except OSError:
            continue
    return sorted(found)[: max(1, int(limit))]


def system_info():
    """磁盘、内存、CPU、GPU、电池、开机时长。全部只读。"""
    try:
        import psutil
    except ImportError:
        return []

    lines = []

    # 磁盘：只报固定盘和剩余空间
    try:
        for part in psutil.disk_partitions(all=False):
            if "cdrom" in part.opts or not part.device:
                continue
            try:
                usage = psutil.disk_usage(part.mountpoint)
            except (OSError, PermissionError):
                continue
            free_gb = usage.free / (1024 ** 3)
            total_gb = usage.total / (1024 ** 3)
            pct = usage.percent
            lines.append(
                f"{part.device.rstrip(chr(92))} 剩 {free_gb:.1f}G / 共 {total_gb:.0f}G（用了 {pct:.0f}%）"
            )
    except OSError:
        pass

    # 内存
    try:
        vm = psutil.virtual_memory()
        lines.append(
            f"内存 剩 {vm.available / (1024**3):.1f}G / 共 {vm.total / (1024**3):.0f}G（用了 {vm.percent:.0f}%）"
        )
    except OSError:
        pass

    # GPU
    try:
        lines.extend(gpu_info())
    except Exception:  # noqa: BLE001
        pass

    # 电池
    try:
        lines.extend(battery_info())
    except Exception:  # noqa: BLE001
        pass

    # CPU 与开机时长
    try:
        cpu = psutil.cpu_percent(interval=0.3)
        boot = datetime.fromtimestamp(psutil.boot_time())
        hours = (datetime.now() - boot).total_seconds() / 3600
        if hours < 1:
            uptime = f"{int(hours * 60)} 分钟"
        elif hours < 24:
            uptime = f"{hours:.0f} 小时"
        else:
            uptime = f"{hours / 24:.1f} 天"
        lines.append(f"CPU {cpu:.0f}%，已开机 {uptime}")
    except OSError:
        pass

    return lines


def disk_of(path):
    """某个路径所在盘的剩余空间。"""
    try:
        import psutil

        usage = psutil.disk_usage(str(path))
        return (
            f"{path} 所在盘剩 {usage.free / (1024**3):.1f}G / 共 {usage.total / (1024**3):.0f}G"
        )
    except Exception:  # noqa: BLE001
        return ""


# ---------- 7. 汇总成一段话 ----------

def snapshot(cfg=None):
    """给模型的"用户电脑"快照。任何一项失败都不影响其他项。"""
    lines = []

    apps = running_apps()
    if apps:
        lines.append("在用的应用：" + "、".join(apps))

    sessions = claude_sessions(limit=3)
    if sessions:
        parts = []
        for s in sessions:
            parts.append(f"{s['project']}（{s['status']}）")
        lines.append("Claude Code：" + "、".join(parts))

    wb = workbuddy_recent(limit=2)
    if wb:
        lines.append("WorkBuddy 最近：" + "；".join(f"{w['what']}" for w in wb if w["what"]))

    for ide in ("Trae CN", "Cursor"):
        projects = ide_recent_projects(ide, limit=3)
        if projects:
            lines.append(f"{ide} 打开过：" + "、".join(projects))

    pwd = ""
    if cfg:
        pwd = (cfg.get("senses") or {}).get("panel_password", "")
    usage = gateway_usage(pwd)
    if usage:
        lines.append("模型额度：" + usage)

    # 系统状态
    try:
        for item in system_info():
            lines.append(item)
    except Exception:  # noqa: BLE001
        pass

    if not lines:
        return ""
    return "【用户的电脑】\n" + "\n".join(f"- {l}" for l in lines)
