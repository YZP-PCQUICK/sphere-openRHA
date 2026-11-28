"""Adobe 系（After Effects / Premiere / Audition）适配器。

三个软件的自动化方式不一样，分开处理：

## After Effects — 有 CLI 渲染引擎

`aerender.exe` 是 AE 自带的无界面渲染器：
    aerender -project xxx.aep -comp "合成名" -output out.avi
不需要开 AE 界面，锁屏也能跑。这是最可靠的一条。

## Premiere / Audition — 只有 ExtendScript

它们没有无界面 CLI，脚本要通过 ExtendScript Toolkit 或
命令行 `-r` 参数加载 .jsx。但 **`-r` 在 Windows 上会启动完整 GUI**，
而且 Adobe 从 CC 2018 起收紧了脚本执行（需要允许"运行脚本"）。

所以这两个只做"生成脚本 + 启动软件"，执行结果要人看。
老实说这条路不可靠，不要承诺"自动剪辑视频"。

## 安全

AE 的 .aep 是二进制，改不了内容；只能渲染。
PR/AU 的 .jsx 由模型生成，只写进工作目录，不自动执行——
执行需要用户点确认，因为脚本能操作文件系统。
"""
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..config import DATA_DIR

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_aerender():
    """找 aerender.exe。"""
    cands = [
        r"D:\Program Files (x86)\AE\Adobe After Effects 2020\Support Files\aerender.exe",
        r"C:\Program Files\Adobe\Adobe After Effects 2024\Support Files\aerender.exe",
        r"C:\Program Files\Adobe\Adobe After Effects 2023\Support Files\aerender.exe",
    ]
    for c in cands:
        if Path(c).is_file():
            return Path(c)
    # 扫一遍 Adobe 目录
    for base in (r"D:\Program Files (x86)\AE", r"C:\Program Files\Adobe"):
        b = Path(base)
        if not b.is_dir():
            continue
        try:
            for p in b.rglob("aerender.exe"):
                return p
        except OSError:
            continue
    return None


def find_aefx():
    """找 AfterFX.exe（带界面的 AE，用来跑 JSX）。"""
    if find_aerender():
        cand = find_aerender().parent / "AfterFX.exe"
        if cand.is_file():
            return cand
    for c in (
        r"D:\Program Files (x86)\AE\Adobe After Effects 2020\Support Files\AfterFX.exe",
        r"C:\Program Files\Adobe\Adobe After Effects 2024\Support Files\AfterFX.exe",
    ):
        if Path(c).is_file():
            return Path(c)
    return None


def find_premiere():
    for c in (
        r"D:\Program Files (x86)\Adobe Premiere Pro 2021\Adobe Premiere Pro.exe",
        r"C:\Program Files\Adobe\Adobe Premiere Pro 2024\Adobe Premiere Pro.exe",
    ):
        if Path(c).is_file():
            return Path(c)
    return None


def find_audition():
    for c in (
        r"D:\Program Files (x86)\AU\Adobe Audition CS6\Adobe Audition CS6.exe",
    ):
        if Path(c).is_file():
            return Path(c)
    return None


def _ae_title_has(text):
    """AE 主窗口标题里有没有这段文字（用来判断工程加载完没）。"""
    needle = str(text or "").strip().lower()
    if not needle:
        return False
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq AfterFX.exe", "/V", "/FO", "CSV"],
            capture_output=True, timeout=10,
            creationflags=_NO_WINDOW,
        )
    except Exception:  # noqa: BLE001
        return False
    out = _decode(r.stdout).lower()
    return needle in out


def _ae_running():
    """AE 是不是已经开着（用户自己的窗口不能杀）。"""
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq AfterFX.exe", "/NH"],
            capture_output=True, timeout=10,
            creationflags=_NO_WINDOW,
        )
    except Exception:  # noqa: BLE001
        return False
    return b"AfterFX.exe" in (r.stdout or b"")


class AdobeError(Exception):
    pass


class Adobe:
    """AE / PR / AU 的自动化。"""

    name = "adobe"

    def __init__(self, cfg):
        self.cfg = cfg.get("adobe") or {}
        self.enabled = bool(self.cfg.get("enabled", True))
        self.aerender = find_aerender()
        self.aefx = find_aefx()
        self.premiere = find_premiere()
        self.audition = find_audition()
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "adobe"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.timeout = int(self.cfg.get("timeout_s", 1800))
        self.lock = threading.RLock()
        self.log = []

    # ---------- 可用性 ----------

    def available(self):
        return bool(
            self.enabled
            and (self.aerender or self.premiere or self.audition)
        )

    def status(self):
        if not self.enabled:
            return "Adobe 系列已关闭"
        bits = []
        if self.aerender:
            bits.append("AE 渲染可用")
        if self.premiere:
            bits.append("PR 已装")
        if self.audition:
            bits.append("AU 已装")
        return "Adobe：" + ("、".join(bits) if bits else "什么都没找到")

    def tools(self):
        """能用的工具清单。"""
        return {
            "aerender": bool(self.aerender),
            "premiere": bool(self.premiere),
            "audition": bool(self.audition),
        }

    def _env(self):
        """给 AE 子进程的环境变量。

        **TMP/TEMP 必须指到非 C 盘**：AE 的磁盘缓存默认在
        `%TEMP%`（C 盘），C 盘一满它就拒绝渲染、拒绝打开工程，
        报"磁盘缓存空间不足"；而 aerender 只会退出码 0、什么都不
        产出——非常难查。
        """
        env = dict(os.environ)
        cache = self.cfg.get("temp_dir") or r"F:\AECache"
        try:
            Path(cache).mkdir(parents=True, exist_ok=True)
            env["TMP"] = cache
            env["TEMP"] = cache
        except OSError:
            pass
        return env

    # ---------- After Effects 渲染 ----------

    _comps_cache = {}

    def list_comps(self, project, timeout_s=180):
        """列出一个 .aep 工程里的合成名。

        用 `-comp` 试错太慢（每错一次 30 秒），改成跑 JSX 让 AE 自己报。

        ## 关键顺序（实测）

        必须先把工程通过命令行参数交给 AE 打开
        （`AfterFX.exe 工程.aep`），等它加载完，再单独投递
        `AfterFX.exe -r script.jsx`。两个参数一起给时，AE 只打开
        工程、不执行脚本。

        而 **AE 已经在运行时 `-r` 完全不执行**——脚本被当成项目
        文件，静默失败。所以探测结束后必须把为这次探测开的 AE 关掉，
        否则下一次 `-r` 又会失效。

        结果按 (路径, mtime) 缓存：同一工程反复渲染不用每次等冷启动。
        """
        if not self.aefx:
            return [], "找不到 AfterFX.exe"
        p = Path(str(project)).expanduser().resolve()
        if not p.is_file():
            return [], "工程文件不存在"

        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = 0
        ck = (str(p), mtime)
        hit = self._comps_cache.get(ck)
        if hit:
            return list(hit), f"找到 {len(hit)} 个合成（缓存）"

        token = uuid.uuid4().hex[:8]
        # 不能放 %TEMP%——那在 C 盘上
        out_file = self.root / f"ae_comps_{token}.txt"
        jsx = self.root / f"ae_comps_{token}.jsx"

        code = "\n".join([
            "var LOG = new File(" + _js_str(out_file) + ");",
            "LOG.encoding='UTF-8';",
            "function log(s){ LOG.open('a'); LOG.writeln(s); LOG.close(); }",
            "try {",
            "  var proj = app.project;",
            "  if (!proj) { log('NO_PROJECT'); }",
            "  else {",
            "    for (var i = 1; i <= proj.numItems; i++) {",
            "      var it = proj.item(i);",
            "      if (it instanceof CompItem)",
            "        log('COMP|' + it.name + '|' + it.width + 'x' + it.height);",
            "    }",
            "    log('DONE');",
            "  }",
            "} catch (e) { log('ERROR|' + e.message); }",
            "",
        ])

        try:
            jsx.write_text(code, encoding="utf-8")
        except OSError as exc:
            return [], f"写脚本失败：{str(exc)[:80]}"

        env = self._env()
        if _ae_running():
            # AE 已经开着的话 `-r` 不会执行，等下去只会白等 60 秒。
            # 直接说清楚，让调用方决定要不要让用户先关掉 AE。
            try:
                jsx.unlink(missing_ok=True)
            except OSError:
                pass
            return [], "AE 开着的时候读不了合成，要先关掉 AE"

        try:
            subprocess.Popen([str(self.aefx), str(p)],
                             env=env, creationflags=_NO_WINDOW)
            self._wait_project(p, cap=90)
            self._drop_script(jsx, env, timeout_s)

            t0 = time.time()
            while time.time() - t0 < 60:
                if out_file.is_file():
                    time.sleep(1)
                    break
                time.sleep(1)
        except (OSError, subprocess.SubprocessError) as exc:
            return [], f"启动 AE 失败：{str(exc)[:100]}"
        finally:
            _kill_ae()

        comps, note = [], ""
        try:
            if out_file.is_file():
                raw = out_file.read_text(encoding="utf-8", errors="replace")
                seen = set()
                for line in raw.splitlines():
                    if line.startswith("COMP|"):
                        parts = line.split("|")
                        name = parts[1] if len(parts) > 1 else ""
                        if name and name not in seen:
                            seen.add(name)
                            comps.append({
                                "name": name,
                                "size": parts[2] if len(parts) > 2 else "",
                            })
                    elif line.startswith("ERROR|"):
                        note = line[6:]
                    elif line.strip() == "NO_PROJECT":
                        note = "AE 里没打开工程"
                out_file.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            jsx.unlink(missing_ok=True)
        except OSError:
            pass

        if comps:
            self._comps_cache[ck] = list(comps)
            return comps, f"找到 {len(comps)} 个合成"
        return [], note or "没读到合成（AE 可能启动失败或工程打不开）"

    def render_ae(self, project, comp="", out="", fmt="", timeout_s=None,
                  auto_comp=True, start=None, end=None):
        """渲染 After Effects 工程。

        project    .aep 文件路径
        comp       合成名。**不给会自己探测**（auto_comp=True）
        out        输出路径。默认 PNG 序列到工作目录
        fmt        "png"（默认）/ "psd" / "tif" / "avi"
        start/end  帧范围（含两端），不给就渲整段

        ## 为什么要两段式（踩了整整一轮才发现）

        **GUI 版 AE 的 `rq.render()` 会死锁。** JSX 里调它，脚本
        卡在那里不出来，而 AE 又需要窗口消息泵才能推进渲染——
        CPU 停在 1.7s 不动、标题不出现"正在渲染"、一张图都不出。

        `aerender` 正是为绕开这个而存在的（独立进程、无界面）。
        但它**只能读工程里已经保存好的渲染队列设置**。

        所以：

          1. 冷启动 AE + `-r preset.jsx`：配好 PNG 输出模块，
             `proj.save(副本)`——纯配置，几秒完事，不渲染
          2. 关掉 AE，`aerender -project 副本.aep` 渲副本

        ## 输出格式（实测）

        中文版 AE 2020 的 16 个内置输出模板：

          无损 / 使用 Alpha 无损耗 / 仅 Alpha / AVI DV *  → AVI
              （1920x1080 三十秒就是 4.6GB，别用）
          Photoshop                                        → PSD 序列
          _HIDDEN X-Factor 16 / 8 / 16 Premul             → **PNG 序列**
          带有 Alpha 的 TIFF 序列                          → TIFF 序列
              ⚠ 这个名字**末尾有一个空格**，照抄会报"不是有效的模板名称"

        另外 `om.format = 'PNG Sequence'` 能赋值成功、能读回来，
        但**渲染时被忽略**；`om.setSetting('Format', ...)` 直接报
        read-only。只有 `applyTemplate()` 是真的。
        """
        if not self.aerender:
            return False, "找不到 aerender.exe"
        p = Path(str(project)).expanduser().resolve()
        if not p.is_file():
            return False, "工程文件不存在"
        if p.suffix.lower() not in (".aep", ".aepx"):
            return False, "不是 After Effects 工程"

        if not comp and auto_comp:
            comps, note = self.list_comps(p)
            if not comps:
                return False, f"探测合成失败：{note}"
            comp = comps[0]["name"]
        if not comp:
            return False, "没给合成名，也探测不到"

        use_fmt = str(fmt or "png").lower()
        tpl = _AE_TEMPLATE.get(use_fmt)
        if not tpl:
            return False, f"不支持的格式：{fmt}"

        ext = _AE_EXT.get(use_fmt, "png")
        token = uuid.uuid4().hex[:8]
        if not out:
            out = str(self.root / f"{p.stem}_{token}_[#####].{ext}")

        done_file = self.root / f"ae_done_{token}.txt"
        jsx = self.root / f"ae_preset_{token}.jsx"
        copy = self.root / f"ae_render_{token}.aep"

        # 帧范围：调用方给的是帧号，AE 的 timeSpan 按秒算，
        # 所以要除以 comp.frameRate。
        #
        # ⚠ `timeSpanDuration` 是浮点秒数，AE 渲染时会对帧边界向上取整。
        # 实测 `start=0, end=1`（期望 2 帧）出了 3 张——多出来的就是
        # 浮点误差把 duration 顶过了第 2 帧。减一个极小量抵消，
        # 这个值远小于一帧（1/30s ≈ 0.033s），不会真的少渲染。
        span = []
        if start is not None:
            span.append(f"  var _s = {int(start)};")
        if end is not None:
            span.append(f"  var _e = {int(end)};")
        if span:
            span.append("  item.timeSpanStart = (_s || 0) / comp.frameRate;")
            span.append(
                "  if (typeof _e != 'undefined')"
                " item.timeSpanDuration = (_e - (_s || 0) + 1)"
                " / comp.frameRate - 0.0001;"
            )

        code = "\n".join([
            "var LOG = new File(" + _js_str(done_file) + ");",
            "LOG.encoding='UTF-8';",
            "function log(s){ LOG.open('a'); LOG.writeln(s); LOG.close(); }",
            "try {",
            "  var proj = app.project;",
            "  if (!proj) throw new Error('NO_PROJECT');",
            "  var comp = null;",
            "  for (var i = 1; i <= proj.numItems; i++) {",
            "    var it = proj.item(i);",
            "    if (it instanceof CompItem && it.name == "
            + _js_str(comp) + ") { comp = it; break; }",
            "  }",
            "  if (!comp) throw new Error('NO_COMP:' + " + _js_str(comp) + ");",
            "  var rq = proj.renderQueue;",
            "  while (rq.numItems > 0) rq.item(1).remove();",
            "  var item = rq.items.add(comp);",
        ] + span + [
            "  var om = item.outputModule(1);",
            "  om.applyTemplate(" + _js_str(tpl) + ");",
            "  om.file = new File(" + _js_str(out) + ");",
            "  log('FMT|' + om.getSetting('Format'));",
            "  log('FILE|' + om.file.fsName);",
            "  proj.save(new File(" + _js_str(copy) + "));",
            "  log('SAVED');",
            "} catch (e) { log('ERROR|' + e.message); }",
            "",
        ])

        try:
            jsx.write_text(code, encoding="utf-8")
        except OSError as exc:
            return False, f"写脚本失败：{str(exc)[:80]}"

        env = self._env()
        if _ae_running():
            # AE 开着时 `-r` 不执行，后面一定会空等。提前说清楚。
            try:
                jsx.unlink(missing_ok=True)
            except OSError:
                pass
            return False, "AE 开着的时候没法自动渲染，要先关掉 AE 再试"

        t0 = time.time()
        try:
            subprocess.Popen([str(self.aefx), str(p)],
                             env=env, creationflags=_NO_WINDOW)
            self._wait_project(p, cap=90)
            self._drop_script(jsx, env, 120)

            limit = min(timeout_s or self.timeout, 180)
            while time.time() - t0 < limit:
                if done_file.is_file():
                    txt = done_file.read_text(
                        encoding="utf-8", errors="replace")
                    if "SAVED" in txt or "ERROR|" in txt:
                        time.sleep(1)
                        break
                time.sleep(1)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"配置渲染队列失败：{str(exc)[:120]}"
        finally:
            _kill_ae()

        note = ""
        try:
            if done_file.is_file():
                note = done_file.read_text(
                    encoding="utf-8", errors="replace").strip()
                done_file.unlink(missing_ok=True)
        except OSError:
            pass
        for f in (jsx,):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass

        if "ERROR|" in note:
            err = note.split("ERROR|", 1)[1].strip()
            hints = []
            if "NO_COMP" in err:
                hints.append(f"合成名「{comp}」不存在")
            return False, "；".join(hints) or err[:300]
        if not copy.is_file():
            return False, "AE 没把渲染设置存下来（工程副本没生成）"

        # 第 2 段：aerender 无界面渲副本
        try:
            r = subprocess.run(
                [str(self.aerender),
                 "-project", str(copy),
                 "-comp", comp],
                capture_output=True,
                timeout=timeout_s or self.timeout,
                creationflags=_NO_WINDOW,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return False, f"渲染超时（>{timeout_s or self.timeout}s）"
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{type(exc).__name__}: {str(exc)[:150]}"

        elapsed = round(time.time() - t0, 1)
        detail = _decode(r.stdout) + _decode(r.stderr)

        # 产物检查
        found = []
        op = Path(out)
        if op.is_file():
            found.append(op)
        else:
            pat = op.name.replace("[#####]", "*").replace("[####]", "*")
            try:
                found = sorted(op.parent.glob(pat))[:500]
            except OSError:
                pass

        try:
            copy.unlink(missing_ok=True)
        except OSError:
            pass

        ok = bool(found)
        self.log.append(f"[AE {elapsed}s] {'成功' if ok else '失败'} {comp}")
        self.log = self.log[-50:]

        if ok:
            if len(found) == 1:
                size = found[0].stat().st_size / 1048576
                return True, (
                    f"渲染好了：{found[0]}（{size:.1f}MB，{elapsed}s）"
                )
            total = sum(x.stat().st_size for x in found) / 1048576
            return True, (
                f"渲染好了：{len(found)} 张图共 {total:.1f}MB，"
                f"在 {found[0].parent}（{elapsed}s）"
            )

        hints = []
        if "磁盘缓存" in detail or "disk cache" in detail.lower():
            hints.append("磁盘缓存空间不足，把 TMP 指到非 C 盘")
        if "No comp was found" in detail:
            hints.append(f"合成名「{comp}」不存在")
        tail = detail.strip()[-500:] if detail.strip() else "（无输出）"
        return False, ("；".join(hints) + "\n" if hints else "") + tail

    def _wait_project(self, p, cap=90):
        """等 AE 把工程真正打开（标题栏出现工程名）。"""
        t0 = time.time()
        while time.time() - t0 < cap:
            time.sleep(3)
            if _ae_title_has(p.stem):
                time.sleep(3)
                return True
        return False

    def _drop_script(self, jsx, env, timeout_s=120):
        """把脚本投给刚启动的 AE。

        ⚠ **只有 AE 是本次新启动的才行**。AE 已运行时 `-r` 会把
        脚本当成项目文件去打开，什么都不执行，而且不报错。
        """
        subprocess.run(
            [str(self.aefx), "-r", str(jsx)],
            env=env, timeout=timeout_s, creationflags=_NO_WINDOW,
        )

    # ---------- Premiere / Audition 脚本 ----------



    def make_script(self, code, name=""):
        """生成一个 ExtendScript（.jsx）文件。

        **不会自动执行**——脚本能操作文件系统，必须人确认后再跑。
        """
        code = str(code or "").strip()
        if not code:
            return None, "没给脚本内容"
        if len(code) > 20000:
            return None, "脚本太长了"

        safe = re.sub(r"[^\w.-]", "_", str(name or "script"))[:30]
        path = self.root / f"{safe}.jsx"
        try:
            path.write_text(code, encoding="utf-8")
        except OSError as exc:
            return None, f"写不了：{str(exc)[:100]}"
        return str(path), f"脚本已生成：{path.name}（要人确认后运行）"

    def open_app(self, which="premiere"):
        """启动 Adobe 软件。"""
        exe = {"premiere": self.premiere, "audition": self.audition}.get(
            str(which).lower()
        )
        if not exe:
            return False, f"找不到 {which}"
        try:
            subprocess.Popen(
                [str(exe)],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True, f"启动了 {which}"
        except OSError as exc:
            return False, f"启动失败：{str(exc)[:100]}"

    def run_script(self, jsx_path, app="premiere"):
        """用软件的脚本入口跑一个 .jsx。

        注意：这会在 Windows 上启动完整 GUI，且 Adobe 可能弹
        "是否允许脚本"——所以这条路的可靠性不如 AE 渲染。
        """
        exe = {"premiere": self.premiere, "audition": self.audition}.get(
            str(app).lower()
        )
        if not exe:
            return False, f"找不到 {app}"
        p = Path(str(jsx_path)).expanduser()
        if not p.is_file():
            return False, "脚本文件不存在"

        try:
            subprocess.Popen(
                [str(exe), "-r", str(p)],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True, f"已让 {app} 执行脚本（界面会打开）"
        except OSError as exc:
            return False, f"执行失败：{str(exc)[:100]}"

    # ---------- 常用 PR 脚本模板 ----------

    def premiere_template(self, kind="import_media", params=None):
        """生成常用的 Premiere 脚本。

        kind:
          import_media  把文件导入项目
          export_seq    导出序列到文件
        """
        p = params or {}

        if kind == "import_media":
            files = p.get("files") or []
            list_code = ",\n    ".join(
                'File("' + str(f).replace("\\", "/").replace('"', '\\"') + '")'
                for f in files[:50]
            )
            code = (
                "var proj = app.project;\n"
                "var files = [\n    " + list_code + "\n];\n"
                "for (var i = 0; i < files.length; i++) {\n"
                "    if (files[i].exists) {\n"
                "        proj.importFile(new ImportOptions(files[i]));\n"
                "    }\n"
                "}\n"
                "app.project.save();\n"
            )
            return code

        if kind == "export_seq":
            seq = str(p.get("sequence") or "Sequence 01")
            out = str(p.get("output") or "out.mp4").replace("\\", "/")
            code = (
                "var seq = app.project.activeSequence;\n"
                "if (seq) {\n"
                "    var out = '" + out.replace("'", "\\'") + "';\n"
                "    seq.exportAsMediaDirect(out, "
                "app.encoder.encodeSequence(seq, out, "
                "'H.264', '1920x1080', 1), 1);\n"
                "}\n"
            )
            return code

        return ""


def _js_str(s):
    """转成 JS 字符串字面量（路径里的反斜杠换成正斜杠）。"""
    t = str(s).replace("\\", "/").replace("'", "\\'")
    return "'" + t + "'"


# AE 输出模块模板名。**这是界面上的中文名，必须一字不差**，
# 而且有的名字末尾带空格（照抄会报"不是有效的模板名称"）。
#
# 实测中文版 AE 2020 的 16 个内置模板里：
#   无损 / 使用 Alpha 无损耗 / 仅 Alpha / AVI DV *  → AVI
#       （1920x1080 三十秒 4.6GB，别用）
#   Photoshop                                       → PSD 序列
#   _HIDDEN X-Factor 16 / 8 / 16 Premul             → PNG 序列
#   带有 Alpha 的 TIFF 序列␠                        → TIFF 序列
#
# 隐藏模板 `_HIDDEN X-Factor *` 是唯一能出 PNG 的，稳定可用。
_AE_TEMPLATE = {
    "png": "_HIDDEN X-Factor 16",
    "pngseq": "_HIDDEN X-Factor 16",
    "psd": "Photoshop",
    "tif": "带有 Alpha 的 TIFF 序列 ",
    "tiff": "带有 Alpha 的 TIFF 序列 ",
    "avi": "无损",
}

_AE_EXT = {
    "png": "png", "pngseq": "png",
    "psd": "psd",
    "tif": "tif", "tiff": "tif",
    "avi": "avi",
}


def _kill_ae():
    """关掉 AE，并等进程真的退干净。

    taskkill 是异步的：发完命令进程可能还要几秒才消失。
    不等的话紧接着的 `_ae_running()` 会返回 True，
    后续逻辑就会以为"AE 开着"而提前放弃。
    """
    try:
        subprocess.run(
            ["taskkill", "/IM", "AfterFX.exe", "/F"],
            capture_output=True, timeout=15,
            creationflags=_NO_WINDOW,
        )
    except Exception:  # noqa: BLE001
        return
    for _ in range(30):
        if not _ae_running():
            return
        time.sleep(0.5)



def _decode(raw):
    if not raw:
        return ""
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")
