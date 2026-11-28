"""远程桌面（mstsc）适配器：连自己的服务器。

能力：
- 生成 .rdp 连接文件（记住地址、用户名、分辨率、网关等）
- 启动连接（可最小化 / 全屏 / 指定尺寸）
- 列出、打开已有的 .rdp
- 连接后截图（用统一截图）

限制（要说清楚）：
- **mstsc 没有"自动化 API"**——它是 GUI 程序，连上以后里面的事
  （点哪个按钮、跑什么命令）只能用键鼠模拟。
- 密码不能直接写进 .rdp 明文传递（Windows 会忽略），
  要么勾选"记住凭据"，要么连上后手动输。
- 连接状态没有可靠的接口能查，只能看进程在不在。

所以这里做的是"把连接这件事自动化"——省掉找地址、填参数、记配置，
连上之后的操作仍然靠 gui 模块的键鼠。
"""
import os
import re
import subprocess
import threading
from pathlib import Path

from ..config import DATA_DIR

_NO_WINDOW = 0      # mstsc 需要显示窗口，不能设 CREATE_NO_WINDOW

_RDP_TEMPLATE = """screen mode id:i:{screen_mode}
use multimon:i:0
desktopwidth:i:{width}
desktopheight:i:{height}
session bpp:i:32
winposstr:s:0,3,0,0,{width},{height}
compression:i:1
keyboardhook:i:2
audiocapturemode:i:0
videoplaybackmode:i:1
connection type:i:7
networkautodetect:i:1
bandwidthautodetect:i:1
displayconnectionbar:i:1
enableworkspacereconnect:i:0
disable wallpaper:i:0
allow font smoothing:i:1
allow desktop composition:i:1
disable full window drag:i:1
disable menu anims:i:1
disable themes:i:0
disable cursor setting:i:0
bitmapcachepersistenable:i:1
full address:s:{host}
audiomode:i:0
redirectprinters:i:1
redirectcomports:i:0
redirectsmartcards:i:1
redirectclipboard:i:1
redirectposdevices:i:0
autoreconnection enabled:i:1
authentication level:i:2
prompt for credentials:i:0
negotiate security layer:i:1
remoteapplicationmode:i:0
alternate shell:s:
shell working directory:s:
gatewayhostname:s:
gatewayusagemethod:i:4
gatewaycredentialssource:i:4
gatewayprofileusagemethod:i:0
promptcredentialonce:i:1
use redirection server name:i:0
rdgiskdcproxy:i:0
kdcproxyname:s:
drivestoredirect:s:
"""


class RemoteDesktop:
    """远程桌面连接管理。"""

    name = "rdp"

    def __init__(self, cfg):
        self.cfg = cfg.get("rdp") or {}
        self.enabled = bool(self.cfg.get("enabled", True))
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "rdp"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._known = []      # 启动过的进程

    # ---------- 可用性 ----------

    def available(self):
        return bool(self.enabled and Path(_mstsc()).is_file())

    def status(self):
        if not self.enabled:
            return "远程桌面已关闭"
        if not Path(_mstsc()).is_file():
            return "找不到 mstsc.exe"
        n = len(self.running())
        if n:
            return f"远程桌面可用（{n} 个连接在跑）"
        return "远程桌面可用"

    # ---------- 连接文件 ----------

    def make_profile(self, name, host, username="", width=1920, height=1080,
                     fullscreen=False):
        """生成一个 .rdp 连接文件，返回路径。

        参数存成文件的好处：下次连同一个服务器不用再填一遍。
        """
        if not host:
            return None, "要连接的地址没给"
        safe = re.sub(r"[^\w.-]", "_", str(name or host))[:40]
        path = self.root / f"{safe}.rdp"

        content = _RDP_TEMPLATE.format(
            host=str(host),
            width=int(width),
            height=int(height),
            screen_mode=2 if fullscreen else 1,   # 2=全屏 1=窗口
        )
        if username:
            # .rdp 里的 username 只是"预填"，密码不会写这里
            content += f"username:s:{username}\n"

        try:
            path.write_text(content, encoding="utf-8-sig")
        except OSError as exc:
            return None, f"写不了连接文件：{str(exc)[:100]}"
        return str(path), f"连接文件：{path.name}"

    # ---------- 连接 ----------

    def connect(self, host="", path="", width=0, height=0, fullscreen=False):
        """发起远程桌面连接。

        两种用法：
          connect(host="1.2.3.4", width=1600, height=900)
          connect(path="D:/x/myserver.rdp")
        """
        if not self.available():
            return False, self.status()

        exe = _mstsc()

        if path:
            p = Path(str(path)).expanduser()
            if not p.is_file():
                return False, "连接文件不存在"
            args = [exe, str(p)]
            if fullscreen:
                args += ["/f"]
        else:
            if not host:
                return False, "没给地址"
            args = [exe, f"/v:{host}"]
            if width and height:
                args += [f"/w:{int(width)}", f"/h:{int(height)}"]
            if fullscreen:
                args.append("/f")

        try:
            p = subprocess.Popen(args)
        except OSError as exc:
            return False, f"启动失败：{str(exc)[:100]}"

        with self.lock:
            self._known.append(p)

        # mstsc 起来后会弹出凭据框（如果没记住），这里只负责启动
        return True, f"已发起连接（PID {p.pid}）"

    def running(self):
        """当前在跑的 mstsc 进程。"""
        out = []
        try:
            r = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq mstsc.exe", "/FO", "CSV",
                 "/NH"],
                capture_output=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                encoding="utf-8",
                errors="replace",
            )
            for line in (r.stdout or "").splitlines():
                if "mstsc.exe" in line.lower():
                    parts = [x.strip('"') for x in line.split('","')]
                    out.append(parts[0].strip('"'))
        except Exception:  # noqa: BLE001
            pass
        return out

    def disconnect_all(self):
        """断开所有远程桌面连接。"""
        n = 0
        try:
            r = subprocess.run(
                ["taskkill", "/IM", "mstsc.exe", "/F"],
                capture_output=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0:
                n = len(self.running()) or 1
        except Exception:  # noqa: BLE001
            pass
        with self.lock:
            self._known.clear()
        return True, f"断开了 {n} 个连接"

    # ---------- 常用操作 ----------

    def list_profiles(self):
        """列出已保存的连接文件。"""
        out = []
        try:
            for p in sorted(self.root.glob("*.rdp")):
                info = {"name": p.stem, "path": str(p)}
                try:
                    txt = p.read_text(encoding="utf-8-sig",
                                      errors="replace")
                    m = re.search(r"full address:s:(.+)", txt)
                    if m:
                        info["host"] = m.group(1).strip()
                except OSError:
                    pass
                out.append(info)
        except OSError:
            pass
        return out

    def save_host(self, name, host, username="", width=1920, height=1080):
        """保存一个常用连接。"""
        return self.make_profile(name, host, username, width, height)


def _mstsc():
    """mstsc.exe 路径。"""
    windir = os.environ.get("WINDIR") or r"C:\Windows"
    return str(Path(windir) / "System32" / "mstsc.exe")
