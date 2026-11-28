"""GUI 自动化：直接操作屏幕和键鼠，用来驱动没有 API 的软件。

为什么需要它：
SolidWorks/Blender/Keil 这些有 API，但很多软件没有——
FinalMesh、Cinema 4D、SPSS、MeshLab 只能靠点界面。

安全边界（重要）：
1. **只对白名单窗口操作**。不能乱点系统设置、浏览器密码框之类。
2. **危险按键永不放行**：Win 键、Alt+F4、Ctrl+Alt+Del、电源键。
3. **坐标有边界**，不能点到屏幕外。
4. **每次操作前截图留证**，出问题能查。
5. **单次任务有步数上限**，防止鬼打墙无限点击。

已知限制：
- 需要桌面处于解锁状态且目标窗口在前台
- 分辨率变化会导致坐标失效（所以优先用控件名，坐标是次选）
"""

import io
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..config import DATA_DIR

# 允许操作的窗口标题关键词（白名单）
ALLOWED_WINDOWS = (
    "solidworks", "blender", "lceda", "嘉立创", "keil", "uvision",
    "origin", "autocad", "creo", "bambu", "finalmesh", "cinema 4d",
    "meshlab", "spss", "pycharm", "visual studio", "obs studio",
    "lingo", "imagemagick", "notepad", "记事本", "计算器", "calculator",
)

# 永不发送的按键组合
FORBIDDEN_KEYS = {
    "win", "winleft", "winright", "lwin", "rwin",
    "alt+f4", "ctrl+alt+del", "ctrl+alt+delete",
    "alt+tab",  # 会切走焦点，导致后续操作全部错位
}

MAX_STEPS = 40


class GuiError(Exception):
    pass


def _ok():
    try:
        import pyautogui  # noqa: F401
        import uiautomation  # noqa: F401

        return True
    except ImportError:
        return False


class Gui:
    """点界面。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("gui") or {}
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "gui"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.enabled = bool(self.cfg.get("enabled", True))
        self.pause = float(self.cfg.get("pause_s", 0.4))  # 每步之间停顿
        self.screenshot_each = bool(self.cfg.get("screenshot_each", True))

        if _ok():
            import pyautogui

            pyautogui.FAILSAFE = True  # 鼠标甩到左上角可紧急停止
            pyautogui.PAUSE = self.pause

    def available(self):
        return bool(self.enabled and _ok())

    def status(self):
        if not self.enabled:
            return "GUI 自动化已关闭"
        if not _ok():
            return "缺少 pyautogui / uiautomation"
        return "GUI 自动化可用"

    # ---------- 窗口 ----------

    def list_windows(self):
        """列出可见窗口，标注哪些允许操作。"""
        import uiautomation as auto

        out = []
        try:
            for w in auto.GetRootControl().GetChildren():
                try:
                    name = w.Name or ""
                    if not name.strip():
                        continue
                    rect = w.BoundingRectangle
                    out.append(
                        {
                            "title": name[:80],
                            "allowed": self._is_allowed(name),
                            "rect": [rect.left, rect.top, rect.right, rect.bottom],
                        }
                    )
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        return out[:40]

    def _is_allowed(self, title):
        low = str(title or "").lower()
        return any(k in low for k in ALLOWED_WINDOWS)

    def activate(self, title_part):
        """把目标窗口提到前台。"""
        import uiautomation as auto

        if not self._is_allowed(title_part):
            return False, f"这个窗口不在允许范围内：{title_part}"

        try:
            w = auto.WindowControl(searchDepth=1, SubName=str(title_part))
            if not w.Exists(2):
                w = auto.WindowControl(searchDepth=2, Name=str(title_part))
            if not w.Exists(2):
                return False, f"找不到窗口：{title_part}"
            w.SetActive()
            w.SetTopmost(True)
            time.sleep(0.6)
            w.SetTopmost(False)
            return True, "已切到前台"
        except Exception as exc:  # noqa: BLE001
            return False, f"激活失败：{str(exc)[:100]}"

    # ---------- 操作 ----------

    def run_steps(self, steps, title_part=""):
        """按顺序执行一组操作。

        steps 是列表，每项：
          {"act":"click","x":100,"y":200}
          {"act":"click_text","text":"确定"}
          {"act":"type","text":"hello"}
          {"act":"key","keys":"ctrl+s"}
          {"act":"wait","seconds":2}
          {"act":"screenshot"}
        """
        if not self.available():
            return None, self.status()

        if not isinstance(steps, list) or not steps:
            return None, "没给出操作步骤"
        if len(steps) > MAX_STEPS:
            return None, f"步骤太多（上限 {MAX_STEPS}）"

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)

        log = []
        if title_part:
            ok, note = self.activate(title_part)
            log.append(f"[激活] {note}")
            if not ok:
                return None, note

        import pyautogui

        # 拿到目标窗口的矩形，坐标按「窗口内相对位置」算
        win_rect = self._window_rect(title_part) if title_part else None
        if title_part and not win_rect:
            return None, f"拿不到窗口位置：{title_part}"

        shots = []
        for i, st in enumerate(steps):
            if not isinstance(st, dict):
                continue
            act = str(st.get("act") or st.get("type") or "").lower()
            try:
                if act == "click":
                    # 坐标是相对窗口左上角的偏移，不是全屏坐标
                    rx, ry = int(st.get("x", 0)), int(st.get("y", 0))
                    if win_rect:
                        x = win_rect[0] + rx
                        y = win_rect[1] + ry
                        w = win_rect[2] - win_rect[0]
                        h = win_rect[3] - win_rect[1]
                        if not (0 <= rx < w and 0 <= ry < h):
                            log.append(
                                f"[{i}] 相对坐标 ({rx},{ry}) 超出窗口 {w}x{h}，跳过"
                            )
                            continue
                    else:
                        x, y = rx, ry
                    if not self._in_screen(x, y):
                        log.append(f"[{i}] click ({x},{y}) 超出屏幕，跳过")
                        continue
                    # 点之前确认目标窗口还在前台，否则会点错
                    if title_part and not self._is_foreground(title_part):
                        self.activate(title_part)
                        time.sleep(0.4)
                    pyautogui.click(x, y)
                    log.append(f"[{i}] 点击窗口内 ({rx},{ry}) → 屏幕 ({x},{y})")

                elif act in ("click_text", "clicktext"):
                    text = str(st.get("text") or "")
                    hit = self._click_by_text(text)
                    log.append(f"[{i}] 点文字「{text}」: {'成功' if hit else '没找到'}")

                elif act == "type":
                    txt = str(st.get("text") or "")
                    ok = self._type_text(txt)
                    log.append(
                        f"[{i}] 输入 {len(txt)} 字符"
                        + ("" if ok else "（失败，可能焦点不对）")
                    )

                elif act == "key":
                    keys = str(st.get("keys") or "").lower().strip()
                    if keys in FORBIDDEN_KEYS or any(
                        f in keys for f in ("win", "alt+f4", "ctrl+alt+del")
                    ):
                        log.append(f"[{i}] 按键 {keys} 被禁止")
                        continue
                    parts = [p.strip() for p in keys.split("+") if p.strip()]
                    if len(parts) > 1:
                        pyautogui.hotkey(*parts)
                    else:
                        pyautogui.press(parts[0])
                    log.append(f"[{i}] 按键 {keys}")

                elif act == "wait":
                    sec = float(st.get("seconds") or 1)
                    sec = max(0.1, min(30, sec))
                    time.sleep(sec)
                    log.append(f"[{i}] 等 {sec}s")

                elif act == "screenshot":
                    p = outdir / f"step_{i:02d}.png"
                    pyautogui.screenshot(str(p))
                    shots.append(str(p))
                    log.append(f"[{i}] 截图")

                else:
                    log.append(f"[{i}] 不认识的操作：{act}")
            except Exception as exc:  # noqa: BLE001
                log.append(f"[{i}] 失败：{str(exc)[:100]}")

            if self.screenshot_each:
                try:
                    p = outdir / f"auto_{i:02d}.png"
                    pyautogui.screenshot(str(p))
                    shots.append(str(p))
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(self.pause)

        # 最后再来一张
        final = outdir / "final.png"
        try:
            pyautogui.screenshot(str(final))
            shots.append(str(final))
        except Exception:  # noqa: BLE001
            pass

        return {
            "job": job_id,
            "log": log,
            "shots": shots,
            "final": str(final) if final.exists() else None,
        }, f"执行了 {len(log)} 步"



    def _type_text(self, txt):
        """输入文字。

        pyautogui.write() 只支持 ASCII，中文和很多符号会静默丢失。
        所以优先走剪贴板粘贴：先把文本放进剪贴板，再按 Ctrl+V。
        """
        import time as _t

        txt = str(txt or "")
        if not txt:
            return True

        # 纯 ASCII 且没有换行：直接打字（更快、不污染剪贴板）
        if all(ord(c) < 128 for c in txt) and chr(10) not in txt:
            import pyautogui

            try:
                pyautogui.write(txt, interval=0.02)
                return True
            except Exception:  # noqa: BLE001
                pass

        # 其它情况走剪贴板
        try:
            import pyperclip
            import pyautogui

            old = ""
            try:
                old = pyperclip.paste()
            except Exception:  # noqa: BLE001
                pass
            pyperclip.copy(txt)
            _t.sleep(0.1)
            pyautogui.hotkey("ctrl", "v")
            _t.sleep(0.15)
            # 恢复原剪贴板，别留垃圾
            if old:
                try:
                    pyperclip.copy(old)
                except Exception:  # noqa: BLE001
                    pass
            return True
        except Exception:  # noqa: BLE001
            return False

    def _window_rect(self, title_part):
        """拿目标窗口的屏幕矩形 [left, top, right, bottom]。"""
        import uiautomation as auto

        try:
            w = auto.WindowControl(searchDepth=1, SubName=str(title_part))
            if not w.Exists(2):
                w = auto.WindowControl(searchDepth=2, Name=str(title_part))
            if not w.Exists(2):
                return None
            r = w.BoundingRectangle
            return [r.left, r.top, r.right, r.bottom]
        except Exception:  # noqa: BLE001
            return None

    def _is_foreground(self, title_part):
        """目标窗口现在是不是在最前面（没被别的窗口挡住）。"""
        import uiautomation as auto

        try:
            fg = auto.GetForegroundControl()
            if not fg:
                return False
            name = (fg.Name or "") + " " + (fg.ClassName or "")
            return str(title_part).lower() in name.lower()
        except Exception:  # noqa: BLE001
            return False

    def _in_screen(self, x, y):
        import pyautogui

        w, h = pyautogui.size()
        return 0 <= x < w and 0 <= y < h

    def _click_by_text(self, text):
        """按控件名找按钮并点击。比坐标可靠。"""
        if not text:
            return False
        import uiautomation as auto

        try:
            ctrl = auto.ButtonControl(SubName=text, searchDepth=12)
            if not ctrl.Exists(3):
                ctrl = auto.Control(SubName=text, searchDepth=12)
            if ctrl.Exists(2):
                ctrl.Click()
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    # ---------- 读屏 ----------

    def screenshot(self, name=""):
        """截一张当前屏幕。返回路径。"""
        if not self.available():
            return None
        import pyautogui

        stamp = name or datetime.now().strftime("%H%M%S")
        p = self.root / f"shot_{stamp}.png"
        try:
            pyautogui.screenshot(str(p))
            return str(p) if p.exists() else None
        except Exception:  # noqa: BLE001
            return None

    def find_on_screen(self, image_path, confidence=0.85):
        """在屏幕上找一张图的位置。找不到返回 None。"""
        if not self.available():
            return None
        import pyautogui

        try:
            loc = pyautogui.locateCenterOnScreen(
                str(image_path), confidence=confidence
            )
            return [loc.x, loc.y] if loc else None
        except Exception:  # noqa: BLE001
            return None
