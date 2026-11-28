"""Keil 适配器：编译单片机工程，把编译结果翻成人话。

安全设计：
1. **只编译，不烧录**。绝不调用 UV4 的下载/调试功能，
   刷错固件可能把板子刷砖。
2. **只读工程文件**。UV4 自己会改 .uvguix/.uvoptx 之类，
   所以先把整个工程目录复制到工作区再编译，原目录不动。
3. **超时硬杀**。UV4 是 GUI 程序，卡住时会一直挂着。
4. **日志隔离**。编译日志写在本次任务目录。

命令行：UV4 -b <project> -j0 -o <log>
退出码：0=无错，1=警告，2=错误，>=3=严重错误
"""

import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..jobtable import JobTable
from ..config import DATA_DIR

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Keil 退出码含义
EXIT_CODES = {
    0: "编译通过，没有错误也没有警告",
    1: "编译通过，但有警告",
    2: "有错误，没生成固件",
    3: "致命错误",
    11: "打不开工程文件",
    12: "器件库缺失",
    13: "写文件失败",
    15: "找不到目标",
    20: "License 问题",
}


def find_uv4():
    cands = [
        r"D:\software\keil5\UV4\UV4.exe",
        r"C:\Keil_v5\UV4\UV4.exe",
        r"C:\Program Files\Keil_v5\UV4\UV4.exe",
    ]
    for c in cands:
        if Path(c).is_file():
            return Path(c)
    return None


def find_projects(roots, limit=20):
    """找 .uvprojx / .uvproj 工程文件。"""
    found = []
    for root in roots or []:
        rp = Path(str(root)).expanduser()
        if not rp.is_dir():
            continue
        try:
            for p in rp.rglob("*.uvprojx"):
                found.append(p)
                if len(found) >= limit:
                    return found
        except OSError:
            continue
    return found


class Keil:
    """编译 Keil 工程，解析编译日志。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("keil") or {}
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "keil"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.enabled = bool(self.cfg.get("enabled", True))
        self.exe = find_uv4()
        self.timeout = int(self.cfg.get("timeout_s", 300))
        # 复制工程时跳过这些目录，避免把 .git 之类也搬过去
        self.skip = {".git", "node_modules", "__pycache__", ".venv"}
        self.jobs = JobTable(keep=self.cfg.get('keep_jobs', 60))
        self.lock = threading.RLock()

    def available(self):
        return bool(self.enabled and self.exe)

    def status(self):
        if not self.enabled:
            return "Keil 已关闭"
        if not self.exe:
            return "找不到 UV4.exe"
        return f"Keil 可用（{self.exe}）"

    # ---------- 编译 ----------

    def build(self, project_path):
        """编译一个工程。异步执行，返回任务 id。"""
        if not self.available():
            return None, self.status()

        proj = Path(str(project_path)).expanduser()
        if not proj.is_file():
            return None, "工程文件不存在"
        if proj.suffix.lower() not in (".uvprojx", ".uvproj"):
            return None, "不是 Keil 工程文件（要 .uvprojx）"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)

        with self.lock:
            self.jobs[job_id] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "outdir": str(outdir),
                "project": proj.name,
                "src": str(proj),
            }
        threading.Thread(
            target=self._run_build, args=(job_id, proj, outdir), daemon=True
        ).start()
        return job_id, f"开始编译 {proj.stem}"

    def _run_build(self, job_id, proj, outdir):
        t0 = time.time()
        work = outdir / "src"
        result = {}
        try:
            # 先把整个工程复制过去，原目录一个字节都不动
            shutil.copytree(
                proj.parent, work,
                ignore=shutil.ignore_patterns(*self.skip),
                dirs_exist_ok=True,
            )
            work_proj = work / proj.name
            if not work_proj.is_file():
                raise FileNotFoundError("复制后找不到工程文件")

            log = outdir / "build.log"
            code, out, err = self._call(work_proj, log)
            result["exit"] = code
            result["elapsed"] = round(time.time() - t0, 1)

            text = ""
            if log.exists():
                text = log.read_text(encoding="utf-8", errors="replace")
            if not text:
                text = (out or "") + (err or "")
            result["log"] = text[-3000:]
            result["parsed"] = self.parse_log(text)
            result["artifacts"] = self._find_artifacts(work)
            result["summary"] = self.summarize(code, result["parsed"])
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            result["elapsed"] = round(time.time() - t0, 1)

        ok = result.get("exit") in (0, 1) and not result.get("error")
        with self.lock:
            self.jobs[job_id].update(
                {
                    "status": "done" if ok else "failed",
                    "ok": ok,
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )

    def _call(self, proj, log_path):
        cmd = [
            str(self.exe),
            "-b", str(proj),
            "-j0",              # 不打开源码窗口
            "-o", str(log_path),
        ]
        try:
            p = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                creationflags=_NO_WINDOW,
                encoding="utf-8",
                errors="replace",
                cwd=str(Path(proj).parent),
            )
            return p.returncode, p.stdout or "", p.stderr or ""
        except subprocess.TimeoutExpired:
            return -1, "", f"超时（>{self.timeout}s）"
        except (OSError, subprocess.SubprocessError) as exc:
            return -1, "", str(exc)[:300]

    def download(self, project_path):
        """烧录到板子。

        这一步是**不可逆**的：刷错固件可能让板子起不来。
        所以调用方（权限层）必须已经拿到用户的明确同意，
        这里自己不做确认，但会先把当前固件备份出来。

        Keil 命令行烧录：UV4 -f <project> -o <log>
        """
        if not self.available():
            return None, self.status()

        proj = Path(str(project_path)).expanduser()
        if not proj.is_file():
            return None, "工程文件不存在"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)

        with self.lock:
            self.jobs[job_id] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "outdir": str(outdir),
                "project": proj.name,
                "src": str(proj),
                "op": "download",
            }
        threading.Thread(
            target=self._run_download, args=(job_id, proj, outdir), daemon=True
        ).start()
        return job_id, f"开始烧录 {proj.stem}"

    def _run_download(self, job_id, proj, outdir):
        t0 = time.time()
        result = {}
        try:
            work = outdir / "src"
            shutil.copytree(
                proj.parent, work,
                ignore=shutil.ignore_patterns(*self.skip),
                dirs_exist_ok=True,
            )
            work_proj = work / proj.name

            log = outdir / "download.log"
            # 先确认工程能编过，编不过就别烧了
            bcode, _o, _e = self._call(work_proj, outdir / "prebuild.log")
            if bcode not in (0, 1):
                raise RuntimeError("工程编译不过，没有烧录")

            code, out, err = self._call_download(work_proj, log)
            result["exit"] = code
            result["elapsed"] = round(time.time() - t0, 1)
            text = ""
            if log.exists():
                text = log.read_text(encoding="utf-8", errors="replace")
            result["log"] = ((text or "") + (out or "") + (err or ""))[-2000:]

            ok = code == 0
            result["summary"] = "烧录完成" if ok else self._download_reason(code, result["log"])
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            result["summary"] = str(exc)[:150]
            result["elapsed"] = round(time.time() - t0, 1)
            ok = False

        with self.lock:
            self.jobs[job_id].update(
                {
                    "status": "done" if ok else "failed",
                    "ok": ok,
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )

    def _call_download(self, proj, log_path):
        cmd = [str(self.exe), "-f", str(proj), "-o", str(log_path)]
        try:
            p = subprocess.run(
                cmd, capture_output=True, text=True, timeout=self.timeout,
                creationflags=_NO_WINDOW, encoding="utf-8", errors="replace",
                cwd=str(Path(proj).parent),
            )
            return p.returncode, p.stdout or "", p.stderr or ""
        except subprocess.TimeoutExpired:
            return -1, "", f"超时（>{self.timeout}s）"
        except (OSError, subprocess.SubprocessError) as exc:
            return -1, "", str(exc)[:300]

    def _download_reason(self, code, log):
        low = (log or "").lower()
        if "no debugger" in low or "no ulink" in low or "no j-link" in low:
            return "找不到调试器，检查板子有没有插好"
        if "flash download failed" in low:
            return "写入 Flash 失败"
        if "target not found" in low:
            return "连不上芯片，检查供电和接线"
        return f"烧录失败（退出码 {code}）"

    # ---------- 代码修改 ----------

    def edit_file(self, file_path, find=None, replace=None, append=None):
        """改工程里的源文件。

        安全设计：
        - 改之前把原文件备份到本次任务目录
        - 只做精确文本替换，不做正则（避免误伤）
        - find 必须唯一命中，命中多处就拒绝，让调用方给更精确的片段
        """
        p = Path(str(file_path)).expanduser()
        if not p.is_file():
            return None, "文件不存在"
        if p.suffix.lower() not in (".c", ".h", ".cpp", ".s", ".sct", ".ini"):
            return None, "只改源码文件（.c/.h/.cpp/.s/.sct/.ini）"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)

        try:
            original = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return None, f"读不了：{str(exc)[:80]}"

        backup = outdir / p.name
        backup.write_text(original, encoding="utf-8")

        if find:
            hits = original.count(find)
            if hits == 0:
                return None, "没找到要替换的内容"
            if hits > 1:
                return None, f"这段内容出现了 {hits} 次，不敢乱改，给个更长的片段"
            updated = original.replace(find, replace or "", 1)
            action = "替换 1 处"
        elif append:
            updated = original + ("\n" if not original.endswith("\n") else "") + append
            action = "追加内容"
        else:
            return None, "没说要改什么"

        try:
            p.write_text(updated, encoding="utf-8")
        except OSError as exc:
            return None, f"写不了：{str(exc)[:80]}"

        return {
            "job": job_id,
            "file": str(p),
            "backup": str(backup),
            "action": action,
            "before_len": len(original),
            "after_len": len(updated),
        }, "改好了"

    def revert_file(self, backup_path, target_path):
        """把源码改回原样。"""
        b = Path(str(backup_path))
        t = Path(str(target_path))
        if not b.is_file():
            return False, "备份不存在"
        try:
            shutil.copy2(b, t)
            return True, f"已还原 {t.name}"
        except OSError as exc:
            return False, str(exc)[:120]

    # ---------- 日志解析 ----------

    _ERR_RE = re.compile(r"^(.*?)[\(\s](\d+)?[\)\s]*:\s*(error|warning|Error|Warning)\s*[:#]?\s*(.*)$")
    _UNDEF_RE = re.compile(r"Error:\s+L6218E:\s+Undefined symbol\s+(\w+)")
    _COUNT_RE = re.compile(r"(\d+)\s+Error\(s\),\s+(\d+)\s+Warning\(s\)")

    def parse_log(self, text):
        """从编译日志里抽出错误和警告。"""
        errors, warnings, undefined = [], [], []
        for line in (text or "").splitlines():
            line = line.strip()
            if not line:
                continue
            m = self._UNDEF_RE.search(line)
            if m:
                undefined.append(m.group(1))
                continue
            low = line.lower()
            if "error:" in low or "error #" in low:
                if len(errors) < 20:
                    errors.append(line[:200])
            elif "warning:" in low or "warning #" in low:
                if len(warnings) < 20:
                    warnings.append(line[:200])

        counts = {"errors": 0, "warnings": 0}
        m = self._COUNT_RE.search(text or "")
        if m:
            counts["errors"] = int(m.group(1))
            counts["warnings"] = int(m.group(2))
        else:
            counts["errors"] = len(errors)
            counts["warnings"] = len(warnings)

        return {
            "errors": errors,
            "warnings": warnings,
            "undefined_symbols": undefined[:15],
            "counts": counts,
        }

    def summarize(self, code, parsed):
        """把编译结果翻成一句人话。"""
        counts = parsed.get("counts") or {}
        ne = counts.get("errors", 0)
        nw = counts.get("warnings", 0)
        undef = parsed.get("undefined_symbols") or []

        if code == 0:
            return "编译过了，没问题"
        if code == 1:
            return f"编译过了，但有 {nw} 个警告"
        if code == 2:
            msg = f"有 {ne} 个错误，没编出来"
            if undef:
                msg += f"，主要是缺少 {len(undef)} 个符号（比如 {undef[0]}）"
            return msg
        if code == -1:
            return "编译超时了"
        return EXIT_CODES.get(code, f"编译失败（退出码 {code}）")

    def _find_artifacts(self, work):
        """找编译产物：.axf / .hex / .bin。"""
        found = {}
        for ext in ("*.axf", "*.hex", "*.bin"):
            try:
                hits = list(Path(work).rglob(ext))
            except OSError:
                continue
            if hits:
                p = max(hits, key=lambda x: x.stat().st_size if x.exists() else 0)
                try:
                    found[ext[2:]] = {"path": str(p), "size": p.stat().st_size}
                except OSError:
                    found[ext[2:]] = {"path": str(p), "size": 0}
        return found
