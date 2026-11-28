"""图像处理适配器：用 ImageMagick 批处理图片。

为什么单独做这个：
用户经常要转格式、改尺寸、加水印、拼图，这些用 ImageMagick
一条命令就完事，不需要开 GUI。

安全设计：
1. **只处理图片**，扩展名白名单（png/jpg/jpeg/webp/bmp/gif/tiff）。
2. **输出目录固定**在 data/images/<任务id>/，不覆盖原文件。
3. **命令参数全部由代码拼**，不接受模型给的任意参数。
4. 超时硬杀。
"""

import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..jobtable import JobTable
from ..config import DATA_DIR

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff", ".tif"}

# 允许的输出格式
OUT_FORMATS = {"png", "jpg", "jpeg", "webp", "bmp", "gif", "tiff", "pdf"}

# 允许的操作
OPS = {
    "resize": "改尺寸",
    "convert": "转格式",
    "crop": "裁剪",
    "rotate": "旋转",
    "grayscale": "转灰度",
    "blur": "模糊",
    "sharpen": "锐化",
    "watermark": "加文字",
    "montage": "拼接多张",
    # 下面三个是主控提示词里**一直写着**、但实现里漏了的。
    # 模型照提示词调用会被回"不支持的操作"，用户以为功能坏了。
    # 提示词和实现对不上比少一个功能更糟，所以补齐。
    "levels": "色阶",
    "brightness": "亮度对比度",
    "info": "看图片信息",
}


def find_magick():
    cands = [
        r"F:\software\ImageMagick-7.1.2-Q16-HDRI\magick.exe",
        r"C:\Program Files\ImageMagick-7.1.0-Q16-HDRI\magick.exe",
        r"C:\Program Files\ImageMagick-6.9.13-Q16\magick.exe",
    ]
    for c in cands:
        if Path(c).is_file():
            return Path(c)
    import shutil

    found = shutil.which("magick")
    return Path(found) if found else None


class Images:
    """图片批处理。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("images") or {}
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "images"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.magick = find_magick()
        self.enabled = bool(self.cfg.get("enabled", True))
        self.timeout = int(self.cfg.get("timeout_s", 120))
        self.jobs = JobTable(keep=self.cfg.get('keep_jobs', 60))
        self.lock = threading.RLock()

    def available(self):
        return bool(self.enabled and self.magick)

    def status(self):
        if not self.enabled:
            return "图像处理已关闭"
        if not self.magick:
            return "找不到 ImageMagick"
        return f"图像处理可用（{self.magick.parent.name}）"

    # ---------- 执行 ----------

    def process(self, spec):
        """处理图片。

        spec:
        {
          "op": "resize" | "convert" | "crop" | ...,
          "src": "图片路径",
          "width": 800, "height": 600,     # resize 用（可只给一个）
          "fmt": "jpg",                     # convert 用
          "x": 0, "y": 0,                   # crop 用
          "angle": 90,                      # rotate 用
          "text": "水印文字",               # watermark 用
          "files": ["a.png", "b.png"]       # montage 用
        }
        """
        if not self.available():
            return None, self.status()

        op = str(spec.get("op") or "convert").lower()
        if op not in OPS:
            return None, f"不支持的操作：{op}（可用：{'、'.join(OPS)}）"

        # 提交前先校验源文件，别等异步线程里才报错
        if op != "montage":
            src = Path(str(spec.get("src") or "")).expanduser()
            if not src.is_file():
                return None, "源图片不存在"
            if src.suffix.lower() not in IMAGE_EXTS:
                return None, "只处理图片文件"
        else:
            files = spec.get("files") or []
            if not isinstance(files, list) or len(files) < 2:
                return None, "拼接至少要两张图"
            for f in files[:9]:
                p = Path(str(f)).expanduser()
                if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
                    return None, f"不是可用图片：{f}"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)

        with self.lock:
            self.jobs[job_id] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "outdir": str(outdir),
                "op": op,
            }
        threading.Thread(
            target=self._run, args=(job_id, op, spec, outdir), daemon=True
        ).start()
        return job_id, f"开始{OPS[op]}"

    def _run(self, job_id, op, spec, outdir):
        t0 = time.time()
        result = {}
        try:
            cmd, target = self._build(op, spec, outdir)
            if not cmd:
                raise ValueError(target)  # target 此时是错误消息
            p = subprocess.run(
                cmd, capture_output=True, text=True, timeout=self.timeout,
                creationflags=_NO_WINDOW, encoding="utf-8", errors="replace",
            )
            result["cmd_len"] = len(" ".join(cmd))
            result["exit"] = p.returncode
            if p.returncode != 0:
                raise RuntimeError((p.stderr or p.stdout or "执行失败")[:200])
            # **target 为 None = 只读操作**（比如 info 打印图片信息，
            # 不产出文件）。原来直接 target.exists()，这类 op 一跑就
            # AttributeError: 'NoneType' object has no attribute 'exists'，
            # 用户看到"执行失败"，其实命令跑得好好的。
            if target is None:
                result["text"] = (p.stdout or "").strip()[:500]
                result["out"] = None
            else:
                result["out"] = str(target) if target.exists() else None
                if target.exists():
                    result["size"] = target.stat().st_size
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"

        result["elapsed"] = round(time.time() - t0, 1)
        # 只读 op（target=None）只要命令成功就算完成，不要求有文件产出。
        ok = bool(result.get("out")) or (
            result.get("exit") == 0 and "error" not in result)
        with self.lock:
            self.jobs[job_id].update(
                {
                    "status": "done" if ok else "failed",
                    "ok": ok,
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )

    def _build(self, op, spec, outdir):
        """拼命令。所有参数在这里校验，不接受任意外来参数。"""
        magick = str(self.magick)

        if op == "montage":
            files = spec.get("files") or []
            if not isinstance(files, list) or len(files) < 2:
                return None, "拼接至少要两张图"
            cleaned = []
            for f in files[:9]:
                p = Path(str(f)).expanduser()
                if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
                    return None, f"不是可用图片：{f}"
                cleaned.append(str(p))
            cols = max(1, min(3, int(spec.get("cols") or 2)))
            target = outdir / f"montage.{_fmt(spec.get('fmt'))}"
            cmd = [magick, "montage", *cleaned, "-tile", f"{cols}x", str(target)]
            return cmd, target

        src = Path(str(spec.get("src") or "")).expanduser()
        if not src.is_file():
            return None, "源图片不存在"
        if src.suffix.lower() not in IMAGE_EXTS:
            return None, "只处理图片文件"

        fmt = _fmt(spec.get("fmt") or src.suffix.lstrip("."))
        target = outdir / f"out_{src.stem[:20]}.{fmt}"

        if op == "resize":
            w = _int(spec.get("width"), 0, 1, 12000)
            h = _int(spec.get("height"), 0, 1, 12000)
            if not w and not h:
                return None, "尺寸至少要给一个"
            geom = f"{w}x{h}" if (w and h) else (f"{w}" if w else f"x{h}")
            return [magick, str(src), "-resize", geom, str(target)], target

        if op == "convert":
            return [magick, str(src), "-quality", "90", str(target)], target

        if op == "crop":
            w = _int(spec.get("width"), 0, 1, 12000)
            h = _int(spec.get("height"), 0, 1, 12000)
            x = _int(spec.get("x"), 0, 0, 12000)
            y = _int(spec.get("y"), 0, 0, 12000)
            if not w or not h:
                return None, "裁剪要给宽和高"
            return [magick, str(src), "-crop", f"{w}x{h}+{x}+{y}", "+repage",
                    str(target)], target

        if op == "rotate":
            angle = _int(spec.get("angle"), 90, -360, 360)
            return [magick, str(src), "-rotate", str(angle), str(target)], target

        if op == "grayscale":
            return [magick, str(src), "-colorspace", "Gray", str(target)], target

        if op == "blur":
            r = _int(spec.get("radius"), 5, 0, 50)
            return [magick, str(src), "-blur", f"0x{r}", str(target)], target

        if op == "sharpen":
            return [magick, str(src), "-sharpen", "0x1.0", "-quality", "92",
                    str(target)], target

        if op == "watermark":
            text = str(spec.get("text") or "")[:60]
            if not text:
                return None, "水印文字不能为空"
            # 文字由代码拼进 -annotate，不经过 shell
            safe = text.replace("\\", "").replace("'", "").replace('"', "")
            return [
                magick, str(src),
                "-gravity", "southeast",
                "-fill", "white", "-undercolor", "#00000080",
                "-pointsize", "28",
                "-annotate", "+15+15", safe,
                str(target),
            ], target

        if op == "levels":
            # 色阶：黑点/白点/伽马。都要夹到合理范围，
            # 黑点必须小于白点，否则 magick 会报错或出全黑图。
            black = _int(spec.get("black"), 0, 0, 99)
            white = _int(spec.get("white"), 255, black + 1, 255)
            gamma = spec.get("gamma")
            try:
                g = float(gamma) if gamma is not None else 1.0
            except (TypeError, ValueError):
                g = 1.0
            g = max(0.1, min(g, 10.0))
            args = [magick, str(src), "-level",
                    f"{black},{white},{g}", str(target)]
            return args, target

        if op == "brightness":
            # 亮度/对比度：magick 的 -brightness-contrast 用
            # "亮度x对比度" 的复合写法，范围 -100~100。
            b = _int(spec.get("brightness"), 0, -100, 100)
            c = _int(spec.get("contrast"), 0, -100, 100)
            return [magick, str(src), "-brightness-contrast",
                    f"{b}x{c}", str(target)], target

        if op == "info":
            # 只读信息，不改图。用 -format 输出关键字段。
            return [magick, "identify",
                    "-format", "%wx%h %m %[colorspace] %b", str(src)], None

        return None, f"不支持：{op}"


def _fmt(v):
    f = str(v or "png").lower().lstrip(".")
    if f == "jpeg":
        f = "jpg"
    return f if f in OUT_FORMATS else "png"


def _int(v, default, lo, hi):
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))
