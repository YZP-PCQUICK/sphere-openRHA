"""LINGO 适配器：用 UIA 驱动 GUI 求解优化模型。

## 为什么不用 LINDO API

LINGO 安装目录确实带 `Lindo64_11_0.dll` + `Lindo.h`，但实测：

- `LScreateEnv` 返回**错误码 2027 = LSERR_NO_VALID_LICENSE**
  （头文件里写得很清楚），说明本机的 LINGO 是**未激活的演示版**，
  编程接口调不了。
- 打开 LINGO 会先弹 **License Key 对话框**，得点「Demo」才能进主界面。

所以 API 这条路走不通（除非买 license）。

## 为什么 UIA 能用

好消息：**LINGO 的 UIA 树完整**（和嘉立创那种 Electron 应用完全不同）：
菜单（File/Solver/Window/Help）、工具栏（New/Open/Save/Solve/Solution）、
编辑区都能按名字找到。所以可以：

1. 打开 .lng 模型文件（工具栏 Open 或菜单）
2. 点 Solve
3. 从 Solver → Solution 读结果

## 能力

- 打开模型文件
- 求解
- 读解报告（从 Solution 窗口的文本里提取目标值和变量值）

## 限制

- 依赖 GUI（要有桌面会话，锁屏可能失败）
- 演示版对模型规模有限制（变量/约束数有上限）
- 读结果靠解析报告文本，格式变了要跟着改
"""
import re
import subprocess
import threading
import time
from pathlib import Path

from ..config import DATA_DIR

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_lingo():
    """找 Lingo64_17.exe。"""
    cands = [
        r"D:\software\lingo\Lingo64_17.exe",
        r"C:\LINGO64_18\Lingo64_18.exe",
        r"C:\LINGO64_17\Lingo64_17.exe",
    ]
    for c in cands:
        if Path(c).is_file():
            return Path(c)
    for base in (r"D:\software", r"C:\Program Files", r"F:\software"):
        b = Path(base)
        if not b.is_dir():
            continue
        try:
            for p in b.glob("*lingo*"):
                for exe in p.glob("Lingo64_*.exe"):
                    return exe
        except OSError:
            continue
    return None


class LingoError(Exception):
    pass


class Lingo:
    """用 UIA 操作 LINGO（演示版）。"""

    name = "lingo"

    def __init__(self, cfg):
        self.cfg = cfg.get("lingo") or {}
        self.enabled = bool(self.cfg.get("enabled", True))
        self.exe = find_lingo()
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "lingo"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.log = []

    # ---------- 可用性 ----------

    def available(self):
        return bool(self.enabled and self.exe and self.exe.is_file())

    def status(self):
        if not self.enabled:
            return "LINGO 已关闭"
        if not self.exe:
            return "找不到 Lingo64_*.exe"
        win = self._window()
        if win:
            return "LINGO 可用（已打开）"
        return "LINGO 可用（未打开）"

    def _toolbar(self, win):
        """找 LINGO 的工具栏。

        实测层级是：主窗口 → PaneControl → ToolBarControl。
        直接 win.ToolBarControl() 找不到，要往下钻。
        """
        try:
            import uiautomation as auto
        except ImportError:
            return None

        # 先试直接找
        try:
            tb = win.ToolBarControl()
            if tb.Exists(0.5):
                return tb
        except Exception:  # noqa: BLE001
            pass

        # 往下钻两层
        try:
            for c in win.GetChildren():
                try:
                    for cc in c.GetChildren():
                        if cc.ControlTypeName == "ToolBarControl":
                            return cc
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        return None

    def _window(self):
        """拿主窗口。没有返回 None。"""
        try:
            import uiautomation as auto
        except ImportError:
            return None
        for w in auto.GetRootControl().GetChildren():
            name = w.Name or ""
            if "Lingo" in name and w.ControlTypeName == "WindowControl":
                return w
        return None

    # ---------- 启动 ----------

    def open(self, timeout_s=40):
        """启动 LINGO 并过掉 license 对话框（点 Demo）。"""
        if not self.available():
            return False, self.status()

        if self._window():
            return True, "已经打开了"

        try:
            subprocess.Popen(
                [str(self.exe)],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            return False, f"启动失败：{str(exc)[:100]}"

        t0 = time.time()
        while time.time() - t0 < timeout_s:
            time.sleep(1)
            win = self._window()
            if win is None:
                continue
            # 有 license 对话框就点 Demo
            try:
                btn = win.ButtonControl(Name="Demo")
                if btn.Exists(1):
                    btn.Click()
                    time.sleep(2)
            except Exception:  # noqa: BLE001
                pass
            return True, "打开了（演示版）"
        return False, "启动超时"

    def close(self):
        """关掉 LINGO。"""
        win = self._window()
        if not win:
            return True, "本来就没开"
        try:
            win.GetWindowPattern().Close()
            return True, "关了"
        except Exception:  # noqa: BLE001
            try:
                subprocess.run(
                    ["taskkill", "/IM", "Lingo64_17.exe", "/F"],
                    capture_output=True, timeout=15,
                    creationflags=_NO_WINDOW,
                )
                return True, "强制关了"
            except Exception as exc:  # noqa: BLE001
                return False, f"关不掉：{str(exc)[:80]}"

    # ---------- 打开模型 ----------

    def open_model(self, path):
        """打开一个模型文件（.lng / .lg4）。

        用工具栏的 Open 会弹文件对话框，不好自动化；
        改用"拖放式"接口——把路径通过命令行传给它。
        已经在运行的话，先关再带参数重启。
        """
        p = Path(str(path)).expanduser()
        if not p.is_file():
            return False, f"模型文件不存在：{p}"
        if p.suffix.lower() not in (".lng", ".lg4", ".mps", ".ltx"):
            return False, "只支持 .lng / .lg4 / .mps / .ltx"

        win = self._window()
        if win:
            self.close()
            time.sleep(2)

        try:
            subprocess.Popen(
                [str(self.exe), str(p)],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            return False, f"启动失败：{str(exc)[:100]}"

        t0 = time.time()
        while time.time() - t0 < 40:
            time.sleep(1)
            w = self._window()
            if w is None:
                continue
            try:
                btn = w.ButtonControl(Name="Demo")
                if btn.Exists(1):
                    btn.Click()
                    time.sleep(2)
            except Exception:  # noqa: BLE001
                pass
            return True, f"打开了 {p.name}"
        return False, "打开超时"

    # ---------- 求解 ----------

    def solve(self, path=""):
        """求解。path 给了就先打开它。

        返回 (成功?, 结果文本)。
        """
        if not self.available():
            return False, self.status()

        if path:
            ok, note = self.open_model(path)
            if not ok:
                return False, note
            time.sleep(2)

        win = self._window()
        if not win:
            return False, "LINGO 没打开"

        # 点工具栏的 Solve。
        # 注意层级：ToolBar 藏在 PaneControl 下面，不是主窗口的直接子级
        # （实测 w.ToolBarControl() 直接找会失败）。
        clicked = False
        try:
            tb = self._toolbar(win)
            if tb is not None:
                # 注意：Solve 在 UIA 里是 CheckBoxControl 不是 ButtonControl
                # （实测列出来是 CheckBoxControl 'Solve'），用 ButtonControl
                # 去找会永远找不到。
                btn = tb.CheckBoxControl(Name="Solve")
                if not btn.Exists(1):
                    btn = tb.ButtonControl(Name="Solve")
                if btn.Exists(1):
                    btn.Click()
                    clicked = True
        except Exception:  # noqa: BLE001
            pass

        # 退路：走菜单 Solver
        if not clicked:
            try:
                menu = win.MenuBarControl()
                if menu.Exists(2):
                    solver = menu.MenuItemControl(Name="Solver")
                    if solver.Exists(2):
                        solver.Click()
                        time.sleep(1)
                        # 菜单里通常第一项就是 Solve
                        for item in solver.GetChildren():
                            if "Solve" in (item.Name or ""):
                                item.Click()
                                clicked = True
                                break
            except Exception:  # noqa: BLE001
                pass

        if not clicked:
            return False, "找不到求解按钮"

        # 等求解完成（标题栏或状态栏会变）
        time.sleep(3)
        return True, "点了求解"

    def read_solution(self):
        """读解报告。

        LINGO 求解后会把 MDI 子窗口切到 "Solution Report - <模型名>"，
        报告正文在里面的 EditControl。之前读主窗口读不到，就是找错地方了。
        """
        win = self._window()
        if not win:
            return None, "LINGO 没打开"

        # 找叫 "Solution Report - xxx" 的 MDI 子窗口
        sub = None
        try:
            for c in win.GetChildren():
                if "Solution Report" in (c.Name or ""):
                    sub = c
                    break
        except Exception:  # noqa: BLE001
            pass

        target = sub if sub is not None else win
        texts = []

        def walk(c, depth=0):
            if depth > 6:
                return
            try:
                for ch in c.GetChildren():
                    try:
                        v = ""
                        try:
                            v = ch.GetValuePattern().Value or ""
                        except Exception:  # noqa: BLE001
                            v = ""
                        if v:
                            texts.append(v)
                        elif ch.ControlTypeName in (
                            "EditControl", "DocumentControl", "TextControl"
                        ):
                            n = (ch.Name or "").strip()
                            if n:
                                texts.append(n)
                    except Exception:  # noqa: BLE001
                        pass
                    walk(ch, depth + 1)
            except Exception:  # noqa: BLE001
                pass

        walk(target)
        blob = "\n".join(texts)
        if not blob.strip():
            return None, "读不到解报告（可能还没求解）"
        return _parse_report(blob), blob[:2000]

    def make_model(self, objective, constraints=None, bounds=None,
                   sense="MAX", name="obj"):
        """生成一个 LINGO 模型文件（.lng）。

        和 LP 的写法一致：
          objective   {"x":3,"y":5}
          constraints [{"coeffs":{"x":1},"op":"<=","rhs":4}]
          bounds      {"x":[0,None]}
        """
        coeffs = objective or {}
        if not coeffs:
            raise LingoError("目标函数是空的")

        lines = ["MODEL:"]
        terms = []
        for v, k in coeffs.items():
            try:
                terms.append(f"{float(k):+g}*{v}")
            except (TypeError, ValueError):
                continue
        if not terms:
            raise LingoError("目标系数都无效")
        lines.append(
            f"{str(sense).upper()} = {' '.join(terms).lstrip('+')};"
        )

        for c in (constraints or []):
            cs = []
            for v, k in (c.get("coeffs") or {}).items():
                try:
                    cs.append(f"{float(k):+g}*{v}")
                except (TypeError, ValueError):
                    continue
            if not cs:
                continue
            op = str(c.get("op") or "<=")
            rhs = c.get("rhs", 0)
            try:
                rhs = float(rhs)
            except (TypeError, ValueError):
                rhs = 0.0
            lines.append(f"{' '.join(cs).lstrip('+')} {op} {rhs:g};")

        for v, b in (bounds or {}).items():
            try:
                lo, hi = b
            except (TypeError, ValueError):
                continue
            if lo is not None:
                lines.append(f"{v} >= {float(lo):g};")
            if hi is not None:
                lines.append(f"{v} <= {float(hi):g};")

        lines.append("END")
        lines.append("CALC:")
        lines.append(f"@WRITE('OBJ=', {name}, @NEWLINE(1));")
        lines.append("ENDCALC")

        path = self.root / f"model_{int(time.time())}.lng"
        try:
            path.write_text("\n".join(lines), encoding="utf-8")
        except OSError as exc:
            raise LingoError(f"写模型失败：{str(exc)[:100]}") from exc
        return str(path)

    def set_model_text(self, text):
        """把模型文本写进 LINGO 的编辑区。

        为什么不用命令行传文件：实测 `Lingo64_17.exe <file.lng>`
        只会开一个空白文档，参数被忽略。但编辑区是标准 EditControl，
        可以直接 SetValue 写内容——这条路可靠。
        """
        win = self._window()
        if not win:
            return False, "LINGO 没打开"
        edit = self._editor(win)
        if edit is None:
            return False, "找不到编辑区"
        try:
            edit.GetValuePattern().SetValue(str(text))
            return True, "写进去了"
        except Exception as exc:  # noqa: BLE001
            return False, f"写入失败：{str(exc)[:100]}"

    def _editor(self, win):
        """找编辑区（EditControl 或 DocumentControl）。"""
        def walk(c, depth=0):
            if depth > 6:
                return None
            try:
                for ch in c.GetChildren():
                    if ch.ControlTypeName in ("DocumentControl", "EditControl"):
                        return ch
                    r = walk(ch, depth + 1)
                    if r is not None:
                        return r
            except Exception:  # noqa: BLE001
                pass
            return None

        return walk(win)

    def solve_text(self, text):
        """往编辑区写模型 → 求解 → 读结果。最可靠的路径。"""
        ok, note = self.open()
        if not ok:
            return False, note
        time.sleep(1)
        ok, note = self.set_model_text(text)
        if not ok:
            return False, note
        time.sleep(0.5)
        ok, note = self.solve()
        if not ok:
            return False, note
        time.sleep(3)
        parsed, raw = self.read_solution()
        if parsed is None:
            return False, raw
        return True, parsed

    def solve_model(self, objective, constraints=None, bounds=None,
                    sense="MAX"):
        """生成模型文本 → 写入编辑区 → 求解 → 读结果。"""
        path = self.make_model(objective, constraints, bounds, sense)
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            return False, f"读不了模型：{str(exc)[:80]}"
        finally:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
        return self.solve_text(text)


def _parse_report(text):
    """从 LINGO 解报告里抠目标值和变量值。

    坑：UIA 读出来的报告正文是用 **\r** 分隔行的（不是 \n），
    直接 splitlines() 会把它当成一大段，正则匹配不到变量行。
    所以先统一换成 \n。

    报告的样子大致是：
        Objective value:                      36.00000
        Variable           Value        Reduced Cost
                   X        2.000000            0.000000
                   Y        6.000000            0.000000
    """
    if not text:
        return None, "报告为空"

    # \r\n 和单独的 \r 都换成 \n
    norm = str(text).replace("\r\n", "\n").replace("\r", "\n")
    # UIA 有时会在每个字段之间插换行，把连续空行压掉
    norm = re.sub(r"\n{2,}", "\n", norm)

    out = {"objective": None, "variables": {}, "raw_len": len(text)}

    m = re.search(
        r"Objective\s+value\s*[:：]\s*(-?[\d.]+(?:[eE][+-]?\d+)?)",
        norm, re.I,
    )
    if m:
        try:
            out["objective"] = float(m.group(1))
        except ValueError:
            pass

    # 变量表。两种可能的样子都要认：
    #   1) "X  2.000000  0.000000"（变量名在前面）
    #   2) "       X  2.000000"（缩进后跟变量名）
    for line in norm.split("\n"):
        s = line.strip()
        if not s:
            continue
        # 跳过表头和说明行
        if re.match(r"^(Variable|Value|Reduced|Objective|Infeasibilit)",
                    s, re.I):
            continue
        m2 = re.match(
            r"^([A-Za-z_]\w*)\s+(-?\d+\.?\d*(?:[eE][+-]?\d+)?)"
            r"(?:\s+-?\d+\.?\d*)?$",
            s,
        )
        if m2:
            try:
                out["variables"][m2.group(1)] = float(m2.group(2))
            except ValueError:
                continue

    out["ok"] = out["objective"] is not None
    return out


def format_result(res):
    """把结果排成人话。"""
    if not res:
        return "没有结果"
    lines = []
    if res.get("objective") is not None:
        lines.append(f"目标值：{res['objective']:.6g}")
    if res.get("variables"):
        lines.append("变量：")
        for k, v in list(res["variables"].items())[:20]:
            lines.append(f"  {k} = {v:.6g}")
    return "\n".join(lines) or "没读到结果"
