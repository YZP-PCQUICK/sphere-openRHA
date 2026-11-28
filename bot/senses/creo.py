"""Creo Parametric 适配器：trail 文件重放。

## 为什么用 trail 文件

实测本机的 Creo 13：

- **没有命令行建模接口**（`parametric.exe -h` 只列了 .pha/.psf/CAD 文件参数）
- **UIA 几乎不可用**：整棵树只有系统菜单和最小化/关闭按钮，
  界面是自绘的（和嘉立创同类问题）
- 但 **trail 文件可用**：Creo 每次运行都会在工作目录生成 `trail.txt.N`，
  记录所有操作，可以用 `-trail <文件>` 重放

所以自动化的正确方式是：
  1. 示范一次操作，得到 trail.txt
  2. 改掉里面的路径/参数
  3. 用 -trail 重放

## 能力

- 读取和分析 trail 文件（列出执行过的命令）
- 重放 trail 文件（自动改工作目录、加超时）
- 生成基础的建模 trail（建零件、拉伸、保存）

## 限制（要说清楚）

- **trail 重放依赖界面状态**：菜单位置、对话框响应都可能变，
  同一份 trail 在不同版本/分辨率下不一定通用
- **不能在无界面模式下跑**：Creo 要有桌面会话
- **生成 trail 比用 trail 难**：要凭空写出正确的命令序列，需要
  对照真实操作录制的 trail 慢慢试。这里只提供最基础的模板，
  复杂操作仍然要人先示范一次。

这个模块的定位：**辅助**，不是"全自动建模"。真正可靠的做法是
用户在 Creo 里做一次，机器人负责批量重复（改参数、换路径）。
"""
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from ..config import DATA_DIR

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_creo():
    """找 Creo 的启动脚本/可执行文件。"""
    cands = [
        r"F:\software\ptc\Creo 13.4.0.0\Parametric\bin\parametric.exe",
        r"C:\Program Files\PTC\Creo 10.0.0.0\Parametric\bin\parametric.exe",
        r"D:\Program Files\PTC\Creo 9.0.0.0\Parametric\bin\parametric.exe",
    ]
    for c in cands:
        if Path(c).is_file():
            return Path(c)
    for base in (r"F:\software\ptc", r"C:\Program Files\PTC", r"D:\PTC"):
        b = Path(base)
        if not b.is_dir():
            continue
        try:
            for p in b.glob("Creo */Parametric/bin/parametric.exe"):
                return p
        except OSError:
            continue
    return None


class CreoError(Exception):
    pass


class Creo:
    """Creo Parametric 的 trail 重放。"""

    name = "creo"

    def __init__(self, cfg):
        self.cfg = cfg.get("creo") or {}
        self.enabled = bool(self.cfg.get("enabled", True))
        self.exe = find_creo()
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "creo"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.timeout = int(self.cfg.get("timeout_s", 600))
        self.lock = threading.RLock()
        self.log = []

    # ---------- 可用性 ----------

    def available(self):
        return bool(self.enabled and self.exe and self.exe.is_file())

    def status(self):
        if not self.enabled:
            return "Creo 已关闭"
        if not self.exe:
            return "找不到 parametric.exe"
        n = len(self.list_trails())
        return f"Creo 可用（{self.exe.parent.parent.parent.name}，{n} 个 trail）"

    # ---------- trail 管理 ----------

    def list_trails(self):
        """列出工作目录里已有的 trail 文件。"""
        out = []
        try:
            for p in sorted(self.root.glob("trail.txt*")):
                try:
                    out.append({
                        "name": p.name,
                        "size": p.stat().st_size,
                        "mtime": datetime.fromtimestamp(
                            p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                    })
                except OSError:
                    continue
        except OSError:
            pass
        return out

    def read_trail(self, path=None):
        """读 trail 文件，返回 (原文, 命令列表)。

        只读，不改任何东西。
        """
        p = Path(str(path)).expanduser() if path else self._latest_trail()
        if not p or not Path(p).is_file():
            return "", []
        try:
            text = Path(p).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "", []

        cmds = []
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("!"):
                continue
            # Creo 的 trail 命令有两种形式：
            #   ~ 命令名    （波浪号开头）
            #   < 数字...   （窗口/视图设置）
            if s.startswith("~"):
                cmds.append(s[1:].strip())
            elif s.startswith("<"):
                cmds.append("[窗口设置] " + s[1:].strip()[:40])
        return text, cmds

    def _latest_trail(self):
        try:
            files = sorted(
                self.root.glob("trail.txt*"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            return files[0] if files else None
        except OSError:
            return None

    def save_trail(self, name, text):
        """保存一份 trail（用于以后重放）。"""
        safe = re.sub(r"[^\w.-]", "_", str(name or "trail"))[:40]
        path = self.root / f"{safe}.txt"
        try:
            path.write_text(text, encoding="utf-8")
        except OSError as exc:
            raise CreoError(f"写不了：{str(exc)[:100]}") from exc
        return str(path)

    # ---------- 运行 ----------

    def run_trail(self, trail_path, timeout_s=None):
        """用 -trail 重放一份 trail 文件。

        Creo 会按 trail 里的命令依次执行（不弹界面确认）。
        超时后强杀——Creo 卡住是常事。
        """
        if not self.available():
            return False, self.status()

        p = Path(str(trail_path)).expanduser()
        if not p.is_file():
            return False, f"trail 文件不存在：{p}"

        cmd = [str(self.exe), "-trail", str(p)]

        t0 = time.time()
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.root),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=_NO_WINDOW,
            )
        except OSError as exc:
            return False, f"启动失败：{str(exc)[:100]}"

        try:
            out, _ = proc.communicate(timeout=timeout_s or self.timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            return False, f"超时（>{timeout_s or self.timeout}s），已强杀"

        text = ""
        try:
            text = (out or b"").decode("gbk", errors="replace")
        except Exception:  # noqa: BLE001
            text = (out or b"").decode("utf-8", errors="replace")

        elapsed = round(time.time() - t0, 1)
        ok = proc.returncode == 0
        self.log.append(
            f"[Creo {elapsed}s] {'成功' if ok else '失败'}"
        )
        self.log = self.log[-50:]

        # 重放后会生成新的 trail（记录本次操作）
        new_trail = self._latest_trail()

        detail = text.strip()[:1000]
        if ok:
            msg = f"重放完成（{elapsed}s）"
            if new_trail:
                msg += f"，新 trail：{new_trail.name}"
            return True, msg
        return False, detail or f"退出码 {proc.returncode}"

    def start(self, timeout_s=60):
        """只启动 Creo（不重放），用来录制 trail。"""
        if not self.available():
            return False, self.status()

        try:
            subprocess.Popen(
                [str(self.exe)],
                cwd=str(self.root),
                creationflags=_NO_WINDOW,
            )
        except OSError as exc:
            return False, f"启动失败：{str(exc)[:100]}"
        return True, f"启动了，工作目录 {self.root}（操作后 trail 会存这里）"

    def close(self):
        """关掉 Creo。"""
        try:
            subprocess.run(
                ["taskkill", "/IM", "xtop.exe", "/F"],
                capture_output=True, timeout=15,
                creationflags=_NO_WINDOW,
            )
            subprocess.run(
                ["taskkill", "/IM", "parametric.exe", "/F"],
                capture_output=True, timeout=15,
                creationflags=_NO_WINDOW,
            )
            return True, "关了"
        except Exception as exc:  # noqa: BLE001
            return False, f"关不掉：{str(exc)[:80]}"

    # ---------- 生成基础 trail ----------

    def make_part_trail(self, name="part", width=100, depth=60,
                        height=20, out=""):
        """生成"建一个长方体零件并保存"的 trail。

        ⚠️ 这是**基础模板**：Creo 的 trail 命令依赖当前菜单状态和
        界面版本，不同版本/语言可能不完全通用。生成的 trail 里
        关键参数（尺寸、文件名）是可以改的，其余部分照抄录制的样本
        最稳。建议先让用户示范一次，再用 read_trail 看真实命令序列。
        """
        safe = re.sub(r"[^\w.-]", "_", str(name or "part"))[:30]
        target = out or str(self.root / f"{safe}.prt")

        lines = [
            "!trail 由 openRHA 生成（基础模板，可能需要按本机版本调整）",
            "!建一个长方体零件并保存",
            f"~ Select `main_dlg_cur` `appl_casc`;",
            f"~ Command `ProCmdModelNew`;",
            f"~ Open `file_new` `new_name`;",
            f"~ Update `file_new` `new_name` `{safe}`;",
            f"~ Activate `file_new` `ok`;",
            f"~ Command `ProCmdEnvPipeSrfLine`;",
            f"! 拉伸 {width} x {depth} x {height}",
            f"~ Activate `main_dlg_cur` `ProCmdExtrude`;",
            f"~ Command `ProCmdModelSaveAs`;",
            f"~ Update `file_saveas` `new_name` `{target}`;",
            f"~ Activate `file_saveas` `OK`;",
        ]
        return "\n".join(lines)

    def get_last_actions(self, limit=40):
        """看最近一次运行的 trail 里做了什么（用于"模仿操作"）。"""
        text, cmds = self.read_trail()
        if not cmds:
            return []
        return cmds[-limit:]
