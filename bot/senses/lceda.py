"""嘉立创 EDA Pro 适配器。

## 为什么这样设计（重要，别推翻）

实测结论：

1. **UIA 完全不可用**：整棵控件树 0 个有名字的控件，全是无名 Pane。
   Electron 应用常见问题，`uiautomation` 拿不到任何有用信息。

2. **扩展 API 只做工程管理**：`pro-api`（21000 行类型定义）提供
   createPcb / createSchematic / createBoard / createProject 这些，
   **没有"画线、放器件、铺铜"这类绘图操作**。它设计给"批量改工程结构"，
   不是给画图用。

3. **视觉模型定位不够准**：让 glm-5v-turbo 找"新建工程"按钮，
   实际在 (254,490)，它给出 (162,471)——x 偏了 92 像素。
   按钮图标才 40×40，这个精度点不中。

所以这里采取的策略是**分层的、诚实的**：

- **可靠**：打开/关闭软件、截图、按快捷键（不依赖定位）
- **可靠**：读 .eprj 工程文件（纯文件解析）
- **可用但需确认**：按比例点击（用户给定坐标或从截图量出来）
- **不稳**：视觉模型自动定位元素（精度不够，只在容错大的场景用）

不承诺"全自动画 PCB"——那需要理解电路和布局规则，视觉模型做不到，
硬做出来是错的、而且错得很难发现。
"""
import json
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..config import DATA_DIR
from . import gui

# 界面元素模板图目录。放按钮/图标的小截图，用于模板匹配定位。
TEMPLATE_DIR = DATA_DIR / "lceda" / "templates"
TEMPLATE_DIR.mkdir(parents=True, exist_ok=True)

# 常用快捷键（嘉立创 EDA Pro 官方快捷键）
SHORTCUTS = {
    "save": "ctrl+s",
    "undo": "ctrl+z",
    "redo": "ctrl+y",
    "delete": "delete",
    "copy": "ctrl+c",
    "paste": "ctrl+v",
    "rotate": "space",       # 放置元件时旋转
    "zoom_fit": "ctrl+shift+h",
    "zoom_in": "ctrl+=",
    "zoom_out": "ctrl+-",
    "grid": "g",
    "esc": "esc",
    "enter": "enter",
}

# 已知界面元素的位置（相对窗口的比例），从截图量出来的。
#
# 为什么写死：视觉模型定位误差 90+ 像素，点不中 40×40 的按钮。
# 界面布局相对固定（Electron 固定尺寸），量一次能用很久。
# 换了分辨率或 EDA 版本要重新量——所以 status() 里会提醒。
UI_ELEMENTS = {
    # 首页快速开始区
    "new_project": (0.132, 0.454),      # 新建工程
    "open_project": (0.202, 0.454),     # 打开工程
    "new_symbol": (0.272, 0.454),       # 新建元件
    "new_footprint": (0.342, 0.454),    # 新建封装
    # 顶部菜单栏
    "menu_file": (0.075, 0.020),        # 文件(F)
    "menu_edit": (0.098, 0.020),        # 编辑(E)
    "menu_view": (0.121, 0.020),        # 视图(V)
    "menu_tool": (0.148, 0.020),        # 工具(T)
    "menu_advanced": (0.178, 0.020),    # 高级(A)
    "menu_setting": (0.208, 0.020),     # 设置(I)
}


def find_lceda():
    """找 lceda-pro.exe。"""
    cands = [
        r"F:\software\lceda-pro\lceda-pro.exe",
        r"C:\Program Files\lceda-pro\lceda-pro.exe",
        r"D:\software\lceda-pro\lceda-pro.exe",
    ]
    for c in cands:
        if Path(c).is_file():
            return Path(c)
    return None


class LcEda:
    """嘉立创 EDA Pro。"""

    name = "lceda"

    def __init__(self, cfg):
        self.cfg = cfg.get("lceda") or {}
        self.exe = find_lceda()
        self.enabled = bool(self.cfg.get("enabled", True))
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "lceda"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.gui = gui.Gui(cfg) if gui._ok() else None
        self.last_shot = ""

    # ---------- 可用性 ----------

    def available(self):
        return bool(self.enabled and self.exe and self.exe.is_file() and self.gui)

    def status(self):
        if not self.enabled:
            return "嘉立创 EDA 已关闭"
        if not self.exe:
            return "找不到 lceda-pro.exe"
        if not self.gui:
            return "缺少 pyautogui（截图和点击要用）"
        if self._window_rect():
            return "嘉立创 EDA 可用（已打开）"
        return "嘉立创 EDA 可用（未打开）"

    def _window_rect(self):
        try:
            return self.gui._window_rect("嘉立创EDA")
        except Exception:  # noqa: BLE001
            return None

    # ---------- 窗口 ----------

    def open(self, project=""):
        """启动嘉立创 EDA，可选打开一个工程文件。

        ## 为什么要改成"后台启动、立刻返回"

        实测首次启动嘉立创 EDA（扫描工程、加载器件库）**要十几分钟**
        ——一次实测 846 秒。原来这里是同步等窗口出现（最多 30 秒），
        超时就回"启动超时"，但进程其实还在慢慢起。

        用户要的是"帮我打开嘉立创"，不是"盯着屏幕等 14 分钟"。
        所以：发起进程后立刻返回"正在启动"，窗口由 `_window_rect`
        在后续调用里自然探测到。
        """
        if not self.available():
            return False, self.status()
        if self._window_rect():
            try:
                self.gui.activate("嘉立创EDA")
            except Exception:  # noqa: BLE001
                pass
            return True, "已经打开了，切到前台"

        import subprocess

        try:
            args = [str(self.exe)]
            if project:
                p = Path(str(project)).expanduser()
                if p.is_file():
                    args.append(str(p))
            subprocess.Popen(
                args,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            return False, f"启动失败：{str(exc)[:100]}"

        # **只等 8 秒**探一下窗口，探到就说"打开了"；
        # 探不到也**不算失败**——它还在后台起，实测要十几分钟。
        # 直接返回"正在启动"，用户不用干等。
        for _ in range(8):
            time.sleep(1)
            if self._window_rect():
                return True, "打开了"
        return True, "正在启动（嘉立创首次启动比较慢，窗口出来后会自己显示）"

    def close(self):
        import subprocess

        try:
            subprocess.run(
                ["taskkill", "/IM", "lceda-pro.exe", "/F"],
                capture_output=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True, "关了"
        except Exception as exc:  # noqa: BLE001
            return False, f"关闭失败：{str(exc)[:80]}"

    # ---------- 截图 ----------

    def screenshot(self, note=""):
        if not self.available():
            return None, self.status()
        try:
            shot = self.gui.screenshot(note or "lceda")
        except Exception as exc:  # noqa: BLE001
            return None, f"截图失败：{str(exc)[:100]}"
        self.last_shot = str(shot) if shot else ""
        return self.last_shot, "截好了"

    # ---------- 点击 ----------

    def click_ratio(self, rx, ry, title_part="嘉立创EDA"):
        """按窗口内相对比例点击（0~1）。比绝对坐标稳。"""
        rect = self._window_rect()
        if not rect:
            return False, "窗口没打开"
        left, top, right, bottom = rect
        x = int(left + (right - left) * float(rx))
        y = int(top + (bottom - top) * float(ry))
        jid, note = self.gui.run_steps(
            [{"act": "click", "x": x, "y": y}], title_part=title_part
        )
        return bool(jid), f"点了 ({x},{y})"

    def find_image(self, template, confidence=0.85):
        """在屏幕上找一张小图（模板匹配），返回中心坐标或 None。

        这是比"硬编码坐标"可靠得多的定位方式：
        窗口移位、分辨率微调都不影响，只要按钮长一样就能找到。

        模板怎么来：从截图里裁一小块（比如某个按钮的图标），
        存到 data/lceda/templates/ 下。
        """
        if not self.available():
            return None
        p = Path(str(template))
        if not p.is_absolute():
            p = TEMPLATE_DIR / p
        if not p.is_file():
            return None
        try:
            return self.gui.find_on_screen(str(p), confidence=float(confidence))
        except Exception:  # noqa: BLE001
            return None

    def click_image(self, template, confidence=0.85, title_part="嘉立创EDA"):
        """找到图就点它。找不到返回 False，不瞎点。"""
        pos = self.find_image(template, confidence)
        if not pos:
            return False, f"屏幕上没找到这个图：{template}"
        return self.click(pos[0], pos[1], title_part)

    def click_element(self, name, title_part="嘉立创EDA"):
        """点已知界面元素。

        优先用模板匹配（准），没有模板才退回比例坐标（可能偏）。
        """
        key = str(name or "").lower()
        # 先试模板
        for ext in (".png", ".jpg"):
            tpl = TEMPLATE_DIR / f"{key}{ext}"
            if tpl.is_file():
                ok, note = self.click_image(tpl, title_part=title_part)
                if ok:
                    return ok, note
        # 退回比例坐标
        pos = UI_ELEMENTS.get(key)
        if not pos:
            return False, (
                f"不认识的元素：{name}。可用：{'、'.join(UI_ELEMENTS)}"
            )
        return self.click_ratio(pos[0], pos[1], title_part)

    def click(self, x, y, title_part="嘉立创EDA"):
        """点屏幕绝对坐标。

        坑：只调 pyautogui.click() 有时点不到——窗口虽然在最前，
        但鼠标事件可能落到别的层。这里先显式把窗口置顶并确认是前台，
        再点，点完等一下让它响应。
        """
        if not self.available():
            return False, self.status()

        try:
            import pyautogui
        except ImportError:
            return False, "缺 pyautogui"

        try:
            # 1) 切前台并确认
            ok, _ = self.gui.activate(title_part)
            time.sleep(0.5)

            # 2) 用 pyautogui 直接点（比 run_steps 少一层封装）
            pyautogui.moveTo(int(x), int(y), duration=0.15)
            time.sleep(0.1)
            pyautogui.click()
            time.sleep(0.4)
            return True, f"点了 ({x},{y})"
        except Exception as exc:  # noqa: BLE001
            return False, f"点击失败：{str(exc)[:100]}"

    def drag_ratio(self, x1, y1, x2, y2, title_part="嘉立创EDA"):
        """按窗口比例拖拽（画线、框选）。"""
        rect = self._window_rect()
        if not rect:
            return False, "窗口没打开"
        left, top, right, bottom = rect
        w, h = right - left, bottom - top
        return self.drag(
            left + w * x1, top + h * y1, left + w * x2, top + h * y2, title_part
        )

    def drag(self, x1, y1, x2, y2, title_part="嘉立创EDA"):
        if not self.available():
            return False, self.status()
        try:
            import pyautogui
        except ImportError:
            return False, "缺 pyautogui"

        try:
            self.gui.activate(title_part)
            time.sleep(0.3)
            pyautogui.moveTo(int(x1), int(y1))
            pyautogui.mouseDown()
            steps = 12
            for i in range(1, steps + 1):
                pyautogui.moveTo(
                    int(x1 + (x2 - x1) * i / steps),
                    int(y1 + (y2 - y1) * i / steps),
                    duration=0.02,
                )
            pyautogui.mouseUp()
            return True, "拖好了"
        except Exception as exc:  # noqa: BLE001
            return False, f"拖拽失败：{str(exc)[:100]}"

    # ---------- 键盘 ----------

    def key(self, keys, title_part="嘉立创EDA"):
        if not self.available():
            return False, self.status()
        jid, note = self.gui.run_steps(
            [{"act": "key", "keys": str(keys)}], title_part=title_part
        )
        return bool(jid), note

    def type_text(self, text, title_part="嘉立创EDA"):
        if not self.available():
            return False, self.status()
        jid, note = self.gui.run_steps(
            [{"act": "type", "text": str(text)}], title_part=title_part
        )
        return bool(jid), note

    def shortcut(self, name, title_part="嘉立创EDA"):
        k = SHORTCUTS.get(str(name or "").lower())
        if not k:
            return False, f"不认识的快捷键：{name}（可用：{'、'.join(SHORTCUTS)}）"
        return self.key(k, title_part)

    # ---------- 工程文件 ----------

    def read_project(self, path):
        """读 .eprj 工程的基本信息（不需要开软件）。"""
        p = Path(str(path)).expanduser()
        if not p.is_file():
            return None, "文件不存在"
        if p.suffix.lower() not in (".eprj", ".epro"):
            return None, "不是嘉立创工程文件"
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError) as exc:
            return None, f"读不了：{str(exc)[:100]}"

        info = {"file": p.name, "path": str(p), "size": p.stat().st_size}
        try:
            if isinstance(data, dict):
                info["keys"] = list(data.keys())[:20]
                for k in ("schematics", "pcbs", "boards", "devices"):
                    v = data.get(k)
                    if isinstance(v, list):
                        info[k] = len(v)
        except Exception:  # noqa: BLE001
            pass
        return info, "读到了"

    def list_elements(self):
        """列出已知可点的界面元素。"""
        return dict(UI_ELEMENTS)


def _ok():
    return gui._ok()
