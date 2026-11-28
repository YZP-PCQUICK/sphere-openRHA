"""MATLAB 适配器：用 `matlab -batch` 跑脚本。

## 为什么不用 Python 引擎

MATLAB R2020a 的 `matlab.engine` 只支持 Python 2.7 / 3.6 / 3.7，
本机是 3.12，装不上（实测报 "supports Python version 2.7, 3.6, and 3.7"）。

## 所以走 -batch

`matlab -batch "命令"` 是 R2019a 起提供的无界面批处理模式：
- 不弹窗口、不需要 GUI
- 退出码反映成败（0=成功）
- stdout 就是结果，可以直接抓
- 能调完整 MATLAB，包括工具箱

比引擎差的地方：每次调用要启动 MATLAB（约 15~30 秒），
不能保持工作区。对"跑一段分析"够用；要反复交互就写成一个大脚本一次跑完。

## 安全

脚本内容由模型给，但**不直接拼进命令行**——写进临时 .m 文件再 run()，
避免命令注入（模型写出引号、分号就把命令拆了）。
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


def find_matlab():
    """找 matlab.exe。"""
    env = os.environ.get("MATLAB_EXE")
    cands = []
    if env:
        cands.append(env)
    cands += [
        r"D:\Program Files\Polyspace\R2020a\bin\matlab.exe",
        r"C:\Program Files\MATLAB\R2024b\bin\matlab.exe",
        r"C:\Program Files\MATLAB\R2023b\bin\matlab.exe",
        r"C:\Program Files\MATLAB\R2022b\bin\matlab.exe",
    ]
    for c in cands:
        if c and Path(c).is_file():
            return Path(c)
    # 看 PATH
    import shutil

    found = shutil.which("matlab")
    return Path(found) if found else None


class MatlabError(Exception):
    pass


class Matlab:
    """跑 MATLAB 脚本。"""

    name = "matlab"

    def __init__(self, cfg):
        self.cfg = cfg.get("matlab") or {}
        self.exe = find_matlab()
        self.enabled = bool(self.cfg.get("enabled", True))
        self.timeout = int(self.cfg.get("timeout_s", 300))
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "matlab"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.log = []

    # ---------- 可用性 ----------

    def available(self):
        return bool(self.enabled and self.exe and self.exe.is_file())

    def status(self):
        if not self.enabled:
            return "MATLAB 已关闭"
        if not self.exe:
            return "找不到 matlab.exe"
        return f"MATLAB 可用（{self.exe.parent.parent.name}）"

    # ---------- 执行 ----------

    def run(self, code, timeout_s=None):
        """跑一段 MATLAB 代码，返回 (成功?, 输出)。

        code 会写进临时 .m 文件再 run()，不拼进命令行——
        模型写的代码里有引号、分号的话，直接拼会被 shell 拆开。
        """
        if not self.available():
            return False, self.status()

        code = str(code or "").strip()
        if not code:
            return False, "没给代码"
        if len(code) > 20000:
            return False, "代码太长了（上限 20000 字符）"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)
        script = outdir / "matlab_script.m"

        # 统一的收尾：把工作目录切到任务目录，方便存文件
        body = (
            "try\n"
            f"  cd('{_mstr(outdir)}');\n"
            + _indent(code)
            + "\ncatch ME\n"
            "  fprintf(2, 'ERROR: %s\\n', ME.message);\n"
            "  exit(1);\n"
            "end\n"
            "exit(0);\n"
        )

        try:
            script.write_text(body, encoding="utf-8")
        except OSError as exc:
            return False, f"写脚本失败：{str(exc)[:100]}"

        # 注意：不能用 run('xxx.m') —— run 是 MATLAB 内置命令，
        # 和文件同名时会报"尝试将 SCRIPT run 作为函数执行"。
        # 正确做法是 cd 到目录后直接执行脚本名（不带 .m）。
        cmd = [
            str(self.exe),
            "-batch",
            f"cd('{_mstr(outdir)}'); matlab_script",
        ]
        t0 = time.time()
        try:
            p = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout_s or self.timeout,
                creationflags=_NO_WINDOW,
                cwd=str(outdir),
            )
        except subprocess.TimeoutExpired:
            return False, f"超时（>{timeout_s or self.timeout}s）"
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{type(exc).__name__}: {str(exc)[:150]}"

        out = _decode(p.stdout) + _decode(p.stderr)
        elapsed = round(time.time() - t0, 1)
        ok = p.returncode == 0

        line = f"[MATLAB {elapsed}s] {'成功' if ok else '失败'}"
        self.log.append(line)
        self.log = self.log[-50:]

        # 把任务目录里的产物列出来，方便上层决定要不要发文件
        files = []
        try:
            for f in outdir.iterdir():
                if f.is_file() and f.name != "matlab_script.m":
                    files.append({"name": f.name, "size": f.stat().st_size})
        except OSError:
            pass
        if files:
            out += "\n\n产物：" + "、".join(
                f"{x['name']}（{x['size'] // 1024}KB）" for x in files[:8]
            )
        return ok, out.strip()[:6000] or ("跑完了，没输出" if ok else "失败，没输出")

    def eval_expr(self, expr):
        """算一个表达式的值（轻量版，给简单计算用）。"""
        if not self.available():
            return False, self.status()
        e = str(expr or "").strip()
        if not e:
            return False, "没给表达式"
        if len(e) > 2000:
            return False, "表达式太长"
        return self.run(f"disp({e});")

    # ---------- 常用分析 ----------

    def analyze(self, data, kind="stats"):
        """对一组数做常用分析。

        kind:
          stats  均值/中位数/标准差/最值
          fft    频谱
          hist   直方图数据
        """
        nums = []
        for v in (data or [])[:10000]:
            try:
                nums.append(float(v))
            except (TypeError, ValueError):
                continue
        if not nums:
            return False, "没有有效数字"

        vec = "[" + " ".join(f"{x:.10g}" for x in nums) + "]"

        if kind == "stats":
            code = (
                f"x = {vec};\n"
                "fprintf('n=%d\\n', numel(x));\n"
                "fprintf('mean=%.6f\\n', mean(x));\n"
                "fprintf('median=%.6f\\n', median(x));\n"
                "fprintf('std=%.6f\\n', std(x));\n"
                "fprintf('min=%.6f\\n', min(x));\n"
                "fprintf('max=%.6f\\n', max(x));\n"
                "fprintf('sum=%.6f\\n', sum(x));\n"
            )
        elif kind == "fft":
            code = (
                f"x = {vec};\n"
                "Y = abs(fft(x));\n"
                "Y = Y(1:floor(numel(Y)/2));\n"
                "[pk, idx] = max(Y);\n"
                "fprintf('峰值幅值=%.6f 位置=%d\\n', pk, idx);\n"
                "fprintf('频谱点数=%d\\n', numel(Y));\n"
            )
        elif kind == "hist":
            code = (
                f"x = {vec};\n"
                "[c, e] = histcounts(x, 10);\n"
                "for i=1:numel(c)\n"
                "  fprintf('%.4f-%.4f: %d\\n', e(i), e(i+1), c(i));\n"
                "end\n"
            )
        else:
            return False, f"不认识的分析类型：{kind}"

        return self.run(code)


def _mstr(p):
    """MATLAB 字符串里的路径：反斜杠要转义，单引号要写两个。"""
    return str(p).replace("\\", "/").replace("'", "''")


def _indent(code):
    return "\n".join("  " + ln for ln in str(code).splitlines())


def _decode(raw):
    """MATLAB 输出解码。Windows 下可能是 UTF-8 也可能是 GBK。"""
    if not raw:
        return ""
    # **已经是 str 就原样返回。** 正常路径传进来的是 subprocess 的
    # bytes（text=False），但如果哪天改成 text=True，这里会抛
    # `AttributeError: 'str' object has no attribute 'decode'`，
    # 而它藏在输出解析中间，报出来很难查。多一行保护不亏。
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")
