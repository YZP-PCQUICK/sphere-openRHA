"""VMware 适配器：用 vmrun CLI 控制虚拟机。

为什么走 CLI 而不是 COM/GUI：
- `vmrun.exe` 是 VMware 官方命令行工具，稳定、有明确退出码
- 不需要开 GUI，锁屏也能用
- 命令都是幂等的（启动/停止/快照），不会因为界面状态不同而行为不一致

能力：
- 列出所有虚拟机、查看运行状态
- 启动/停止/挂起/重置
- 快照：创建、恢复、删除、列表
- 在虚拟机里跑命令（需要 VMware Tools）
- 复制文件进出虚拟机（需要 VMware Tools）
- 截屏（需要 VMware Tools）

注意：
- 虚拟机里的操作需要客户机装了 VMware Tools，没装只能用启停/快照
- 路径含空格要引号，这里统一用列表传参，不做 shell 拼接
"""
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_vmrun():
    """找 vmrun.exe。"""
    env = os.environ.get("VMRUN_EXE")
    cands = []
    if env:
        cands.append(env)
    cands += [
        r"F:\software\VMware\vmrun.exe",
        r"C:\Program Files (x86)\VMware\VMware Workstation\vmrun.exe",
        r"C:\Program Files\VMware\VMware Workstation\vmrun.exe",
    ]
    for c in cands:
        if c and Path(c).is_file():
            return Path(c)
    found = shutil.which("vmrun")
    return Path(found) if found else None


class VMwareError(Exception):
    pass


class VMware:
    """用 vmrun 控制虚拟机。"""

    name = "vmware"

    def __init__(self, cfg):
        self.cfg = cfg.get("vmware") or {}
        self.exe = find_vmrun()
        self.enabled = bool(self.cfg.get("enabled", True))
        self.timeout = int(self.cfg.get("timeout_s", 120))
        self.lock = threading.RLock()

    # ---------- 可用性 ----------

    def available(self):
        return bool(self.enabled and self.exe and self.exe.is_file())

    def status(self):
        if not self.enabled:
            return "VMware 已关闭"
        if not self.exe:
            return "找不到 vmrun.exe"
        running = self.list_running()
        n = len(running) if isinstance(running, list) else 0
        return f"VMware 可用（{self.exe}，运行中 {n} 台）"

    # ---------- 底层 ----------

    def _run(self, *args, timeout=None):
        """跑一条 vmrun 命令。返回 (成功?, 输出或错误)。"""
        if not self.available():
            return False, self.status()
        cmd = [str(self.exe)] + [str(a) for a in args]
        try:
            p = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout or self.timeout,
                creationflags=_NO_WINDOW,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            return False, f"超时（>{timeout or self.timeout}s）"
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{type(exc).__name__}: {str(exc)[:150]}"

        out = ((p.stdout or "") + (p.stderr or "")).strip()
        ok = p.returncode == 0
        return ok, out

    def _parse_list(self, text, prefix=""):
        """把 vmrun 的列表输出解析成字符串列表。"""
        rows = []
        for line in str(text or "").splitlines():
            line = line.strip()
            if not line:
                continue
            if prefix and not line.lower().startswith(prefix.lower()):
                continue
            if ":" in line and not line[1:2] == ":":
                # 形如 "Total running VMs: 2" 的统计行，跳过
                if re.match(r"^[A-Za-z ]+:\s*\d+\s*$", line):
                    continue
            rows.append(line)
        return rows

    # ---------- 查询 ----------

    def list_running(self):
        """正在运行的虚拟机路径列表。"""
        ok, out = self._run("list")
        if not ok:
            return []
        rows = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.lower().startswith("total running"):
                continue
            rows.append(line)
        return rows

    def list_all(self):
        """所有已注册的虚拟机。"""
        ok, out = self._run("list")
        if not ok:
            return []
        return self.list_running()

    def is_running(self, vmx):
        target = str(Path(str(vmx)).expanduser())
        for p in self.list_running():
            if Path(p).name.lower() == Path(target).name.lower():
                return True
        return False

    def list_snapshots(self, vmx):
        ok, out = self._run("listSnapshots", vmx)
        if not ok:
            return []
        rows = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.lower().startswith("total snapshots"):
                continue
            rows.append(line)
        return rows

    # ---------- 启停 ----------

    def start(self, vmx, gui=True, timeout_s=180):
        """启动虚拟机。gui=False 就是无界面（headless）启动。"""
        mode = "gui" if gui else "nogui"
        ok, out = self._run("start", vmx, mode, timeout=timeout_s)
        return ok, (out or "启动了")

    def stop(self, vmx, hard=False):
        """关机。hard=True 是直接断电（有丢数据风险）。"""
        return self._run("stop", vmx, "hard" if hard else "soft")

    def reset(self, vmx, hard=False):
        """重启。"""
        return self._run("reset", vmx, "hard" if hard else "soft")

    def suspend(self, vmx, hard=False):
        return self._run("suspend", vmx, "hard" if hard else "soft")

    def pause(self, vmx):
        return self._run("pause", vmx)

    def unpause(self, vmx):
        return self._run("unpause", vmx)

    # ---------- 快照 ----------

    def snapshot(self, vmx, name):
        """建快照。名字不能重复。"""
        return self._run("snapshot", vmx, str(name)[:60])

    def revert(self, vmx, name):
        """恢复到某个快照。"""
        return self._run("revertToSnapshot", vmx, str(name)[:60], timeout=240)

    def delete_snapshot(self, vmx, name):
        return self._run("deleteSnapshot", vmx, str(name)[:60])

    # ---------- 客户机内操作（需要 VMware Tools） ----------

    def run_in_guest(self, vmx, program, args=None, gui=False,
                     timeout_s=120):
        """在虚拟机里跑一个程序。

        需要客户机装了 VMware Tools。没装会报错。
        """
        user = str(self.cfg.get("guest_user") or "")
        pwd = str(self.cfg.get("guest_password") or "")

        cmd = ["-T", "ws"]
        # 只有给了用户名才传凭据，否则 vmrun 会报"缺少参数"
        if user:
            cmd += ["-gu", user, "-gp", pwd]

        cmd += ["runProgramInGuest", vmx, "-interactive"]
        if gui:
            cmd.append("-noWait")
        cmd.append(str(program))
        for a in (args or []):
            cmd.append(str(a))

        return self._run(*cmd, timeout=timeout_s)

    def copy_in(self, host_path, vmx, guest_path):
        """把宿主机文件复制进虚拟机。"""
        return self._run("copyFileFromHostToGuest", vmx,
                         host_path, guest_path)

    def copy_out(self, vmx, guest_path, host_path):
        return self._run("copyFileFromGuestToHost", vmx,
                         guest_path, host_path)

    def screenshot(self, vmx, host_path):
        """截虚拟机的屏幕。需要 Tools。"""
        return self._run("captureScreen", vmx, host_path)

    def list_processes(self, vmx):
        ok, out = self._run("listProcessesInGuest", vmx)
        if not ok:
            return []
        return [l.strip() for l in out.splitlines() if l.strip()]

    # ---------- 找虚拟机 ----------

    def find_vms(self, roots=None, limit=20):
        """在指定目录下找 .vmx 文件。"""
        found = []
        for root in roots or self.cfg.get("roots") or []:
            rp = Path(str(root)).expanduser()
            if not rp.is_dir():
                continue
            try:
                for p in rp.rglob("*.vmx"):
                    found.append(p)
                    if len(found) >= limit:
                        return found
            except OSError:
                continue
        return found
