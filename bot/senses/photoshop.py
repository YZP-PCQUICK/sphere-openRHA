"""Photoshop 适配器（CS6 及更新版本）。

## 为什么走 JSX 而不是纯 COM

实测 CS6（版本 13.0）的 COM 有两处硬伤：

1. **`ActionDescriptor` 拿不到**：`Dispatch("Photoshop.ActionDescriptor")` 报
   "无效的类字符串"，`app.ActionDescriptor` 返回的也是类名字符串不是实例。
   没有它就用不了 `ExecuteAction`，而改尺寸、调色阶、锐化这些**必须**走
   ActionDescriptor（COM 的 `ResizeImage` 参数个数还对不上，而且按厘米算）。

2. **`doc.Width/Height` 单位不是像素**：800px @72dpi 返回 28.22（厘米）。
   直接拿来算尺寸会全错。

## 所以

用 `app.DoJavaScriptFile(path)` 执行 ExtendScript（JSX）——
实测返回 true、脚本能写文件、能操作文档。CS6 对 JSX 的支持是完整的，
`ActionDescriptor` 在 JS 侧可以正常构造。

流程：Python 拼 JSX → 写到临时文件 → DoJavaScriptFile → 读结果文件。

## 安全

JSX 由代码生成（不是模型自由输出），只调 PS 自己的 API。
脚本里不碰文件系统（除了读写结果和输出图）。

## 不做的事

不承诺"自动修图、智能抠图"这类需要审美判断的活。
能做的是确定性操作：改尺寸、转格式、调色阶、锐化、加文字、批量。
"""
import json
import os
import re
import tempfile
import threading
import uuid
from pathlib import Path

from ..config import DATA_DIR


def find_photoshop():
    """找 Photoshop.exe。"""
    cands = [
        r"D:\Program Files (x86)\Adobe Photoshop CS6\Adobe Photoshop CS6\Photoshop.exe",
        r"C:\Program Files\Adobe\Adobe Photoshop 2024\Photoshop.exe",
        r"C:\Program Files\Adobe\Adobe Photoshop 2023\Photoshop.exe",
        r"C:\Program Files\Adobe\Adobe Photoshop 2022\Photoshop.exe",
    ]
    for c in cands:
        if Path(c).is_file():
            return Path(c)
    for base in (r"D:\Program Files (x86)", r"C:\Program Files\Adobe"):
        b = Path(base)
        if not b.is_dir():
            continue
        try:
            for p in b.rglob("Photoshop.exe"):
                return p
        except OSError:
            continue
    return None


class PsError(Exception):
    pass


class Photoshop:
    """通过 JSX 操作 Photoshop。"""

    name = "photoshop"

    def __init__(self, cfg):
        self.cfg = cfg.get("photoshop") or {}
        self.enabled = bool(self.cfg.get("enabled", True))
        self.exe = find_photoshop()
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "photoshop"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._app = None
        self.log = []

    # ---------- 连接 ----------

    def _connect(self):
        """连上 PS。已经开着就复用。"""
        if self._app is not None:
            try:
                _ = self._app.Version
                return self._app
            except Exception:  # noqa: BLE001
                self._app = None

        try:
            import win32com.client

            try:
                app = win32com.client.GetActiveObject("Photoshop.Application")
            except Exception:  # noqa: BLE001
                app = win32com.client.Dispatch("Photoshop.Application")

            # 关掉确认弹窗，否则自动化会卡在对话框上
            for attr, val in (
                ("Visible", False),
                ("DisplayDialogs", 3),      # psDisplayNoDialogs
                ("Preferences.RulerUnits", 1),   # 像素
                ("Preferences.TypeUnits", 5),
            ):
                try:
                    if "." in attr:
                        head, tail = attr.split(".", 1)
                        setattr(getattr(app, head), tail, val)
                    else:
                        setattr(app, attr, val)
                except Exception:  # noqa: BLE001
                    pass

            self._app = app
            return app
        except Exception as exc:  # noqa: BLE001
            raise PsError(
                f"连不上 Photoshop：{type(exc).__name__}: {str(exc)[:120]}"
            ) from exc

    def available(self):
        return bool(self.enabled and self.exe and self.exe.is_file())

    def status(self):
        if not self.enabled:
            return "Photoshop 已关闭"
        if not self.exe:
            return "找不到 Photoshop.exe"
        try:
            app = self._connect()
            return f"Photoshop 可用（版本 {app.Version}）"
        except PsError as exc:
            return f"Photoshop 已安装但连不上：{str(exc)[:60]}"

    # ---------- 执行 JSX ----------

    def run_jsx(self, code, timeout_note=""):
        """执行一段 ExtendScript，返回 (成功?, 输出文本)。

        脚本里用 `$.writeln(x)` 输出会被捕获；
        也可以用 resultFile 约定写文件返回结果。
        """
        app = self._connect()
        code = str(code or "").strip()
        if not code:
            return False, "没给脚本"

        token = uuid.uuid4().hex[:8]
        out_file = self.root / f"jsx_out_{token}.txt"
        jsx_file = Path(tempfile.gettempdir()) / f"ps_{token}.jsx"

        # 统一在外面包一层 try：出错把错误写进结果文件，别让 PS 弹窗
        body = (
            "var __out = new File(" + _js_str(str(out_file)) + ");\n"
            "__out.encoding = 'UTF-8';\n"
            "function __w(s) {\n"
            "  __out.open('a'); __out.writeln(String(s)); __out.close();\n"
            "}\n"
            "try {\n"
            + _indent(code)
            + "\n} catch (e) {\n"
            "  __w('ERROR: ' + e.message);\n"
            "}\n"
        )

        try:
            jsx_file.write_text(body, encoding="utf-8")
        except OSError as exc:
            return False, f"写脚本失败：{str(exc)[:100]}"

        try:
            app.DoJavaScriptFile(str(jsx_file))
        except Exception as exc:  # noqa: BLE001
            return False, f"PS 执行脚本失败：{type(exc).__name__}: {str(exc)[:120]}"

        text = ""
        try:
            if out_file.is_file():
                text = out_file.read_text(encoding="utf-8", errors="replace")
                out_file.unlink(missing_ok=True)
        except OSError:
            pass

        try:
            jsx_file.unlink(missing_ok=True)
        except OSError:
            pass

        ok = "ERROR:" not in text
        return ok, text.strip()[:4000] or ("执行了，没输出" if ok else "执行失败")

    # ---------- 常用操作 ----------

    def info(self, path):
        """读图片的基本信息（像素尺寸、模式、图层数）。"""
        p = Path(str(path)).expanduser()
        if not p.is_file():
            raise PsError(f"文件不存在：{p}")
        code = (
            "var d = app.open(new File(" + _js_str(str(p)) + "));\n"
            # CS6 里 d.width.as('px') 返回的对象没有 .value（拿到的是 NaN），
            # 但 d.width.value 直接就是当前单位下的数值。
            # 前面 _connect 里已经把 RulerUnits 设成像素了，所以直接用 .value。
            "__w('name=' + d.name);\n"
            "__w('width=' + Math.round(d.width.value));\n"
            "__w('height=' + Math.round(d.height.value));\n"
            "__w('resolution=' + d.resolution);\n"
            "__w('mode=' + d.mode);\n"
            "__w('layers=' + d.layers.length);\n"
            "d.close(SaveOptions.DONOTSAVECHANGES);\n"
        )
        ok, out = self.run_jsx(code)
        if not ok:
            raise PsError(out[:200])
        data = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                data[k.strip()] = v.strip()
        return data

    def resize(self, path, width=None, height=None, out=""):
        """按像素改尺寸。只给一边时按比例算另一边。"""
        p = Path(str(path)).expanduser()
        info = self.info(p)
        try:
            w0 = int(info.get("width") or 0)
            h0 = int(info.get("height") or 0)
        except (TypeError, ValueError):
            raise PsError("读不到原图尺寸") from None
        if not w0 or not h0:
            raise PsError("原图尺寸无效")

        if width and not height:
            height = int(round(h0 * float(width) / w0))
        elif height and not width:
            width = int(round(w0 * float(height) / h0))
        if not width or not height:
            raise PsError("宽高至少要给一个")

        dest = self._out_path(p, out, "resize")
        code = (
            "var d = app.open(new File(" + _js_str(str(p)) + "));\n"
            "d.resizeImage(UnitValue(" + str(int(width)) + ",'px'), "
            "UnitValue(" + str(int(height)) + ",'px'), null, "
            "ResampleMethod.BICUBIC);\n"
            "d.saveAs(new File(" + _js_str(dest) + ")," + _save_opts(dest) + ",true);\n"
            "d.close(SaveOptions.DONOTSAVECHANGES);\n"
            "__w('SAVED ' + " + _js_str(dest) + ");\n"
        )
        ok, out_text = self.run_jsx(code)
        if not ok or not Path(dest).is_file():
            raise PsError(f"改尺寸失败：{out_text[:150]}")
        return dest, f"改好了：{Path(dest).name}"

    def convert(self, path, fmt="jpg", quality=10, out=""):
        """转格式。quality 1~12（jpg）。"""
        p = Path(str(path)).expanduser()
        dest = self._out_path(p, out, "conv", ext=str(fmt).lower())
        if not Path(dest).suffix:
            dest += "." + str(fmt).lower()

        extra = ""
        if str(fmt).lower() in ("jpg", "jpeg"):
            # 转 RGB（CMYK 存不了 jpg）
            extra = (
                "if (d.mode != DocumentMode.RGB) "
                "d.changeMode(ChangeMode.RGB);\n"
            )

        code = (
            "var d = app.open(new File(" + _js_str(str(p)) + "));\n"
            + extra
            + "d.saveAs(new File(" + _js_str(dest) + "),"
            + _save_opts(dest, quality)
            + ",true);\n"
            "d.close(SaveOptions.DONOTSAVECHANGES);\n"
            "__w('SAVED');\n"
        )
        ok, out_text = self.run_jsx(code)
        if not ok or not Path(dest).is_file():
            raise PsError(f"转格式失败：{out_text[:150]}")
        return dest, f"转好了：{Path(dest).name}"

    def grayscale(self, path, out=""):
        """转灰度。"""
        p = Path(str(path)).expanduser()
        dest = self._out_path(p, out, "gray")
        code = (
            "var d = app.open(new File(" + _js_str(str(p)) + "));\n"
            "d.changeMode(ChangeMode.GRAYSCALE);\n"
            "d.saveAs(new File(" + _js_str(dest) + ")," + _save_opts(dest) + ",true);\n"
            "d.close(SaveOptions.DONOTSAVECHANGES);\n"
            "__w('SAVED');\n"
        )
        ok, out_text = self.run_jsx(code)
        if not ok or not Path(dest).is_file():
            raise PsError(f"转灰度失败：{out_text[:150]}")
        return dest, f"转灰度了：{Path(dest).name}"

    def rotate(self, path, angle=90, out=""):
        """旋转画布。angle 只能是 90 / -90 / 180。"""
        a = int(angle)
        if a not in (90, -90, 180):
            raise PsError("旋转角度只能是 90 / -90 / 180")
        p = Path(str(path)).expanduser()
        dest = self._out_path(p, out, f"rot{abs(a)}")
        code = (
            "var d = app.open(new File(" + _js_str(str(p)) + "));\n"
            f"d.rotateCanvas({a});\n"
            "d.saveAs(new File(" + _js_str(dest) + ")," + _save_opts(dest) + ",true);\n"
            "d.close(SaveOptions.DONOTSAVECHANGES);\n"
            "__w('SAVED');\n"
        )
        ok, out_text = self.run_jsx(code)
        if not ok or not Path(dest).is_file():
            raise PsError(f"旋转失败：{out_text[:150]}")
        return dest, f"转了 {a} 度：{Path(dest).name}"

    def crop(self, path, left, top, right, bottom, out=""):
        """裁剪（像素）。"""
        p = Path(str(path)).expanduser()
        dest = self._out_path(p, out, "crop")
        code = (
            "var d = app.open(new File(" + _js_str(str(p)) + "));\n"
            "var r = ["
            f"UnitValue({int(left)},'px'), UnitValue({int(top)},'px'), "
            f"UnitValue({int(right)},'px'), UnitValue({int(bottom)},'px')];\n"
            "d.crop(r);\n"
            "d.saveAs(new File(" + _js_str(dest) + ")," + _save_opts(dest) + ",true);\n"
            "d.close(SaveOptions.DONOTSAVECHANGES);\n"
            "__w('SAVED');\n"
        )
        ok, out_text = self.run_jsx(code)
        if not ok or not Path(dest).is_file():
            raise PsError(f"裁剪失败：{out_text[:150]}")
        return dest, f"裁好了：{Path(dest).name}"

    def adjust_levels(self, path, black=0, white=255, gamma=1.0, out=""):
        """调色阶。

        实现方式：用 applyLevels 这个图层方法（PS CS6 起有），
        比 ExecuteAction('Lvls') 简单可靠——后者要拼完整的
        ActionDescriptor 结构，少一个字段就报"程序错误"。

        amount 的映射：
          black/white 是输入范围（0~255），gamma 是中灰系数。
        """
        p = Path(str(path)).expanduser()
        dest = self._out_path(p, out, "levels")
        code = (
            # 先关掉可能残留的同名文档：CS6 里 app.open 一个已经打开的
            # 文件会直接返回 null，后面 lyr 就是 undefined，报
            # "applyLevels 不是函数"，很难看出真正原因。
            "for (var i = app.documents.length - 1; i >= 0; i--) {\n"
            "  try { app.documents[i].close(SaveOptions.DONOTSAVECHANGES); }"
            " catch (e) {}\n"
            "}\n"
            "var d = app.open(new File(" + _js_str(str(p)) + "));\n"
            "if (!d) { __w('ERROR: open 返回空'); }\n"
            "else {\n"
            "var lyr = d.activeLayer;\n"
            # adjustLevels(inputMin, inputMax, gamma, outputMin, outputMax)
            # 实测 CS6 要正好 5 个参数。
            f"lyr.adjustLevels({int(black)}, {int(white)}, "
            f"{float(gamma):.4f}, 0, 255);\n"
            "d.saveAs(new File(" + _js_str(dest) + ")," + _save_opts(dest) + ",true);\n"
            "d.close(SaveOptions.DONOTSAVECHANGES);\n"
            "__w('SAVED');\n"
            "}\n"
        )
        ok, out_text = self.run_jsx(code)
        if not ok or not Path(dest).is_file():
            raise PsError(f"调色阶失败：{out_text[:150]}")
        return dest, f"调好色阶了：{Path(dest).name}"

    def adjust_brightness(self, path, brightness=0, contrast=0, out=""):
        """调亮度/对比度（-100 ~ 100）。比色阶简单，不容易出错。"""
        p = Path(str(path)).expanduser()
        dest = self._out_path(p, out, "bc")
        code = (
            "var d = app.open(new File(" + _js_str(str(p)) + "));\n"
            f"d.activeLayer.adjustBrightnessContrast({int(brightness)}, "
            f"{int(contrast)});\n"
            "d.saveAs(new File(" + _js_str(dest) + ")," + _save_opts(dest) + ",true);\n"
            "d.close(SaveOptions.DONOTSAVECHANGES);\n"
            "__w('SAVED');\n"
        )
        ok, out_text = self.run_jsx(code)
        if not ok or not Path(dest).is_file():
            raise PsError(f"调亮度对比度失败：{out_text[:150]}")
        return dest, f"调好了：{Path(dest).name}"

    def sharpen(self, path, amount=100, radius=1.0, out=""):
        """USM 锐化。"""
        p = Path(str(path)).expanduser()
        dest = self._out_path(p, out, "sharp")
        code = (
            "var d = app.open(new File(" + _js_str(str(p)) + "));\n"
            "d.activeLayer.applyUnSharpMask("
            f"{int(amount)}, {float(radius):.2f}, 0);\n"
            "d.saveAs(new File(" + _js_str(dest) + ")," + _save_opts(dest) + ",true);\n"
            "d.close(SaveOptions.DONOTSAVECHANGES);\n"
            "__w('SAVED');\n"
        )
        ok, out_text = self.run_jsx(code)
        if not ok or not Path(dest).is_file():
            raise PsError(f"锐化失败：{out_text[:150]}")
        return dest, f"锐化好了：{Path(dest).name}"

    def watermark_text(self, path, text, opacity=60, size=48, out=""):
        """加文字水印（右下角）。"""
        p = Path(str(path)).expanduser()
        dest = self._out_path(p, out, "wm")
        txt = str(text)[:200]
        code = (
            "var d = app.open(new File(" + _js_str(str(p)) + "));\n"
            "var lyr = d.artLayers.add();\n"
            "lyr.kind = LayerKind.TEXT;\n"
            "var ti = lyr.textItem;\n"
            f"ti.contents = {_js_str(txt)};\n"
            f"ti.size = UnitValue({int(size)}, 'px');\n"
            "ti.position = [UnitValue(d.width.value * 0.05, 'px'), "
            "UnitValue(d.height.value * 0.92, 'px')];\n"
            f"lyr.opacity = {int(opacity)};\n"
            "d.saveAs(new File(" + _js_str(dest) + ")," + _save_opts(dest) + ",true);\n"
            "d.close(SaveOptions.DONOTSAVECHANGES);\n"
            "__w('SAVED');\n"
        )
        ok, out_text = self.run_jsx(code)
        if not ok or not Path(dest).is_file():
            raise PsError(f"加水印失败：{out_text[:150]}")
        return dest, f"加水印了：{Path(dest).name}"

    # ---------- 批量 ----------

    def batch(self, paths, action="resize", **kwargs):
        """对一批图做同一个操作。返回 (成功列表, 失败列表)。"""
        done, failed = [], []
        for p in (paths or [])[:100]:
            try:
                fn = getattr(self, action, None)
                if not callable(fn):
                    failed.append((str(p), f"没有这个操作：{action}"))
                    continue
                result = fn(str(p), **kwargs)
                out = result[0] if isinstance(result, tuple) else result
                done.append({"src": str(p), "out": out})
            except Exception as exc:  # noqa: BLE001
                failed.append((str(p), f"{type(exc).__name__}: {str(exc)[:80]}"))
        return done, failed

    # ---------- 辅助 ----------

    def _out_path(self, src, out, tag, ext=""):
        """算输出路径。"""
        if out:
            return str(out)
        use_ext = ext or src.suffix.lstrip(".") or "png"
        use_ext = {"jpeg": "jpg"}.get(use_ext.lower(), use_ext)
        name = f"{src.stem}_{tag}_{uuid.uuid4().hex[:4]}.{use_ext}"
        return str(self.root / name)


def _js_str(s):
    """转成 JS 字符串字面量。

    PS 的 ExtendScript 对路径里的反斜杠敏感，统一换成正斜杠，
    再转义引号和反斜杠。
    """
    t = str(s).replace("\\", "/").replace("'", "\\'")
    return "'" + t + "'"


def _save_opts(path, quality=10):
    """按扩展名返回对应的保存选项表达式。"""
    ext = Path(str(path)).suffix.lower().lstrip(".")
    if ext in ("jpg", "jpeg"):
        q = max(0, min(12, int(quality)))
        return f"new JPEGSaveOptions({{quality: {q}}})"
    if ext == "png":
        return "new PNGSaveOptions()"
    if ext == "psd":
        return "new PhotoshopSaveOptions()"
    if ext in ("tif", "tiff"):
        return "new TiffSaveOptions()"
    if ext == "bmp":
        return "new BMPSaveOptions()"
    return "new PNGSaveOptions()"


def _indent(code):
    return "\n".join("  " + ln for ln in str(code).splitlines())
