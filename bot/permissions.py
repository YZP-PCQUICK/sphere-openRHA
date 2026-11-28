"""权限分级：谁能对哪些软件做什么，需不需要用户点头。

三档，和 guard.py 的 allow/ask/deny 对齐但语义不同——
这里管的是「对已有资产的改动」，不是「命令危不危险」。

    new      从零新建（新建模型、新建工程、新建板子）
             → 直接做，做完告诉用户一声
    modify   改用户已有的东西（改模型、改代码、改板子）
             → 必须先问，用户确认了才做
    never    永远不做（烧录属于这一类，除非本次明确确认）

为什么要区分 new / modify：
机器人自己从零做的东西，做坏了删掉重来就行，没有损失。
但用户的模型和代码是他攒了很久的，改坏了代价很高。
所以同一个"保存"操作，写新文件和覆盖旧文件是完全不同的风险等级。
"""

import threading
import time
import uuid
from pathlib import Path

# 等级
NEW = "new"
MODIFY = "modify"
NEVER = "never"

# 各软件支持的操作及其等级
# 键是动作名，值是 (等级, 中文说明)
ACTIONS = {
    # ---------- SolidWorks ----------
    "sw_inspect": (NEW, "看模型信息"),
    "sw_export": (NEW, "导出成别的格式"),
    "sw_create": (NEW, "从零建一个新模型"),
    "sw_modify": (MODIFY, "改已有模型"),
    "sw_save_as": (NEW, "另存为新文件"),

    # ---------- Keil ----------
    "keil_build": (NEW, "编译工程"),
    "keil_edit": (MODIFY, "改工程代码"),
    "keil_download": (MODIFY, "烧录到板子"),
    "keil_option": (MODIFY, "改工程配置"),

    # ---------- Blender ----------
    "blender_create": (NEW, "建新模型"),
    "blender_edit": (MODIFY, "改已有 .blend"),

    # ---------- CAD（ezdxf）----------
    "cad_create": (NEW, "新建图纸"),
    "cad_inspect": (NEW, "看图纸信息"),
    "cad_modify": (MODIFY, "改已有图纸"),

    # ---------- Origin ----------
    "origin_create": (NEW, "画数据图"),
    "origin_inspect": (NEW, "看现有工程"),
    "origin_modify": (MODIFY, "改已有工程"),

    # ---------- 嘉立创 ----------
    "eda_create": (NEW, "新建板子"),
    "eda_modify": (MODIFY, "改已有板子"),
}


class PermissionError_(Exception):
    """没权限做这件事。"""


class Permissions:
    """判定某次操作需不需要用户确认，并保管待确认的请求。

    待确认请求有有效期（默认 10 分钟），过期自动作废——
    避免用户很久以后随手回个"好"，把一件早就忘了的事执行了。
    """

    def __init__(self, cfg):
        self.cfg = cfg.get("permissions") or {}
        self.ttl = int(self.cfg.get("confirm_ttl_s", 600))
        self.pending = {}
        self.lock = threading.RLock()
        # 用户永久授权过的动作（比如他明确说过"以后烧录不用问我"）
        self.trusted = set(self.cfg.get("trusted_actions") or [])

    # ---------- 判定 ----------

    def level_of(self, action):
        entry = ACTIONS.get(action)
        return entry[0] if entry else NEVER

    def describe(self, action):
        entry = ACTIONS.get(action)
        return entry[1] if entry else "未知操作"

    def check(self, action, target=""):
        """判定一次操作。返回 (是否需要确认, 说明)。

        不需要确认时直接放行；需要确认时调用方要先 ask() 登记。
        """
        level = self.level_of(action)
        desc = self.describe(action)

        if action in self.trusted:
            return False, f"{desc}（已获长期授权）"

        if level == NEW:
            return False, desc
        if level == MODIFY:
            return True, desc
        return True, f"{desc}（需要每次都确认）"

    def is_never(self, action):
        return self.level_of(action) == NEVER

    # ---------- 待确认 ----------

    def ask(self, action, target, detail="", params=None):
        """登记一个待确认请求，返回 id。

        params 是执行时真正要用的参数，和 detail（给人看的说明）分开存，
        免得把给人看的文字反过来当参数解析。
        """
        rid = uuid.uuid4().hex[:6]
        with self.lock:
            self._purge()
            self.pending[rid] = {
                "action": action,
                "target": str(target),
                "detail": str(detail)[:300],
                "params": params or {},
                "at": time.time(),
                "desc": self.describe(action),
            }
        return rid

    def take(self, rid=None):
        """取走一个待确认请求。不传 rid 就取最早的那个。"""
        with self.lock:
            self._purge()
            if rid and rid in self.pending:
                return self.pending.pop(rid)
            if self.pending:
                oldest = min(self.pending, key=lambda k: self.pending[k]["at"])
                return self.pending.pop(oldest)
        return None

    def peek(self):
        with self.lock:
            self._purge()
            if not self.pending:
                return None
            oldest = min(self.pending, key=lambda k: self.pending[k]["at"])
            return self.pending[oldest]

    def cancel_all(self):
        with self.lock:
            n = len(self.pending)
            self.pending.clear()
            return n

    def _purge(self):
        now = time.time()
        for rid in list(self.pending):
            if now - self.pending[rid]["at"] > self.ttl:
                self.pending.pop(rid, None)

    # ---------- 描述给人看 ----------

    def pretty(self, item):
        """把待确认请求说成一句用户能看懂的话。"""
        if not item:
            return ""
        desc = item.get("desc") or "这件事"
        target = Path(item.get("target") or "").name
        detail = item.get("detail") or ""
        bits = [f"要{desc}"]
        if target:
            bits.append(f"「{target}」")
        line = "".join(bits)
        if detail:
            line += f"\n{detail}"
        return line


def classify_path(action_new, action_modify, path, protected_roots=None):
    """根据目标文件在不在「已有资产」里，判断这是新建还是修改。

    protected_roots 里的东西一律按修改算——那是用户的地盘。
    """
    p = Path(str(path or "")).expanduser()
    exists = p.exists()
    if protected_roots:
        for root in protected_roots:
            try:
                p.resolve().relative_to(Path(str(root)).expanduser().resolve())
                return action_modify if exists else action_new
            except (ValueError, OSError):
                continue
    return action_modify if exists else action_new
