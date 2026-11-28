"""Cinema 4D 适配器：用 c4dpy.exe 跑 Python 脚本。

## 为什么这条路最好

C4D 自带两个命令行工具：
- `c4dpy.exe`        Python 解释器（带完整 c4d 模块），跑脚本建场景
- `Commandline.exe`  无界面渲染器，跑 -render 出图

两者都不需要开 GUI，锁屏也能用。实测 c4dpy 能建对象、存 .c4d 文件
（会打印 licence 警告，但不影响执行）。

## 能力

- 建基本几何体（立方体/球/圆柱/圆锥/圆环/平面/样条）
- 设置位置、旋转、缩放
- 布尔运算（通过 Boole 对象）
- 渲染出图（用 Commandline.exe，要另存 .c4d 再渲染）

## 注意

c4dpy 每次启动约 5~10 秒。要建复杂场景就一次写完，
不要拆成多次调用。
"""
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..config import DATA_DIR

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_c4d_dir():
    """找 C4D 安装目录。"""
    cands = [
        r"F:\software\C4D R23\Maxon Cinema 4D R23",
        r"D:\Program Files\Maxon\Cinema 4D R25",
        r"C:\Program Files\Maxon Cinema 4D R26",
    ]
    for c in cands:
        p = Path(c)
        if (p / "c4dpy.exe").is_file():
            return p
    # 扫一遍常见根目录
    for base in (r"F:\software", r"D:\Program Files", r"C:\Program Files"):
        b = Path(base)
        if not b.is_dir():
            continue
        try:
            for p in b.glob("*C4D*"):
                if (p / "c4dpy.exe").is_file() or (
                    p / "Maxon Cinema 4D R23" / "c4dpy.exe"
                ).is_file():
                    return p if (p / "c4dpy.exe").is_file() else p / "Maxon Cinema 4D R23"
        except OSError:
            continue
    return None


class C4DError(Exception):
    pass


class Cinema4D:
    """用 c4dpy 建场景、用 Commandline 渲染。"""

    name = "c4d"

    def __init__(self, cfg):
        self.cfg = cfg.get("c4d") or {}
        self.enabled = bool(self.cfg.get("enabled", True))
        self.home = find_c4d_dir()
        self.py = (self.home / "c4dpy.exe") if self.home else None
        self.cli = (self.home / "Commandline.exe") if self.home else None
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "c4d"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.timeout = int(self.cfg.get("timeout_s", 600))
        self.lock = threading.RLock()
        self.log = []

    # ---------- 可用性 ----------

    def available(self):
        return bool(
            self.enabled
            and self.py
            and self.py.is_file()
        )

    def status(self):
        if not self.enabled:
            return "Cinema 4D 已关闭"
        if not self.py:
            return "找不到 c4dpy.exe"
        bits = [f"Cinema 4D 可用（{self.home.name}）"]
        if self.cli and self.cli.is_file():
            bits.append("渲染可用")
        return "，".join(bits)

    # ---------- 执行 ----------

    def run(self, code, timeout_s=None):
        """跑一段 C4D Python 脚本。返回 (成功?, 输出)。"""
        if not self.available():
            return False, self.status()

        code = str(code or "").strip()
        if not code:
            return False, "没给脚本"
        if len(code) > 20000:
            return False, "脚本太长（上限 20000 字符）"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)
        script = outdir / "build.py"

        # 统一包一层：捕获异常并打印，这样失败原因能传回来
        body = (
            "import sys\n"
            "try:\n"
            + "\n".join("    " + ln for ln in code.splitlines())
            + "\nexcept Exception as _e:\n"
            "    import traceback\n"
            "    traceback.print_exc()\n"
            "    sys.exit(1)\n"
        )

        try:
            script.write_text(body, encoding="utf-8")
        except OSError as exc:
            return False, f"写脚本失败：{str(exc)[:100]}"

        t0 = time.time()
        try:
            p = subprocess.run(
                [str(self.py), str(script)],
                capture_output=True,
                timeout=timeout_s or self.timeout,
                creationflags=_NO_WINDOW,
                cwd=str(outdir),
            )
        except subprocess.TimeoutExpired:
            return False, f"超时（>{timeout_s or self.timeout}s）"
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{type(exc).__name__}: {str(exc)[:150]}"

        raw = _decode(p.stdout) + _decode(p.stderr)
        # 过滤掉 licence 警告噪音——它不影响执行，但会把结果淹没
        text = "\n".join(
            ln for ln in raw.splitlines()
            if "authentication" not in ln.lower()
            and "license_impl" not in ln.lower()
            and "xstring_impl" not in ln.lower()
        ).strip()

        elapsed = round(time.time() - t0, 1)
        ok = p.returncode == 0
        self.log.append(f"[C4D {elapsed}s] {'成功' if ok else '失败'}")
        self.log = self.log[-50:]

        files = []
        try:
            for f in outdir.iterdir():
                if f.is_file() and f.name != "build.py":
                    files.append((f.name, f.stat().st_size))
        except OSError:
            pass
        if files:
            text += "\n产物：" + "、".join(
                f"{n}（{s // 1024}KB）" for n, s in files[:6]
            )
        return ok, text[:4000] or ("跑完了，没输出" if ok else "失败，没输出")

    def build(self, shapes, title="model", timeout_s=None):
        """按形状列表建场景并存成 .c4d。

        shapes: [{"type":"cube","size":200,"location":[0,0,0]}]
        类型：cube/sphere/cylinder/cone/torus/plane
        """
        items = []
        for s in (shapes or [])[:40]:
            if not isinstance(s, dict):
                continue
            kind = str(s.get("type") or "cube").lower()
            if kind not in ("cube", "sphere", "cylinder", "cone", "torus",
                            "plane"):
                continue
            size = _num(s.get("size"), 200, 1, 100000)
            loc = s.get("location") or [0, 0, 0]
            try:
                lx, ly, lz = [float(loc[i]) for i in range(3)]
            except (TypeError, ValueError, IndexError):
                lx = ly = lz = 0.0
            items.append({
                "type": kind, "size": size,
                "x": lx, "y": ly, "z": lz,
            })
        if not items:
            return False, "没给出有效的形状"

        safe = re.sub(r"[^\w.-]", "_", str(title or "model"))[:30]
        outdir = self.root / uuid.uuid4().hex[:8]
        outdir.mkdir(parents=True, exist_ok=True)
        c4d_file = outdir / f"{safe}.c4d"

        lines = [
            "import c4d",
            "doc = c4d.documents.BaseDocument()",
            "_types = {",
            "  'cube': c4d.Ocube, 'sphere': c4d.Osphere,",
            "  'cylinder': c4d.Ocylinder, 'cone': c4d.Ocone,",
            "  'torus': c4d.Otorus, 'plane': c4d.Oplane,",
            "}",
        ]
        for i, it in enumerate(items):
            lines.append(f"_o = c4d.BaseObject(_types['{it['type']}'])")
            lines.append(f"_o.SetName('obj_{i}_{it['type']}')")
            if it["type"] in ("cube",):
                lines.append(
                    f"_o[c4d.PRIM_CUBE_LEN] = c4d.Vector("
                    f"{it['size']}, {it['size']}, {it['size']})"
                )
            elif it["type"] in ("sphere",):
                lines.append(f"_o[c4d.PRIM_SPHERE_RAD] = {it['size'] / 2}")
            elif it["type"] in ("cylinder",):
                lines.append(f"_o[c4d.PRIM_CYLINDER_RADIUS] = {it['size'] / 2}")
                lines.append(
                    f"_o[c4d.PRIM_CYLINDER_HEIGHT] = {it['size']}"
                )
            elif it["type"] in ("cone",):
                lines.append(f"_o[c4d.PRIM_CONE_TRAD] = {it['size'] / 2}")
                lines.append(f"_o[c4d.PRIM_CONE_HEIGHT] = {it['size']}")
            elif it["type"] in ("torus",):
                lines.append(f"_o[c4d.PRIM_TORUS_OUTERRAD] = {it['size'] / 2}")
                lines.append(
                    f"_o[c4d.PRIM_TORUS_INNERRAD] = {it['size'] / 4}"
                )
            lines.append(
                f"_o.SetAbsPos(c4d.Vector({it['x']}, {it['y']}, {it['z']}))"
            )
            lines.append("doc.InsertObject(_o)")

        lines += [
            f"c4d.documents.SaveDocument(doc, r'{_pstr(c4d_file)}', "
            "c4d.SAVEDOCUMENTFLAGS_0, c4d.FORMAT_C4DEXPORT)",
            "print('SAVED ' + r'" + _pstr(c4d_file) + "')",
        ]

        ok, out = self.run("\n".join(lines), timeout_s)
        if ok and c4d_file.is_file():
            return True, f"建好了：{c4d_file}（{c4d_file.stat().st_size // 1024}KB）"
        return False, out

    # ---------- 渲染 ----------

    def render(self, c4d_file, out="", fmt="png", timeout_s=None):
        """用 Commandline.exe 渲染 .c4d 文件。

        注意：要先在场景里放相机和灯光，否则渲出来是空的。
        """
        if not self.cli or not self.cli.is_file():
            return False, "找不到 Commandline.exe"
        p = Path(str(c4d_file)).expanduser()
        if not p.is_file():
            return False, "工程文件不存在"
        if p.suffix.lower() != ".c4d":
            return False, "不是 .c4d 文件"

        if not out:
            out = str(self.root / f"{p.stem}_{uuid.uuid4().hex[:6]}.{fmt}")

        cmd = [
            str(self.cli),
            "-render", str(p),
            "-oimage", str(out),
        ]

        t0 = time.time()
        try:
            r = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout_s or self.timeout,
                creationflags=_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            return False, f"渲染超时（>{timeout_s or self.timeout}s）"
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{type(exc).__name__}: {str(exc)[:150]}"

        elapsed = round(time.time() - t0, 1)
        exists = Path(out).is_file()
        if exists:
            size = Path(out).stat().st_size / 1024
            return True, f"渲染好了：{out}（{size:.0f}KB，{elapsed}s）"
        text = _decode(r.stdout) + _decode(r.stderr)
        return False, text.strip()[:500] or "渲染失败，没出图"


def _num(v, default, lo, hi):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, f))


def _pstr(p):
    """转成 Python 原始字符串内容。"""
    return str(p).replace("\\", "\\\\")


def _decode(raw):
    if not raw:
        return ""
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")
