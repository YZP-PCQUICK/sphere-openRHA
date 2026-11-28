import json
import os
import random
import re
import subprocess
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from . import pending as pending_store
from .config import ROOT
from .engine import MemoryKeeper
from .spec import canon as spec_canon

# 会登记"后台任务已启动"的 pending 表。用来判断一次工具调用到底有没有
# 真的启动东西（见 _handle_message 里"没话可说"那段的判据）。
_PENDING_TABLES = (
    ("blender", "_pending_blender"), ("sw", "_pending_sw"),
    ("keil", "_pending_keil"), ("cad", "_pending_cad"),
    ("origin", "_pending_origin"),
)


def _strip_marker(raw, m, end=None):
    """把【标签】连同它后面的 JSON 从要发出去的话里去掉。

    end 是 JSON 结束位置；解析失败时传 None，就从标签之后整段砍掉，
    免得用户看到半截 JSON 或者技术字段。
    """
    head = raw[: m.start()]
    tail = raw[end:] if end is not None else ""
    cleaned = (head + tail).strip()
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


# 工具标记 → 给人看的一句话。用户永远不该看到标记本身。
# 走到这里的含义是"**这个标记没有任何工具认领**"，不一定是功能坏了
# （可能是参数格式不认），所以措辞只到"没办成"，不咬定"没装好"。
_MARKER_WHY = {
    "网页": "这次没打开网页",
    "图表": "这次没画成图",
    "编译": "这次没编译成",
    "PCB": "这次没画成板子",
    "实体": "这次没建成零件",
    "建模": "这次没建成模型",
    "图纸": "这次没画成图",
    "图片": "这次没处理成图片",
    "发文件": "文件没发出去",
    "执行": "这条命令没执行",
    "外挂": "外挂没接上",
    "委派": "委派没接上",
    "我的微信": "操作微信这边关着",
    "我的QQ": "操作 QQ 这边关着",
    "嘉立创": "嘉立创这边没接上",
    "查": "这次没查到",
}


def _strip_unhandled_markers(text):
    """把没被任何工具认领的标记，换成一句人话。

    每个 try_xxx 在"本机没这个能力"时都 `return text, False`，把标记
    原样放回去。走到这里还没被认领，就说明它真的执行不了——与其让
    用户看到 `【网页】{"op":"读","q":"Python 3.13"}`，不如直说没装。
    """
    s = str(text or "")
    if not s or "【" not in s:
        return s

    hit = None
    for tag in _MARKER_WHY:
        if "【" + tag + "】" in s:
            hit = tag
            break
    if not hit:
        return s

    body = re.sub(r"【" + re.escape(hit) + r"】\s*\{.*", "", s, flags=re.S)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    why = _MARKER_WHY[hit]
    if body:
        return body + "\n\n" + why + "。"
    return why + "，换个方式试试？"


def _scan_json_object(text, start):
    """从 start 开始找第一个 JSON 对象，按括号配对取完整片段。

    模型给的 JSON 里嵌套花括号，正则截不准，只能数括号。
    返回 (解析后的 dict 或 None, 对象结束的位置)。
    """
    if start >= len(text) or text[start] != "{":
        return None, start
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                raw = text[start : i + 1]
                try:
                    return _prep(json.loads(raw)), i + 1
                except ValueError:
                    pass
                # 模型偶尔打出全角标点或末尾多逗号，救一下
                try:
                    return _prep(json.loads(_fix_json(raw))), i + 1
                except ValueError:
                    return None, i + 1
    # 括号没配平 = 输出被 token 上限截断。实测"建一个厨房场景"
    # 在 8000 预算下断在最后一个水龙头立柱，前面 20 多个构件
    # 明明都完整，整段却作废，用户只收到"参数没看懂"。
    # 截断前最后一个完整对象的逗号处收尾，能保住多少保住多少。
    salvaged = _salvage_truncated(text[start:])
    return (_prep(salvaged), len(text)) if salvaged else (None, start)


def _salvage_truncated(body):
    """把截断的 JSON 在最后一个完整元素处收尾。返回 dict 或 None。

    只按"数组元素刚好闭合"的位置切，缺口处丢掉的半截对象不要。
    切完要按当时的括号栈补齐 `]` `}`——只补花括号会漏掉 shapes 的
    方括号，还是解析不出来。
    """
    if not body.startswith("{"):
        return None
    stack = []
    in_str = False
    esc = False
    cuts = []
    for i, ch in enumerate(body):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack or (ch == "}" and stack[-1] != "{") \
                    or (ch == "]" and stack[-1] != "["):
                return None
            stack.pop()
            if ch == "}" and stack and stack[-1] == "[":
                cuts.append((i + 1, list(stack)))
    for pos, st in reversed(cuts[-200:]):
        tail = "".join("]" if c == "[" else "}" for c in reversed(st))
        try:
            obj = json.loads(_fix_json(body[:pos] + tail))
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("shapes"):
            return obj
    return None


_CTRL_IN_PATH = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _prep(spec):
    """解析成功后统一过一遍：修路径控制字符 + 补规范字段名。

    各工具都写 `spec.get("path")` / `spec.get("name")`，模型换个叫法就
    静默失败（【发文件】写 name 就找不到文件）。在解析出口补一次，
    比在几十个调用点逐个兜底可靠。
    """
    return spec_canon(_fix_paths(spec))


def _fix_paths(spec):
    """把解析出来的路径字段里的控制字符还原成反斜杠。

    Windows 路径里的 \\t 这类组合会被 JSON 当成制表符，
    解析出来就变成带 <TAB> 的字符串，文件自然找不到。
    这里把路径值里的控制字符换回 \\ 后面跟对应字母。
    """
    if not isinstance(spec, dict):
        return spec
    BACK = {"\t": "t", "\n": "n", "\r": "r", "\b": "b", "\f": "f"}
    for key in ("path", "src", "file", "out", "project"):
        v = spec.get(key)
        if not isinstance(v, str) or not _CTRL_IN_PATH.search(v):
            continue
        fixed = []
        for ch in v:
            if ch in BACK:
                fixed.append("\\" + BACK[ch])
            elif _CTRL_IN_PATH.match(ch):
                continue
            else:
                fixed.append(ch)
        spec[key] = "".join(fixed)
    return spec


def _fix_json(raw):
    r"""修补常见的模型手误：全角标点、末尾逗号、字符串里的裸换行。

    最要紧的是最后一条：模型写长正文时，content 里常直接打真换行，
    JSON 规范不允许，解析会整个失败——之前作业写完却报"没解析出来"就是这原因。
    还有一个高频坑：Windows 路径里 \Y 这种不是合法转义，
    直接 json.loads 会抛 Invalid escape。
    """
    fixed = raw.replace("　", " ")
    for bad, good in (
        ("，", ","), ("：", ":"), ("＂", '"'),
        ("“", '"'), ("”", '"'), ("‘", "'"), ("’", "'"),
    ):
        # 只替换字符串外的全角标点，否则会把正文里的中文标点也改掉
        pass

    # 逐个字符走一遍：在字符串内部把裸换行/制表转成转义
    # JSON 里合法的转义只有 " \ / b f n r t u —— 其余（比如路径里的 \Y）
    # 必须补成 \\，否则 json.loads 直接抛 Invalid \escape。
    #
    # 但 Windows 路径有个经典陷阱：E:\PCB\tenman_4 里 \t 会被当成制表符、
    # \b \f \n \r 同理。所以路径里出现这些要当成字面反斜杠处理。
    _VALID_ESC = set('"\\/u')
    _PATH_LIKE = re.compile(r"[A-Za-z]:\\|\\\\[A-Za-z]")
    out = []
    in_str = False
    esc = False
    for i, ch in enumerate(fixed):
        if esc:
            # 判断这一段像不像路径：往回看有没有盘符或反斜杠
            look = "".join(out[-30:])
            path_like = bool(_PATH_LIKE.search(look)) or look.endswith("\\")
            if ch in _VALID_ESC and not (path_like and ch in "bfnrt"):
                out.append(ch)
            else:
                # 非法转义，或路径里的 \t \n 之类：补成双反斜杠
                out.append("\\" + ch)
            esc = False
            continue
        if ch == "\\":
            out.append(ch)
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            out.append(ch)
            continue
        if in_str:
            if ch == "\n":
                out.append("\\n")
                continue
            if ch == "\r":
                continue
            if ch == "\t":
                out.append("\\t")
                continue
            if ch in "，：＂“”‘’":
                # 正文里的中文标点是正常文本，不替换
                out.append(ch)
                continue
        # 字符串外才修全角标点
        if not in_str and ch in "，：":
            out.append({"，": ",", "：": ":"}[ch])
            continue
        out.append(ch)
    fixed = "".join(out)
    fixed = re.sub(r",\s*([}\]])", r"\1", fixed)
    return fixed


# 这些是"还不知道对方叫什么"时的占位名，不是真实联系人。
# 模型偶尔会把当前说话人当成收件人填进来，导致去微信里搜一个不存在的会话。
_PLACEHOLDER_NAMES = {"微信朋友", "QQ朋友", "朋友", "某人", "联系人", "对方", "unknown", "未命名"}


def _is_placeholder(name):
    return str(name or "").strip() in _PLACEHOLDER_NAMES


def _readable_output(out, max_lines=5, max_chars=400):
    """把命令的原始输出变成人能读的几行。

    ## 为什么需要

    实测事故：用户让机器人读 Claude 的会话记录，命令跑的是
    `Get-ChildItem ... | Select-Object FullName,Length,LastWriteTime`。
    输出被原样发进微信，用户收到的是：

        "FullName": "C:\\Users\\<user>\\.claude\\telemetry\\...",
        "Length": 120572,
        "LastWriteTime": "/Date(1795156152520)/"

    PowerShell 的格式化输出是一行一个键值对、还带 JSON 的引号，
    原先只截前 5 行，正好把这种结构原封不动端上去。

    这里把纯结构行（只有键、只有括号、只有分隔符）筛掉，
    剩下的才是内容。全被筛掉就返回空串，让调用方给一句"跑完了"。
    """
    lines = [ln.rstrip() for ln in str(out or "").splitlines()]
    keep = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        # PowerShell 格式化列表的键值行：  "FullName": "..."
        if re.match(r'^"[^"]{1,40}"\s*:\s*', s):
            # 值很短就当内容留着（"ok": true 这种没意义，也丢）
            continue
        # 纯括号/分隔符
        if re.fullmatch(r"[\[\]{}(),;]+", s):
            continue
        # 只有键名、没有冒号的（PowerShell 有时折行成两行）
        if re.fullmatch(r'"[^"]{1,40}"[,\s]*', s):
            continue
        # 日期序列化残留
        if re.fullmatch(r'"/?Date\(\d+\)/?",?', s):
            continue
        keep.append(s)
        if len(keep) >= max_lines:
            break
    if not keep:
        return ""
    text = "\n".join(keep)
    return text[:max_chars]


def _soft_deny(reason):
    """审核引擎给的是技术原因，换成她这个年纪会说的话。"""
    r = str(reason or "")
    low = r.lower()
    if any(k in r for k in ("删除", "删除目录", "格式化", "磁盘")) or "rm -rf" in low:
        return random.choice([
            "这个不行，太危险了，弄坏了我修不好。",
            "啊……这个我不敢动，会把东西弄没的。",
            "别别，这个真不能碰，出事就麻烦了。",
        ])
    if any(k in r for k in ("凭据", "密钥", "密码", ".ssh", ".env", "key")):
        return random.choice([
            "这个不行，是密码之类的东西，不能动。",
            "不行不行，这个碰了会出事的。",
        ])
    if any(k in r for k in ("git", "强制", "覆盖")):
        return random.choice([
            "这个会把已经做好的东西弄丢，我不做。",
            "不行，这样会把之前的东西冲掉。",
        ])
    return random.choice([
        "这个我做不了，不安全。",
        "不行诶，这个危险。",
        "我不敢跑这个。",
    ])


def _mentioned(text, *words):
    """text 里提没提到这些词——**排除"不要/别/不用"那种否定用法**。

    "只发stl，不要sldprt" 里 sldprt 也出现了，但它是不想要的。
    简单起见：找每个词的位置，往回看 6 个字有没有否定词。
    """
    import re as _re

    for w in words:
        for m in _re.finditer(_re.escape(w), text):
            head = text[max(0, m.start() - 6):m.start()]
            if _re.search(r"不要|不用|别|无需|不需要|除了|去掉", head):
                continue
            return True
    return False


class Router:
    """Transport-agnostic: decide whether to answer, then answer."""
    def __init__(self, cfg, engine, memory, outbox=None, accounts=None, promises=None, delegate=None, guard=None):
        self.cfg = cfg
        self.engine = engine
        self.memory = memory
        # 记日志时要一个"机器人自称"。原来直接用 self.name，而这个类
        # 根本没定义过 name —— 用户回"确认"走到 _handle_delegation 的
        # 返回路径就是 AttributeError，消息发不出去。
        self.name = getattr(engine, "name", "") or (
            ((cfg.get("bot") or {}).get("name")) or "机器人")
        self.outbox = outbox
        self.accounts = accounts or []  # [(account_id, person_id, name)]
        self.promises = promises
        self.delegate = delegate
        self.guard = guard
        self.blender = None
        self.solidworks = None
        self.keil = None
        self.cad = None
        self.origin = None
        self.openclaw = None
        self.gui = None
        self.images = None
        self.wxdesk = None
        self.qqdesk = None
        self.browser = None
        self.relay = None
        self.perms = None
        self.pending_commands = {}
        # 启动时把上次没处理完的任务读回来，否则重启前发起的任务结果会丢
        self._restore_pending()
        self.transport = None
        self._last_sent = {}
        self._lock = threading.Lock()
        self._night_msgs = {}
        self._awake_until = {}
        self._away_until = {}
        self._turns = {}
        names = [cfg["bot"]["name"]] + list(cfg["bot"].get("alias") or [])
        self.aliases = [n for n in names if n]

    def is_allowed(self, sender_id):
        if self.cfg["bot"].get("allow_all", True):
            return True
        sender_id = str(sender_id)
        allowed = {str(x) for x in self.cfg["bot"].get("allowed_users") or []}
        if sender_id in allowed:
            return True
        patterns = self.cfg["bot"].get("allowed_patterns") or []
        if any(p and p in sender_id for p in patterns):
            return True
        return any(o and o in sender_id for o in self._owner_ids())

    def _owner_ids(self):
        """每个机器人扫码人的 ID，从 channels/ilink/*.state.json 里读。"""
        import json
        from pathlib import Path

        from .config import ROOT

        owners = set(self.cfg["bot"].get("owner_ids") or [])
        for rel in self.cfg["bot"].get("owner_state_files") or []:
            path = Path(ROOT) / rel
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if data.get("userId"):
                owners.add(data["userId"])
        return owners

    # ---------- trigger rules ----------

    def should_reply(self, is_group, text, mentioned):
        if not text or not text.strip():
            return False
        if not is_group:
            return True
        mode = self.cfg["bot"].get("reply_in_group", "mention")
        if mode == "all":
            return True
        if mentioned:
            return True
        if mode == "keyword":
            return any(k and k in text for k in self.cfg["bot"].get("group_keywords", []))
        return False

    def strip_mention(self, text):
        for name in self.aliases:
            text = text.replace(f"@{name} ", "").replace(f"@{name}", "")
        return re.sub(r"\s{2,}", " ", text).strip()

    def _rate_limited(self, session_key):
        """同一个人短时间内连发多条时，稍等一下再处理。

        原来是直接返回 True → 消息被静默丢弃，用户发了第二句就永远没回应。
        改成排队等待：宁可慢几百毫秒，也不能把话吞掉。
        """
        gap = float(self.cfg["bot"].get("min_interval", 2.0))
        while True:
            with self._lock:
                now = time.time()
                last = self._last_sent.get(session_key, 0)
                if now - last >= gap:
                    self._last_sent[session_key] = now
                    return False
                wait = gap - (now - last)
            # 最多等一个间隔，避免极端堆积
            time.sleep(min(max(wait, 0.05), gap))

    # ---------- 夜间睡眠 ----------

    def _in_night(self, now=None):
        import datetime as _dt

        from . import clock  # noqa: F401 - keeps config import order stable

        cfg = self.cfg["bot"].get("proactive") or {}
        start = cfg.get("night_start", "23:40")
        end = cfg.get("night_end", "07:30")
        now = now or _dt.datetime.now()
        sh, sm = (int(x) for x in start.split(":"))
        eh, em = (int(x) for x in end.split(":"))
        t = now.hour * 60 + now.minute
        a, b = sh * 60 + sm, eh * 60 + em
        return (t >= a or t < b) if a > b else (a <= t < b)

    def _should_wake(self, session_key, now_ts=None):
        """夜里连发够多条就把她吵醒，之后保持清醒到早上。"""
        cfg = self.cfg["bot"].get("sleep") or {}
        threshold = int(cfg.get("wake_after_messages", 5))
        now = time.time() if now_ts is None else now_ts
        with self._lock:
            awake_until = self._awake_until.get(session_key, 0)
            if awake_until and now < awake_until:
                return True
            buf = self._night_msgs.setdefault(session_key, [])
            buf.append(now)
            window = float(cfg.get("wake_window_minutes", 30)) * 60
            self._night_msgs[session_key] = [t for t in buf if now - t <= window]
            if len(self._night_msgs[session_key]) >= threshold:
                self._night_msgs[session_key] = []
                self._awake_until[session_key] = now + float(
                    cfg.get("awake_hours_after_wake", 8)
                ) * 3600
                return True
        return False

    def _asleep(self, session_key):
        """夜里默认睡着；偶尔醒来；被吵醒后保持清醒。"""
        if not self._in_night():
            with self._lock:
                self._night_msgs.pop(session_key, None)
            return False
        sleep_cfg = self.cfg["bot"].get("sleep") or {}
        if not sleep_cfg.get("enabled", True):
            return False
        with self._lock:
            if time.time() < self._awake_until.get(session_key, 0):
                return False
        if self._should_wake(session_key):
            return False
        # 没被吵醒时，偶尔也会醒一下看看手机
        import random

        return random.random() > float(sleep_cfg.get("night_wake_probability", 0.08))

    # ---------- 主动结束话题 ----------

    # 只有整句在表达"我要走了"才算离开，避免"早点睡"这种关心被误判
    _LEAVE_PATTERNS = (
        "先去写了", "去写作业了", "写作业去啦", "先睡了", "我先睡", "去睡了",
        "吃饭去啦", "去吃饭了", "我妈叫我", "去洗澡了", "上课去了", "出门了",
        "去忙了", "先忙啦", "晚点聊", "回头聊", "不聊啦", "拜拜啦",
    )

    def _busy_until(self, session_key):
        return self._away_until.get(session_key, 0)

    def _maybe_take_break(self, session_key, text, answer):
        """她主动说要去做别的事了，才进入离开状态。"""
        if not (self.cfg["bot"].get("take_breaks") or {}).get("enabled", True):
            return answer
        # 助手不说"我先歇会儿"，它是常驻的，随时能接活
        key = session_key.split(":", 1)[-1]
        if self.engine and hasattr(self.engine, "persona_for"):
            try:
                if self.engine.persona_for(key).get("variant") == "assistant":
                    return answer
            except Exception:  # noqa: BLE001
                pass
        cfg = self.cfg["bot"]["take_breaks"]
        tail = answer[-40:]  # 只看最后一句，避免前半句提到就误判
        if any(p in tail for p in self._LEAVE_PATTERNS):
            minutes = random.uniform(
                float(cfg.get("min_minutes", 25)), float(cfg.get("max_minutes", 90))
            )
            self._away_until[session_key] = time.time() + minutes * 60
            self._turns[session_key] = 0
            # 同步给引擎，主动消息调度器要从那里读，否则"别吵我"不生效
            if self.engine:
                self.engine.away_until = self._away_until
        return answer

    def _is_away(self, session_key):
        away = self._busy_until(session_key)
        if away and time.time() < away:
            return True
        if away and time.time() >= away:
            self._away_until.pop(session_key, None)
        return False

    # ---------- 委派确认 ----------

    CONFIRM_WORDS = ("确认", "同意", "可以", "去做吧", "开始吧", "执行", "好的去做", "改吧")
    CANCEL_WORDS = ("取消", "算了", "不用了", "别改", "停", "不要")

    def _handle_permission(self, text, msg):
        """处理「修改现有文件」的确认/取消。返回 (handled, reply)。"""
        if not self.perms:
            return False, ""
        body = str(text or "").strip()
        if not body:
            return False, ""

        # 取消
        if any(body == w or body.startswith(w) for w in self.CANCEL_WORDS):
            item = self.perms.peek()
            if item:
                self.perms.take()
                return True, random.choice([
                    "好，那不动它了。",
                    "行，不改了。",
                    "好哦，原样放着。",
                ])
            return False, ""

        # 确认：支持带编号"确认 3f2a1b"
        if any(body == w or body.startswith(w) for w in self.CONFIRM_WORDS):
            rid = None
            parts = body.split()
            if len(parts) >= 2:
                cand = parts[1].strip("（）()")
                if cand in self.perms.pending:
                    rid = cand
            item = self.perms.take(rid)
            if not item:
                return False, ""
            return True, self.do_modify(item)

        return False, ""

    def _handle_delegation(self, text, msg):
        """处理委派请求的确认/取消。返回 (handled, reply)。"""
        if not self.delegate:
            return False, ""
        body = str(text or "").strip()
        if not body:
            return False, ""

        # 取消
        if any(body == w or body.startswith(w) for w in self.CANCEL_WORDS):
            pending = self.delegate.list_pending()
            if pending:
                for tid in list(pending):
                    self.delegate.take_pending(tid)
                return True, random.choice(["好，不改了。", "行，那算了。", "好哦，先不动它。"])
            return False, ""

        # 确认
        if any(body == w or body.startswith(w) for w in self.CONFIRM_WORDS):
            pending = self.delegate.list_pending()
            if not pending:
                return False, ""
            ok, note = self.delegate.execute(next(iter(pending)))
            if ok:
                return True, note
            return True, f"没开起来……{note}"

        return False, ""

    def _set_project(self, tool, hint=""):
        """告诉工具当前在哪个项目，产物会归到 output/<项目>/<工具>/。

        认不出项目就留空，归档时进 output/_临时/。
        """
        if not tool:
            return
        proj = getattr(self, "_current_project", "") or ""
        if not proj:
            try:
                from . import project_scope

                proj = project_scope.detect(str(hint or ""))
            except Exception:  # noqa: BLE001
                proj = ""
        try:
            tool.current_project = proj
        except Exception:  # noqa: BLE001
            pass

    def can_control_pc(self, sender_id):
        """只有被授权的人能用电脑控制（看文件、查系统、委派）。"""
        allowed = (self.cfg.get("senses") or {}).get("pc_allowed_users") or []
        if not allowed:
            return False
        sid = str(sender_id or "")
        person_key, _ = self.memory.resolve_person(sid)
        return sid in allowed or person_key in allowed

    def propose_delegation(self, text):
        """从她的回复里识别委派意图，登记待确认。

        标记会从最终消息里剥掉，用户只看到自然的确认问句。
        返回 (tid, 去掉标记后的文本)。
        """
        raw = str(text or "")
        if not self.delegate:
            return "", raw
        # 容错：中文/英文括号、空格、全角竖线都认
        m = re.search(
            r"[【\[]\s*委派\s*[】\]]\s*([^|｜\n]+?)\s*[|｜]\s*([^\n]+)", raw
        )
        if not m:
            return "", raw
        project_text, task = m.group(1).strip(), m.group(2).strip()
        # 匹配不到已有项目时，project_for 会在 robot/ 下按任务名新建一个。
        # 原来这里匹配不到就放弃，用户说"写个爬虫"什么都不会发生。
        project = self.delegate.project_for(project_text or task)
        cleaned = raw[: m.start()] + raw[m.end() :]
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        if not project:
            return "", cleaned
        tid = self.delegate.propose(task, project)
        # 她只写了标记、没说话：补一句自然的过渡
        if not cleaned:
            cleaned = random.choice(["行，我这就去看。", "好，我去弄一下。", "可以，我试试。"])
        return tid, cleaned

    # ---------- Blender 建模 ----------

    _MODEL_RE = re.compile(r"[【\[]\s*建模\s*[】\]]\s*")
    # 裸 JSON 时用它定位 JSON 起点（只匹配位置，不消耗字符）
    _BARE_MODEL_MARKER = re.compile(r"(?=\{)")

    def try_blender(self, text, sender_id=""):
        """从她的回复里识别【建模】{...}，提交给 Blender。

        JSON 有嵌套花括号，不能用正则截取，要按括号配对扫描。
        参数全部由适配器校验，这里只负责解析。
        """
        if not self.blender or not self.blender.available():
            return text, False
        raw = str(text or "")
        m = self._MODEL_RE.search(raw)

        if not m:
            # 主控有时会直接吐裸 JSON（实测 {"op":"build","shapes":[...]}），
            # 前面不带【建模】标记。这时如果原样返回，用户看到的就是一坨
            # JSON，物体一个也不会建。这里兜住这种形式。
            if '"shapes"' in raw and '"op"' in raw:
                import json as _json

                i = raw.find("{")
                spec_bare, _end = _scan_json_object(raw, i) if i >= 0 else (None, i)
                if isinstance(spec_bare, dict) and spec_bare.get("shapes"):
                    m = _BARE_MODEL_MARKER.search(raw)
        if not m:
            return text, False

        start = m.end()
        while start < len(raw) and raw[start] in " \t\r\n：:":
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        if spec is None:
            note = "我这边参数没看懂，你能再说具体点吗"
            return (cleaned + "\n\n" + note if cleaned else note), True

        self._set_project(self.blender, str(spec.get("title") or ""))
        # 把用户原话带进去：取景要据此判断"这是院子还是塔"定俯角。
        # 主控自己从不填 camera 字段（实测 4/4 都是空对象），
        # 名字和原话是唯一可靠的线索。
        if not spec.get("user_text"):
            spec["user_text"] = getattr(self, "_last_user_text", "") or ""
        jid, note = self.blender.create(spec)
        if not jid:
            bad = f"没建起来……{note}"
            return (cleaned + "\n\n" + bad if cleaned else bad), True

        # **回执只由一条路径产生。**
        #
        # 这里踩过两次坑，两次都在"多说话"，所以现在定死：
        # 成功提交后 **一句话都不发**，只留 pending。
        #
        # 坑 1：这里原来造一句随机话（"好，我捏一个试试"）当返回值。
        # 坑 2：改成发 `cleaned`（主控写的人话）看着更自然，但主控几乎
        #        每次都在标记**前面**写一句"好，我捏一个试试"，
        #        而 engine.reply 已经用 _ack_from_marker 按参数编过
        #        一句"行，我建：35 个物体（cube×23…）"并发出去了。
        #        两句都发，用户看到的就是：
        #           行，我建：35 个物体（cube×23、sphere×8…）。
        #           好，我捏一个试试。
        #        —— 用户原话："他还是会再说一遍，这问题好几次了。"
        #
        # 现在：engine 的回执（带参数、有信息量）是**唯一**的即时回话；
        # 真正的完成通知由 poll_blender 推送（"好啦，35 个东西建好了"）。
        # cleaned 只存进 pending 备查，不发给用户。
        head = cleaned or ""
        self._pending_blender = getattr(self, "_pending_blender", None) or pending_store.table("blender")
        # 存用户原话，推送时据此决定发 3mf / blend / stl 里的哪些
        _wanted = getattr(self, "_last_user_text", "") or ""
        self._pending_blender[jid] = {
            "to": sender_id,
            "text": head,
            "at": time.time(),
            "wants": _wanted,
        }
        pending_store.put("blender", jid, {
            "to": sender_id,
            "text": head,
            "at": time.time(),
            "wants": _wanted,
        })
        # **记住这一版建的是什么**，供"改一下/重做"接着用。
        # 实测用户看过图之后说"这个房子的屋顶怎么是歪的"——主控手里
        # 没有任何上一版的信息，只能反问"你说的是哪个房子？"。
        # 存下 spec 和标题，下一条返工请求就能直接拿原参数改。
        pending_store.remember_build(spec.get("title"), spec.get("shapes"), jid)
        # 返回空串：上层看到"标记被处理了、但没有话要补"，
        # 于是不会再多发一条。engine 的回执已经发过了。
        return "", True

    def _restore_pending(self):
        """把落盘的待办任务读回内存表。

        只恢复 1 小时内的：更老的任务结果就算推回去也已经没意义，
        反而会在重启后一次性涌出一堆陈年消息。
        """
        KINDS = {
            "blender": "_pending_blender", "sw": "_pending_sw",
            "keil": "_pending_keil", "cad": "_pending_cad",
            "origin": "_pending_origin", "oc": "_pending_oc",
            "img": "_pending_img", "gui": "_pending_gui",
            "tasks": "_pending_tasks",
        }
        for kind, attr in KINDS.items():
            try:
                rows = pending_store.restore(kind, max_age=3600)
            except Exception:  # noqa: BLE001
                continue
            if not rows:
                continue
            table = {}
            for row in rows:
                jid = row.pop("jid", "")
                if jid:
                    table[jid] = row
            if table:
                setattr(self, attr, table)

    def _take_pending(self, kind, jid, table):
        """从内存表取出任务，同时删掉落盘的那份。

        只 pop 内存不同步磁盘的话，重启后会把已处理完的任务又跑一遍。
        """
        item = table.pop(jid, None)
        try:
            pending_store.drop(kind, jid)
        except Exception:  # noqa: BLE001
            pass
        return item

    def poll_blender(self):
        """检查建模任务，完成的把图和话推出去。"""
        pending = getattr(self, "_pending_blender", None)
        if not pending or not self.blender:
            return
        now = time.time()
        for jid in list(pending):
            job = self.blender.jobs.get(jid) or {}
            if job.get("status") == "running":
                # 超时兜底，别一直挂着
                if now - pending[jid]["at"] > 600:
                    self._take_pending("blender", jid, pending)
                continue
            item = self._take_pending("blender", jid, pending)
            if not item:
                continue
            self._push_blender_result(item, job)

    def _push_blender_result(self, item, job):
        """把渲染图和一句人话发回去。"""
        outbox = self.outbox
        accounts = self.accounts or []
        allowed = set((self.cfg.get("senses") or {}).get("pc_allowed_users") or [])
        targets = [a for a in accounts if not allowed or a[1] in allowed]
        if not outbox or not targets:
            return
        account, person, _n = targets[0]

        res = job.get("result") or {}
        ok = job.get("ok")
        png = res.get("render")
        n = len(job.get("shapes") or [])

        if ok and png and Path(png).exists():
            line = random.choice([
                f"好啦，{n} 个东西建好了，你看看。",
                f"弄好了，{n} 个物体，图在下面。",
                f"可以了，渲出来了。",
            ])
            try:
                import base64

                b64 = base64.b64encode(Path(png).read_bytes()).decode()
                outbox.put(account, person, line, kind="image",
                           extra={"name": "render.png", "b64": b64})
                # **不能 return**：用户常常明说要 .3mf / .blend，
                # 只回一张渲染图他拿不到能用的文件。
                # 和【实体】那边一致：按原话挑格式，没说就都发。
                wants = str(item.get("wants") or item.get("text") or "").lower()
                asked_3mf = _mentioned(wants, "3mf")
                asked_blend = _mentioned(wants, "blend", "源文件", "原生")
                asked_stl = _mentioned(wants, "stl")
                if not (asked_3mf or asked_blend or asked_stl):
                    asked_3mf = asked_blend = asked_stl = True
                
                sent = 0
                for key, want in (("3mf", asked_3mf), ("blend", asked_blend),
                                  ("stl", asked_stl)):
                    fp = res.get(key)
                    if want and fp and Path(str(fp)).is_file():
                        outbox.put(account, person, "", kind="file",
                                   extra={"path": str(fp), "name": Path(str(fp)).name})
                        sent += 1
                
                if not sent and res.get("stl"):
                    fp = Path(str(res["stl"]))
                    if fp.is_file():
                        outbox.put(account, person, "", kind="file",
                                   extra={"path": str(fp), "name": fp.name})
                return
            except Exception:  # noqa: BLE001
                line += "\n（图发不出来，你自己去 data/blender 里看吧）"
        elif ok:
            line = "建是建好了，但图没渲出来。"
        else:
            line = random.choice([
                "没建成，中间出错了。",
                "渲染挂了，我再试试。",
            ])
        try:
            outbox.put(account, person, line)
        except Exception:  # noqa: BLE001
            pass

    # ---------- SolidWorks ----------

    _SW_RE = re.compile(r"[【\[]\s*实体\s*[】\]]\s*")

    def try_solidworks(self, text, sender_id=""):
        """识别【实体】{...}，读模型或导出。返回 (新回复, 是否处理)。"""
        if not self.solidworks or not self.solidworks.available():
            return text, False
        raw = str(text or "")
        m = self._SW_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        while start < len(raw) and raw[start] in " \t\r\n：:":
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        if spec is None:
            note = "我没看懂要处理哪个文件，你能说下完整路径吗"
            return (cleaned + "\n\n" + note if cleaned else note), True

        op = str(spec.get("op", "查看")).strip()
        path = str(spec.get("path", "")).strip()
        prefix = cleaned + "\n\n" if cleaned else ""

        # 只读操作：直接做
        if op in ("查看", "info", "读"):
            info, note = self.solidworks.inspect(path)
            if not info:
                bad = f"打不开这个模型……{note}"
                return prefix + bad, True
            return prefix + self._describe_model(info), True

        # 导出：不改原文件，直接做
        if op in ("转换", "导出", "convert", "export"):
            fmt = str(spec.get("fmt", "step")).lower()
            view = str(spec.get("view", "iso")).lower()
            jid, note = self.solidworks.convert(path, fmt, view=view)
            if not jid:
                return prefix + f"没弄成……{note}", True
            self._pending_sw = getattr(self, "_pending_sw", None) or pending_store.table("sw")
            self._pending_sw[jid] = {
                "to": sender_id,
                "text": cleaned,
                "at": time.time(),
                "fmt": fmt,
            }
            pending_store.put("sw", jid, {
                "to": sender_id,
                "text": cleaned,
                "at": time.time(),
                "fmt": fmt,
            })
            line = cleaned or random.choice(["行，我转一下。", "好，我这就弄。"])
            return line, True

        # 建模：从零新建，直接做
        if op in ("建模", "新建", "create"):
            self._set_project(self.solidworks, str(spec.get("name") or ""))
            jid, note = self.solidworks.create_part(spec)
            if not jid:
                return prefix + f"没建成……{note}", True
            self._pending_sw = getattr(self, "_pending_sw", None) or pending_store.table("sw")
            _wanted = getattr(self, "_last_user_text", "") or ""
            self._pending_sw[jid] = {
                "to": sender_id, "text": cleaned, "at": time.time(),
                "fmt": "create", "wants": _wanted,
            }
            pending_store.put("sw", jid, {
                "to": sender_id, "text": cleaned, "at": time.time(),
                "fmt": "create", "wants": _wanted,
            })
            line = cleaned or random.choice(["行，我建一个。", "好，我画一下。"])
            return line, True

        # 修改：必须用户确认
        if op in ("修改", "改", "modify"):
            changes = spec.get("changes") or {}
            overwrite = bool(spec.get("overwrite"))
            return self._ask_modify("sw_modify", path, changes, overwrite, prefix), True

        return text, False

    def _ask_modify(self, action, path, changes, overwrite, prefix=""):
        """登记一个修改请求，等用户确认。"""
        if not self.perms:
            return prefix + "我这边的权限模块没开，改不了。"
        need, desc = self.perms.check(action, path)
        if not need:
            return prefix + "（这个已经授权过了）"

        target = Path(path).name if path else "这个文件"
        detail_bits = []
        if changes:
            if "rename" in changes:
                detail_bits.append(f"改名成 {changes['rename']}")
            props = changes.get("set_property") or {}
            if props:
                detail_bits.append("改属性 " + "、".join(f"{k}={v}" for k, v in list(props.items())[:3]))
            if changes.get("delete_feature"):
                detail_bits.append(f"删特征 {changes['delete_feature']}")
            if changes.get("find"):
                detail_bits.append("替换代码片段")
            if changes.get("append"):
                detail_bits.append("追加代码")
        if action == "keil_download":
            detail_bits.append("会写进板子的 Flash，刷错了板子可能起不来")
        elif overwrite:
            detail_bits.append("会覆盖原文件")
        elif action in ("sw_modify", "keil_edit"):
            detail_bits.append("会先备份原文件")

        rid = self.perms.ask(
            action, path,
            detail="；".join(detail_bits) if detail_bits else "修改",
            params={"changes": changes, "overwrite": overwrite},
        )
        note = (
            f"这个要动你现有的东西，我得先问你：\n"
            f"要{desc}「{target}」{'；'.join(detail_bits) if detail_bits else ''}\n"
            f"行的话回「确认」（{rid}），不想改就回「算了」。"
        )
        return prefix + note

    def _describe_model(self, info):
        """把模型信息说成人话。"""
        parts = []
        name = info.get("file") or "这个零件"
        parts.append(f"看过了，{name}。")
        if info.get("bodies"):
            parts.append(f"里面有 {info['bodies']} 个实体。")
        dims = info.get("size_mm")
        if dims and all(d > 0 for d in dims):
            parts.append(f"外形大概 {dims[0]:g}×{dims[1]:g}×{dims[2]:g} 毫米。")
        kg = info.get("mass_kg_if_steel")
        if kg:
            if kg < 1:
                parts.append(f"按钢算大概 {kg * 1000:.0f} 克。")
            else:
                parts.append(f"按钢算大概 {kg:.2f} 公斤。")
        return "".join(parts)

    # ---------- Keil 编译 ----------

    _KEIL_RE = re.compile(r"[【\[]\s*编译\s*[】\]]\s*")

    def try_keil(self, text, sender_id=""):
        """识别【编译】{...}，编译 / 改代码 / 烧录。返回 (新回复, 是否处理)。"""
        if not self.keil or not self.keil.available():
            return text, False
        raw = str(text or "")
        m = self._KEIL_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        while start < len(raw) and raw[start] in " \t\r\n：:":
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        prefix = cleaned + "\n\n" if cleaned else ""
        if spec is None:
            return prefix + "我没看懂要编哪个工程，你能说下完整路径吗", True

        op = str(spec.get("op", "编译")).strip()
        proj = str(spec.get("project", "")).strip()

        # 编译：只读工程，直接做
        if op in ("编译", "build", "编译一下"):
            jid, note = self.keil.build(proj)
            if not jid:
                return prefix + f"没编成……{note}", True
            self._pending_keil = getattr(self, "_pending_keil", None) or pending_store.table("keil")
            self._pending_keil[jid] = {
                "to": sender_id, "text": cleaned, "at": time.time(),
            }
            pending_store.put("keil", jid, {
                "to": sender_id, "text": cleaned, "at": time.time(),
            })
            line = cleaned or random.choice(["行，我编一下。", "好，等会儿。", "我编译看看。"])
            return line, True

        # 改代码：必须确认
        if op in ("改代码", "edit", "改"):
            file_path = str(spec.get("file", "")).strip()
            return self._ask_modify(
                "keil_edit", file_path,
                {"find": spec.get("find"), "replace": spec.get("replace"),
                 "append": spec.get("append")},
                False, prefix,
            ), True

        # 烧录：必须确认
        if op in ("烧录", "下载", "download", "flash"):
            return self._ask_modify("keil_download", proj, {}, True, prefix), True

        # 读工程配置（只读）
        if op in ("读配置", "info", "查看配置", "配置"):
            from .senses import keil_project as kp

            try:
                info = kp.read_info(proj)
            except Exception as exc:  # noqa: BLE001
                return prefix + f"读不了：{str(exc)[:120]}", True
            rows = [
                f"器件 {info.get('device') or '?'}，优化 O{info.get('optim')}",
                "宏：" + (", ".join(info.get("defines") or []) or "（无）"),
                "包含：" + ("; ".join(info.get("includes") or []) or "（无）"),
            ]
            for g, fs in (info.get("groups") or {}).items():
                rows.append(f"{g}：{len(fs)} 个文件")
            return prefix + "\n".join(rows), True

        # 改配置（要确认）
        if op in ("改配置", "set", "选项"):
            changes = {
                "defines": spec.get("defines"),
                "includes": spec.get("includes"),
                "optim": spec.get("optim"),
                "output_name": spec.get("output_name"),
                "hex_file": spec.get("hex_file"),
            }
            changes = {k: v for k, v in changes.items() if v is not None}
            if not changes:
                return prefix + "要改什么？能改宏定义、包含路径、优化等级、输出名、HEX", True
            return self._ask_modify(
                "keil_option", proj, changes, False, prefix
            ), True

        # 加源文件（要确认）
        if op in ("加文件", "add_file"):
            fp = str(spec.get("file") or spec.get("path") or "").strip()
            if not fp:
                return prefix + "要加哪个文件？", True
            return self._ask_modify(
                "keil_option", proj,
                {"add_file": fp, "group": str(spec.get("group") or "User")},
                False, prefix,
            ), True

        return text, False

    def do_modify(self, item):
        """用户确认后，真正执行修改。"""
        if not item:
            return ""
        action = item.get("action")
        target = item.get("target")
        detail = item.get("detail") or ""

        try:
            if action == "sw_modify":
                return self._do_sw_modify(target, item)
            if action == "keil_edit":
                return self._do_keil_edit(target, item)
            if action == "keil_download":
                return self._do_keil_download(target)
            if action == "keil_option":
                return self._do_keil_option(target, item)
        except Exception as exc:  # noqa: BLE001
            return f"没弄成……{str(exc)[:100]}"
        return "这个我不太会弄。"

    def _do_keil_option(self, path, item):
        """执行 Keil 工程配置修改（用户已确认）。"""
        from .senses import keil_project as kp

        params = item.get("params") or {}
        changes = params.get("changes") or {}

        try:
            # 加源文件是单独一个动作
            if "add_file" in changes:
                ok, note = kp.add_file(
                    path, changes["add_file"],
                    group=str(changes.get("group") or "User"),
                )
                return note if ok else f"没加成……{note}"

            ok, note = kp.set_options(
                path,
                defines=changes.get("defines"),
                includes=changes.get("includes"),
                optim=changes.get("optim"),
                output_name=changes.get("output_name"),
                hex_file=changes.get("hex_file"),
            )
            return note if ok else f"没改成……{note}"
        except Exception as exc:  # noqa: BLE001
            return f"没弄成……{str(exc)[:120]}"

    def _do_sw_modify(self, path, item):
        params = item.get("params") or {}
        changes = params.get("changes") or {}
        overwrite = bool(params.get("overwrite"))
        jid, note = self.solidworks.modify(path, changes, overwrite=overwrite)
        if not jid:
            return f"没弄成……{note}"
        self._pending_sw = getattr(self, "_pending_sw", None) or pending_store.table("sw")
        self._pending_sw[jid] = {
            "to": "", "text": "", "at": time.time(), "fmt": "modify",
        }
        pending_store.put("sw", jid, {
            "to": "", "text": "", "at": time.time(), "fmt": "modify",
        })
        return "行，我改了。弄完告诉你。"

    def _do_keil_edit(self, path, item):
        params = item.get("params") or {}
        changes = params.get("changes") or {}
        result, note = self.keil.edit_file(
            path,
            find=changes.get("find"),
            replace=changes.get("replace"),
            append=changes.get("append"),
        )
        if not result:
            return f"没改成……{note}"
        return f"改好了，{Path(path).name} 的{result['action']}。要编译看看吗？"

    def _do_keil_download(self, proj):
        jid, note = self.keil.download(proj)
        if not jid:
            return f"烧不了……{note}"
        self._pending_keil = getattr(self, "_pending_keil", None) or pending_store.table("keil")
        self._pending_keil[jid] = {
            "to": "", "text": "", "at": time.time(), "op": "download",
        }
        pending_store.put("keil", jid, {
            "to": "", "text": "", "at": time.time(), "op": "download",
        })
        return "开始烧了，别拔线啊。"

    def poll_solidworks(self):
        pending = getattr(self, "_pending_sw", None) or pending_store.table("sw")
        if not pending or not self.solidworks:
            return
        self._pending_sw = pending
        now = time.time()
        for jid in list(pending):
            job = self.solidworks.jobs.get(jid) or {}
            if job.get("status") == "running":
                # 超时不能静默丢弃——主人会一直等，而且他根本不知道
                # 任务已经没了。改成"超时但还在跑"如实告知一次，
                # 之后继续等（SolidWorks 建复杂零件确实可能跑很久）。
                age = now - pending[jid].get("at", now)
                if age > 600 and not pending[jid].get("_warned"):
                    pending[jid]["_warned"] = True
                    target = self._target_account()
                    if target:
                        self._say(
                            target[0], target[1],
                            "SolidWorks 那边还在算，比平时慢，我再等等。",
                        )
                # 真跑了半小时还没结果，说明卡死了，告诉主人
                if age > 1800:
                    item = self._take_pending("sw", jid, pending)
                    target = self._target_account()
                    if item and target:
                        self._say(
                            target[0], target[1],
                            "建模跑了半小时还没出来，可能卡住了。"
                            "你到 SolidWorks 里看一眼？",
                        )
                continue
            item = self._take_pending("sw", jid, pending)
            if item:
                self._push_sw_result(item, job)

    def poll_keil(self):
        pending = getattr(self, "_pending_keil", None) or pending_store.table("keil")
        if not pending or not self.keil:
            return
        self._pending_keil = pending
        now = time.time()
        for jid in list(pending):
            job = self.keil.jobs.get(jid) or {}
            if job.get("status") == "running":
                age = now - pending[jid].get("at", now)
                if age > 900 and not pending[jid].get("_warned"):
                    pending[jid]["_warned"] = True
                    target = self._target_account()
                    if target:
                        self._say(
                            target[0], target[1],
                            "编译还在跑，比平时久，我再等等。",
                        )
                if age > 2400:
                    self._take_pending("keil", jid, pending)
                    target = self._target_account()
                    if target:
                        self._say(
                            target[0], target[1],
                            "编译跑了四十分钟还没完，可能卡住了。",
                        )
                continue
            item = self._take_pending("keil", jid, pending)
            if item:
                self._push_keil_result(item, job)

    def _relay(self, account, to, fact, fallback):
        """经前置模型润色后再发。润色失败就发 fallback。"""
        if self.relay:
            text = self.relay.humanize(fact, fallback)
        else:
            text = fallback
        try:
            self.outbox.put(account, to, text)
        except Exception:  # noqa: BLE001
            pass
        return text

    def _target_account(self):
        accounts = self.accounts or []
        allowed = set((self.cfg.get("senses") or {}).get("pc_allowed_users") or [])
        targets = [a for a in accounts if not allowed or a[1] in allowed]
        return targets[0] if targets else None

    def _push_sw_result(self, item, job):
        """把导出结果和截图发回去。"""
        if not self.outbox:
            return
        target = self._target_account()
        if not target:
            return
        account, person, _n = target
        res = job.get("result") or {}
        info = res.get("info") or {}
        exp = res.get("export")
        shot = res.get("shot")
        fmt = item.get("fmt", "step")
        is_create = fmt == "create"
        name = info.get("file") or job.get("title") or "模型"

        if job.get("ok"):
            bits = []
            if is_create:
                # dims 曾经只有 [厚度] 一个元素，这里 dims[1]/[2] 直接
                # IndexError，异常被轮询线程的 except 吞掉——文件建好了
                # 却一句话都不回。格式不对就跳过尺寸，别让整条推送挂掉。
                dims = job.get("dims") or []
                if len(dims) >= 3:
                    bits.append(f"{dims[0]:g}×{dims[1]:g}×{dims[2]:g} 毫米")
                if res.get("sldprt"):
                    kb = Path(res["sldprt"]).stat().st_size / 1024
                    bits.append(f"SLDPRT 存好了（{kb:.0f} KB）")
                if res.get("stl"):
                    bits.append("STL 也导了一份")
                line = "建好了：" + "，".join(bits) + "。" if bits else "建好了。"
                if res.get("sldprt"):
                    # **每个文件都报一次路径**。用户明说"把文件地址告诉我"，
                    # 之前只给 SLDPRT 那条，STL 的路径从来没出现过。
                    for _k, _label in (("sldprt", "SLDPRT"), ("stl", "STL"), ("export", "文件")):
                        _p = res.get(_k)
                        if _p and Path(str(_p)).is_file():
                            line += f"\n{_label}：{_p}"
            else:
                if exp and Path(exp).exists():
                    kb = Path(exp).stat().st_size / 1024
                    bits.append(f"{fmt.upper()} 导出来了（{kb:.0f} KB）")
                if info.get("bodies"):
                    bits.append(f"{info['bodies']} 个实体")
                line = f"弄好了，{Path(name).name}：" + "，".join(bits) + "。" if bits else f"{name} 弄好了。"
                if exp and Path(exp).exists():
                    line += f"\n文件在 {exp}"
            # 润色成她的话
            if is_create:
                _d = job.get("dims") or []
                _fact = "在 SolidWorks 里建好了一个零件"
                if len(_d) >= 3:
                    _fact += f"，尺寸 {_d[0]:g}x{_d[1]:g}x{_d[2]:g} 毫米"
                if res.get("sldprt"):
                    _fact += f"，文件在 {res['sldprt']}"
            else:
                _fact = f"把 {Path(name).name} 转成了 {fmt.upper()} 格式"
                if exp:
                    _fact += f"，保存在 {exp}"
            # **路径不能过模型润色。** humanize 会把事实交给 LLM 重写，
            # 而 LLM 经常把路径整段吞掉、或换成"文件已保存"这种模糊说法。
            # 用户明确要求"把文件地址告诉我"，所以路径原样拼在最后。
            paths_block = ""
            for _k, _label in (("sldprt", "SLDPRT"), ("stl", "STL"),
                               ("export", "文件")):
                _p = res.get(_k)
                if _p and Path(str(_p)).is_file():
                    paths_block += f"{NL}{_label}：{_p}"

            if self.relay:
                # 只把"尺寸/大小"这些描述交给人话润色，路径自己拼回去
                line = self.relay.humanize(_fact, line.split(NL)[0])
                if paths_block:
                    line += paths_block
            try:
                if shot and Path(shot).exists():
                    import base64

                    b64 = base64.b64encode(Path(shot).read_bytes()).decode()
                    self.outbox.put(account, person, line, kind="image",
                                    extra={"name": f"{Path(name).stem}.png", "b64": b64})
                    line = ""   # 文字已经捎在图片旁边了，别再说一遍
                # **把文件本身也发过去**。用户说"建好后发我文件"，
                # 只回一句路径等于没发——他还要自己去翻目录。
                # 这里不能 return：图和文件是几条独立的 outbox 消息。
                #
                # 发哪些文件，**按用户原话挑**。
                # 踩过两次坑：先是写死 break 只发 SLDPRT（用户要 STL
                # 永远收不到），改成全发后又变成"只要 STL 也塞个
                # SLDPRT 过来"。这里看原话里点了哪个格式：
                #   只提 stl        → 只发 STL
                #   只提 sldprt     → 只发 SLDPRT
                #   都提 / 都没提   → 都发（"把文件发我"这种默认给全）
                # wants 是建模时存的用户原话；老任务没有这个字段，
                # 回落用 task（poll_tasks 也是拿用户原话填的）。
                wants = str(item.get("wants") or item.get("task") or "").lower()
                asked_stl = _mentioned(wants, "stl")
                asked_native = _mentioned(wants, "sldprt", "sld", "源文件", "原生")
                if not asked_stl and not asked_native:
                    asked_stl = asked_native = True   # 没说就都给

                sent_names = set()
                for key in ("sldprt", "stl", "export"):
                    p = res.get(key)
                    if not (p and Path(p).is_file()):
                        continue
                    if key == "stl" and not asked_stl:
                        continue
                    if key in ("sldprt", "export") and not asked_native:
                        continue
                    fp = Path(p)
                    if fp.name in sent_names:
                        continue
                    sent_names.add(fp.name)
                    self.outbox.put(
                        account, person, "", kind="file",
                        extra={"path": str(fp), "name": fp.name},
                    )
            except Exception:  # noqa: BLE001
                pass
        else:
            line = random.choice([
                "没弄成，中间出错了。",
                "这个文件我没处理成功。",
            ])
            if res.get("error"):
                line += f"\n（{res['error'][:80]}）"
        # 失败也要润色：把错误原因说成她的话
        fact = ("在 SolidWorks 里处理时失败了，原因：" +
                str(res.get("error") or "文件打不开")[:200])
        self._relay(account, person, fact, line)

    def _push_keil_result(self, item, job):
        """把编译结果说成人话。"""
        if not self.outbox:
            return
        target = self._target_account()
        if not target:
            return
        account, person, _n = target
        res = job.get("result") or {}
        summary = res.get("summary") or "编完了"

        lines = [summary]
        parsed = res.get("parsed") or {}
        undef = parsed.get("undefined_symbols") or []
        if undef:
            shown = "、".join(undef[:4])
            if len(undef) > 4:
                shown += f" 等 {len(undef)} 个"
            lines.append(f"缺的符号：{shown}")
        arts = res.get("artifacts") or {}
        if arts.get("hex"):
            lines.append(f"固件生成好了（{arts['hex']['size'] / 1024:.0f} KB）")
        if res.get("elapsed"):
            lines.append(f"用了 {res['elapsed']} 秒")
        fact = "Keil 那边：" + " ".join(lines)
        self._relay(account, person, fact, "\n".join(lines))

    # ---------- CAD ----------

    _CAD_RE = re.compile(r"[【\[]\s*图纸\s*[】\]]\s*")

    def try_cad(self, text, sender_id=""):
        """识别【图纸】{...}，画 DXF 或改 DXF。"""
        if not self.cad or not self.cad.available():
            return text, False
        raw = str(text or "")
        m = self._CAD_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        while start < len(raw) and raw[start] in " \t\r\n：:":
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        prefix = cleaned + "\n\n" if cleaned else ""
        if spec is None:
            return prefix + "我没看懂要画什么，你能说具体点吗", True

        op = str(spec.get("op", "新建")).strip()
        if op in ("新建", "画", "create"):
            # 把当前项目名告诉 CAD，产物会归到 output/<项目>/CAD/
            try:
                from . import project_scope

                self.cad.current_project = project_scope.detect(
                    str(spec.get("title") or "") + " " + cleaned
                ) or getattr(self, "_current_project", "")
            except Exception:  # noqa: BLE001
                pass
            jid, note = self.cad.create(spec)
            if not jid:
                return prefix + f"没画成……{note}", True
            self._pending_cad = getattr(self, "_pending_cad", None) or pending_store.table("cad")
            self._pending_cad[jid] = {
                "to": sender_id, "text": cleaned, "at": time.time(),
            }
            pending_store.put("cad", jid, {
                "to": sender_id, "text": cleaned, "at": time.time(),
            })
            line = cleaned or random.choice(["行，我画一下。", "好，我出个图。"])
            return line, True

        if op in ("查看", "info"):
            info, note = self.cad.inspect(spec.get("path", ""))
            if not info:
                return prefix + f"看不了……{note}", True
            return prefix + self._describe_cad(info), True

        if op in ("修改", "modify"):
            return self._ask_modify("cad_modify", spec.get("path", ""), spec, False, prefix), True

        return text, False

    def _describe_cad(self, info):
        bits = [f"这张图是 {info.get('file')}，"]
        ents = info.get("entities") or {}
        if ents:
            parts = [f"{v} 个{k}" for k, v in list(ents.items())[:5]]
            bits.append("里面有 " + "、".join(parts) + "。")
        bb = info.get("bbox")
        if bb and len(bb) == 4:
            w = round(bb[2] - bb[0], 1)
            h = round(bb[3] - bb[1], 1)
            bits.append(f"范围大概 {w}×{h}。")
        return "".join(bits)

    # ---------- Origin ----------

    _ORIGIN_RE = re.compile(r"[【\[]\s*图表\s*[】\]]\s*")

    def try_origin(self, text, sender_id=""):
        """识别【图表】{...}，用 Origin 画数据图。"""
        if not self.origin or not self.origin.available():
            return text, False
        raw = str(text or "")
        m = self._ORIGIN_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        while start < len(raw) and raw[start] in " \t\r\n：:":
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        prefix = cleaned + "\n\n" if cleaned else ""
        if spec is None:
            return prefix + "我没看懂要画什么图，数据能再说说吗", True

        self._set_project(self.origin, str(spec.get("title") or ""))
        jid, note = self.origin.plot(spec)
        if not jid:
            return prefix + f"没画成……{note}", True
        self._pending_origin = getattr(self, "_pending_origin", None) or pending_store.table("origin")
        self._pending_origin[jid] = {
            "to": sender_id, "text": cleaned, "at": time.time(),
        }
        pending_store.put("origin", jid, {
            "to": sender_id, "text": cleaned, "at": time.time(),
        })
        line = cleaned or random.choice(["行，我画张图。", "好，我出个图表。"])
        return line, True

    def poll_cad(self):
        pending = getattr(self, "_pending_cad", None)
        if not pending or not self.cad:
            return
        now = time.time()
        for jid in list(pending):
            job = self.cad.jobs.get(jid) or {}
            if job.get("status") == "running":
                if now - pending[jid]["at"] > 600:
                    self._take_pending("cad", jid, pending)
                continue
            item = self._take_pending("cad", jid, pending)
            if item:
                self._push_cad_result(item, job)

    def poll_origin(self):
        pending = getattr(self, "_pending_origin", None)
        if not pending or not self.origin:
            return
        now = time.time()
        for jid in list(pending):
            job = self.origin.jobs.get(jid) or {}
            if job.get("status") == "running":
                if now - pending[jid]["at"] > 900:
                    self._take_pending("origin", jid, pending)
                continue
            item = self._take_pending("origin", jid, pending)
            if item:
                self._push_origin_result(item, job)

    def _push_cad_result(self, item, job):
        if not self.outbox:
            return
        target = self._target_account()
        if not target:
            return
        account, person, _n = target
        res = job.get("result") or {}
        if job.get("ok"):
            n = res.get("drawn") or 0
            line = f"画好了，{n} 个图元。DXF 在 {res.get('dxf')}"
            if self.relay:
                line = self.relay.humanize(
                    f"画好了一张 CAD 图纸，{n} 个图元，保存为 {res.get('dxf')}",
                    line,
                )
            png = res.get("png")
            try:
                if png and Path(png).exists():
                    import base64

                    b64 = base64.b64encode(Path(png).read_bytes()).decode()
                    self.outbox.put(account, person, line, kind="image",
                                    extra={"name": "drawing.png", "b64": b64})
                    return
            except Exception:  # noqa: BLE001
                pass
        else:
            line = "没画成，出错啦。"
            if res.get("error"):
                line += f"\n（{res['error'][:80]}）"
        if not job.get("ok") and self.relay:
            line = self.relay.humanize(
                f"画 CAD 图纸失败了，原因：{str(res.get('error') or '未知')[:150]}",
                line,
            )
        self._relay(account, person, line, line)

    def _push_origin_result(self, item, job):
        if not self.outbox:
            return
        target = self._target_account()
        if not target:
            return
        account, person, _n = target
        res = job.get("result") or {}
        if job.get("ok"):
            n = res.get("rows") or 0
            line = f"图画好了，{n} 个点。"
            png = res.get("png")
            try:
                if png and Path(png).exists():
                    import base64

                    b64 = base64.b64encode(Path(png).read_bytes()).decode()
                    self.outbox.put(account, person, line, kind="image",
                                    extra={"name": "chart.png", "b64": b64})
                    return
            except Exception:  # noqa: BLE001
                pass
        else:
            line = "图没画成。"
            if res.get("error"):
                line += f"\n（{res['error'][:100]}）"
        self._relay(account, person, line, line)

    # ---------- 打开软件 ----------

    _OPEN_RE = re.compile(r"[【\[]\s*打开\s*[】\]]\s*")

    def try_launch(self, text, sender_id=""):
        """识别【打开】软件名，把程序启起来。"""
        raw = str(text or "")
        m = self._OPEN_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        while start < len(raw) and raw[start] in " \t\r\n：:":
            start += 1
        spec, end = _scan_json_object(raw, start)
        if isinstance(spec, dict):
            name = str(spec.get("app") or spec.get("name") or "").strip()
            cleaned = _strip_marker(raw, m, end)
        else:
            # 也接受直接写名字：【打开】嘉立创
            rest = raw[start:].strip()
            name = rest.split("\n")[0].strip()[:30]
            cleaned = raw[: m.start()].strip()
        prefix = cleaned + "\n\n" if cleaned else ""

        if not name:
            return prefix + "要开哪个软件？", True

        from .senses import launcher

        # 先走扫开始菜单的通用启动（能开这台机器上装了的任何软件），
        # 硬编码白名单只是其中一条命中路径，不再是唯一。
        ok, note = launcher.launch_any(name)
        if ok:
            return prefix + note + "。", True
        return prefix + f"没开起来……{note}", True

    # ---------- 双模型任务结果 ----------

    def try_delegate_marker(self, text, sender_id=""):
        """处理代码模型给出的【委派】标记：登记成待确认的编码任务。"""
        if not self.delegate:
            return text, False
        tid, cleaned = self.propose_delegation(text)
        if not tid:
            return text, False
        pending = self.delegate.list_pending().get(tid) or {}
        proj = Path(pending.get("project", "")).name
        # 代码模型的活需要用户点头：把确认问句接上
        ask = random.choice([
            f"\n\n要我在「{proj}」里动手吗？",
            f"\n\n「{proj}」那个，我改了啊？",
        ])
        return (cleaned or "行，我去看看。") + ask, True

    def poll_tasks(self):
        """看代码模型的任务有没有做完，做完把结果处理掉。"""
        engine = self.engine
        tasker = getattr(engine, "tasker", None)
        if not tasker:
            return
        pending = getattr(self, "_pending_tasks", None)
        if pending is None:
            return
        now = time.time()
        for jid in list(pending):
            job = tasker.jobs.get(jid) or {}
            if job.get("status") == "running":
                if now - pending[jid]["at"] > 900:
                    item = self._take_pending("tasks", jid, pending)
                    if item:
                        self._say(item.get("account") or "",
                                  item.get("to") or "",
                                  "那个活卡太久了，我给停了。")
                continue
            item = self._take_pending("tasks", jid, pending)
            # 这里任何异常都不能让后面的任务跟着断掉
            try:
                done = tasker.take(jid)
                if not item or not done:
                    continue
                self._handle_task_done(item, done)
            except Exception as exc:  # noqa: BLE001
                if item:
                    self._say(item.get("account") or "", item.get("to") or "",
                              "那个活出了点问题：" + str(exc)[:80])

    def _handle_task_done(self, item, job):
        """主控模型给完方案了：把里面的工具标记逐个执行。"""
        res = job.get("result") or {}
        plan = res.get("plan") or ""
        to = item.get("to") or ""
        account = item.get("account") or ""

        if not res.get("ok") or not plan:
            self._say(account, to, random.choice([
                "没弄成，那边出错了。",
                "试了但是没成，等我再看看。",
            ]))
            return

        if not res.get("has_marker"):
            # 主控判断做不了，把它的解释转告
            self._say(account, to, str(plan)[:800])
            return

        # 把方案当回复走一遍工具链（标记会被剥掉，执行真正的动作）
        text = plan

        # 让 try_* 知道用户**原话**：建模之后要据此决定发哪个文件
        # （"只要stl" 就别塞 SLDPRT 过去）。这条路径是 poll_tasks 走的，
        # 拿不到 handle() 里那个局部变量，只能从 item 里取。
        self._last_user_text = str(item.get("task") or "")

        # 用户要的是文件、模型却先写了个【查 find】时，搜到唯一一个就直接发。
        # 否则会出现"发了文件吗？"→模型回一堆路径但没附件的情况。
        want_send = bool(re.search(
            r"(发给我|传给我|发我|传我|发一份|传一份|发过来|传过来|我要这个文件)",
            str(item.get("task") or "")))
        if want_send and "【查】" in text:
            try:
                from .senses import files as _files

                mk = re.search(r'"pattern"\s*:\s*"([^"]+)"', text)
                if mk:
                    hits = [x for x in str(
                        _files.search_files(mk.group(1), self.engine.file_roots, limit=8)
                    ).split("\n") if x.strip()]
                    # 用户说了"PDF"就只要 pdf，说了"压缩包"就只要 zip
                    task_txt = str(item.get("task") or "").lower()
                    ext_map = {"pdf": ".pdf", "word": ".docx", "docx": ".docx",
                               "excel": ".xlsx", "xlsx": ".xlsx", "ppt": ".pptx",
                               "pptx": ".pptx", "压缩包": ".zip", "zip": ".zip",
                               "stl": ".stl", "step": ".step", "obj": ".obj"}
                    want_ext = next((e for k, e in ext_map.items() if k in task_txt), "")
                    if want_ext:
                        narrowed = [h for h in hits if h.lower().endswith(want_ext)]
                        if narrowed:
                            hits = narrowed
                    if len(hits) == 1:
                        text = '【发文件】{"path":"%s"}' % hits[0].strip().replace("\\", "\\\\")
                    elif len(hits) > 1:
                        # 还是分不清，就列出来让用户选，别默默只回路径
                        text = ("找到好几个，你要哪个？\n"
                                + "\n".join(hits[:5]))
            except Exception:  # noqa: BLE001
                pass

        # 拍个快照：本轮工具调用有没有真的**新增**任务。
        # 后面"没话可说"时靠这个区分"任务在跑、别多嘴"和"啥都没发生、该报错"。
        _before = {tbl: set(getattr(self, attr, None) or {})
                   for tbl, attr in _PENDING_TABLES}

        for fn in ("try_delegate_marker", "try_forge", "try_blender", "try_solidworks",
                   "try_keil", "try_cad", "try_origin", "try_images",
                   "try_launch", "try_gui", "try_openclaw", "try_command",
                   "try_browser", "try_wechat_desktop", "try_qq_desktop",
                   "try_lceda", "try_eprj", "try_vmware", "try_rdp",
                   "try_matlab", "try_c4d", "try_adobe", "try_photoshop",
                   "try_lingo", "try_creo",
                   "try_word", "try_send_file"):
            handler = getattr(self, fn, None)
            if not handler:
                continue
            try:
                new_text, hit = handler(text, to)
                if hit:
                    text = new_text
            except Exception:  # noqa: BLE001
                continue

        # 兜底：万一还有没被任何人处理的【查】标记，别原样发给用户。
        # 之前就是这里漏了，用户直接看到 【查】{"op":"list",...} 这种原始标记。
        clean = (text or "").strip()
        if "【查】" in clean:
            try:
                clean, _ = self.engine.try_file_query(clean)
                clean = (clean or "").replace("【查询结果】", "").strip()
            except Exception:  # noqa: BLE001
                # 查不了就把标记删掉，至少说清楚为什么
                clean = re.sub(r"【查】\s*\{.*?\}", "", clean, flags=re.S).strip()
                clean = clean or "这个得我查一下，但我这边没权限读那个目录。"

        # **同一个坑，其他工具也有。** 每个 try_xxx 在适配器不可用时
        # 都 `return text, False`（把标记原样放回），于是用户屏幕上就是
        # 一坨 `【网页】{"op":"读","q":"..."}`。实测：本机没装 playwright，
        # 问"查一下 Python 3.13 新特性"收到的推送就是"好，我去弄"之后
        # 再来一段原始 JSON。这里统一收尾，不再逐个函数去改。
        clean = _strip_unhandled_markers(clean)

        # 查询结果往往是 "[目录] a\n[目录] b\n..." 这种原始列表，
        # 直接发出去又长又生硬，还容易被拆成一堆气泡。先整理成人话。
        clean = self._tidy_list_result(clean)
        if clean and self.relay and len(clean) > 40:
            try:
                _pk = ""
                try:
                    _pk, _ = self.memory.resolve_person(to)
                except Exception:  # noqa: BLE001
                    pass
                clean = self.relay.humanize(clean, clean, person_key=_pk)
            except Exception:  # noqa: BLE001
                pass

        # 工具链把标记吃掉了但没留下话。
        #
        # **这里不能无脑补一句。** 工具（try_blender / try_solidworks …）
        # 在成功提交后会登记 pending，完成时由各自的 poll_xxx 推送结果。
        # 这时补一句"弄了但好像没成"是**错的**——用户会收到两条，
        # 而且第二条还说他失败了。
        #
        # 判据：这次调用有没有往 pending 表里**新增**东西。
        # 塞了 = 任务在跑，静默；没塞 = 真的什么都没发生，才需要说一句。
        #
        # **不能只看"表非空"**：表里一旦有别的任务在跑（或刚失败没清掉），
        # 这里就会把"完全没启动"误判成"已启动"，用户永远收不到失败提示。
        # 用本次调用前后的 id 差集来判断。
        if not clean:
            _started_now = any(
                set(getattr(self, attr, None) or {}) - _before[tbl]
                for tbl, attr in _PENDING_TABLES
            )
            if _started_now:
                return
            self._say(account, to, random.choice([
                "弄了，但好像没成。",
                "试过了，没成功……",
            ]))
            return
        self._say(account, to, clean)

    _MARKER_LEAK = re.compile(
        r"[【\[]\s*(实体|建模|图纸|编译|图表|图片|文档|发文件|打开|点屏幕|执行|查|"
        r"我的微信|我的QQ|网页|外挂)\s*[】\]]\s*\{[^{}]*\}"
    )
    # 【委派】用的是 "项目名 | 任务" 这种管道格式，不是 JSON，
    # 上面那条正则盖不住，单独剥
    _DELEGATE_LEAK = re.compile(r"[【\[]\s*委派\s*[】\]]\s*[^\n]*")
    # 这些标记的参数可以是纯文本（没有花括号），JSON 那条正则盖不住。
    # 比如 【执行】ls、【打开】SolidWorks、【外挂】某任务。
    _PLAIN_LEAK = re.compile(
        r"[【\[]\s*(执行|打开|外挂|点屏幕|我的微信|我的QQ|发文件)\s*[】\]]\s*[^\n]*"
    )
    # 兜底：任何未知的【XX】{...} 形态也不该露出去
    _ANY_LEAK = re.compile(r"[【\[](实体|建模|图纸|编译|图表|图片|文档|查|网页|"
                           r"我的微信|我的QQ|外挂|执行|打开|点屏幕|委派)[】\]]")

    # **标记的"残骸"**：只认出上面那些完整标记是不够的。
    # 实测用户收到的是一条 `型】{"op":"list","path":"D:/some/dir"}`
    # ——`【模型】` 被截掉了头，剩下 `型】`。所有按 `【xx】` 匹配的
    # 正则都认不出它，于是原样发到了微信里。
    # 特征很明显：**一个孤零零的 `X】` 紧跟着一段 JSON**。
    # 人话里不会出现"型】{"这种组合。
    _MARKER_STUB = re.compile(r"[^\s【】\[\]]{1,6}[】\]]\s*[{\[]")

    # 裸 JSON 对象/数组（工具参数漏出来的另一种形态）
    _BARE_JSON = re.compile(r'^\s*[{\[]\s*"[A-Za-z_]"\s*:')
    # 长得像工具参数键名的（这些词不该出现在给用户看的话里）
    _TOOL_KEY = re.compile(
        r'"(op|path|shapes|pattern|query|app|type|location|rotation|size|'
        r'width|height|depth|color|radius)"\s*:')

    def _tidy_list_result(self, text):
        """把 [目录] a [目录] b 这种原始查询结果整理成一句话。

        不整理的话，微信里会变成一长串生硬的 "[目录] xxx"，
        而且 split_bubbles 会按换行拆成十几条，刷屏。
        """
        s = str(text or "")
        if "[目录]" not in s and "[文件]" not in s:
            return s

        dirs, files, others = [], [], []
        for line in s.split("\n"):
            t = line.strip()
            if not t:
                continue
            if t.startswith("[目录]"):
                dirs.append(t[len("[目录]"):].strip())
            elif t.startswith("[文件]"):
                files.append(t[len("[文件]"):].strip())
            else:
                others.append(t)

        parts = []
        if dirs:
            shown = "、".join(dirs[:8])
            more = f" 等 {len(dirs)} 个" if len(dirs) > 8 else ""
            parts.append(f"文件夹 {len(dirs)} 个：{shown}{more}")
        if files:
            shown = "、".join(files[:8])
            more = f" 等 {len(files)} 个" if len(files) > 8 else ""
            parts.append(f"文件 {len(files)} 个：{shown}{more}")
        if others:
            parts.append("；".join(others[:3]))

        return "；".join(parts).strip() or s

    def _say(self, account, to, text):
        """发一条消息。"""
        if not self.outbox or not to:
            return
        # 最后一道闸：任何工具标记都不该让用户看到。
        # 之前出现过直接把 【查】{"op":"list",...} 发给用户的情况。
        out = self._MARKER_LEAK.sub("", str(text or ""))
        out = self._DELEGATE_LEAK.sub("", out)
        out = self._PLAIN_LEAK.sub("", out).strip()
        # 走到这里还残留标记头，说明是个没被识别的形态，整行去掉
        if self._ANY_LEAK.search(out):
            out = self._ANY_LEAK.sub("", out).strip()
        # **残骸兜底：标记被截断时（`型】{"op":...}`），上面全认不出。**
        # `型】` 后面跟的一定是 JSON，从残骸一路砍到行尾；
        # 但**前面的人话要留下**——"好，我看一下。\n型】{...}" 应该
        # 只剩前半句，不能让整条消息消失。
        _m = self._MARKER_STUB.search(out)
        if _m:
            out = out[: _m.start()].rstrip()
        if self._TOOL_KEY.search(out):
            out = re.sub(r"[{\[][^{}\[\]]*[}\]]", "", out).strip()
            if self._TOOL_KEY.search(out) or self._BARE_JSON.match(out):
                out = ""
        if self._BARE_JSON.match(out):
            out = ""
        # **模型的停止标记不是话。** mimo 偶尔把 `<EOF>` / `</s>` /
        # `<|end|>` 这类控制符写进正文，实测用户报"屋顶怎么是歪的"
        # 时收到一条只有 `'<EOF>'` 的消息，看着像机器人坏了。
        out = re.sub(r"</?(EOF|eof|s|end|im_end|endoftext)>", "", out)
        out = re.sub(r"<\|[^|>]*\|>", "", out).strip()
        out = re.sub(r"\n{3,}", "\n\n", out).strip()
        if not out:
            return
        try:
            self.outbox.put(account, to, out)
        except Exception:  # noqa: BLE001
            pass

    # ---------- OpenClaw 委派 ----------

    _OC_RE = re.compile(r"[【\[]\s*外挂\s*[】\]]\s*")

    def try_openclaw(self, text, sender_id=""):
        """识别【外挂】任务说明，转给 OpenClaw。

        只有用户能用——OpenClaw 不提供多用户隔离，
        无电脑权限的账号一律不转发（这层在 can_control_pc 里已经拦过）。
        """
        if not self.openclaw or not self.openclaw.available():
            return text, False
        raw = str(text or "")
        m = self._OC_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        while start < len(raw) and raw[start] in " \t\r\n：:":
            start += 1
        spec, end = _scan_json_object(raw, start)
        if isinstance(spec, dict):
            task = str(spec.get("task") or spec.get("text") or "").strip()
            model = spec.get("model")
            cleaned = _strip_marker(raw, m, end)
        else:
            # 也接受直接写任务：【外挂】帮我查一下 xxx
            task = raw[start:].strip()
            model = None
            cleaned = raw[: m.start()].strip()
        prefix = cleaned + "\n\n" if cleaned else ""

        if not task:
            return prefix + "要我做什么？", True

        jid, note = self.openclaw.run(task, model)
        if not jid:
            return prefix + f"没交出去……{note}", True
        self._pending_oc = getattr(self, "_pending_oc", None) or pending_store.table("oc")
        self._pending_oc[jid] = {
            "to": sender_id, "text": cleaned, "at": time.time(),
        }
        pending_store.put("oc", jid, {
            "to": sender_id, "text": cleaned, "at": time.time(),
        })
        line = cleaned or random.choice([
            "行，我交给外面的帮手了。",
            "好，这个我让别人去弄。",
        ])
        return line, True

    def poll_openclaw(self):
        pending = getattr(self, "_pending_oc", None)
        if not pending or not self.openclaw:
            return
        now = time.time()
        for jid in list(pending):
            job = self.openclaw.jobs.get(jid) or {}
            if job.get("status") == "running":
                if now - pending[jid]["at"] > 900:
                    self._take_pending("oc", jid, pending)
                continue
            item = self._take_pending("oc", jid, pending)
            done = self.openclaw.take(jid)
            if not item or not done:
                continue
            self._push_oc_result(item, done)

    def _push_oc_result(self, item, job):
        """把 OpenClaw 的产出转告用户。"""
        if not self.outbox:
            return
        target = self._target_account()
        if not target:
            return
        account = item.get("account") or target[0]
        to = item.get("to") or target[1]

        res = job.get("result") or {}
        if job.get("status") == "done" and res.get("text"):
            body = str(res["text"])[:1500]
            line = body
        elif res.get("error"):
            line = f"那边没弄成……{res['error'][:150]}"
        else:
            line = "那边跑完了，但没给结果。"
        self._relay(account, to, line, line)

    # ---------- 自造工具 ----------

    _FORGE_RE = re.compile(r"[【\[]\s*造工具\s*[】\]]\s*")

    def try_forge(self, text, sender_id=""):
        """识别【造工具】{...}：登记提案并把代码原文发给用户审。

        绝不在这一步安装——模型写的代码可能有删文件/发网络的操作，
        它自己意识不到。必须用户看过代码点批准才装。
        """
        raw = str(text or "")
        m = self._FORGE_RE.search(raw)
        if not m:
            return text, False

        if not self.can_control_pc(sender_id):
            # 只有用户能造工具：装上就长期生效，不能给访客这个权限
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        prefix = (cleaned + chr(10) + chr(10)) if cleaned else ""

        if spec is None:
            return prefix + "工具代码我解析不出来", True

        name = str(spec.get("name") or "").strip()
        why = str(spec.get("why") or spec.get("reason") or "").strip()
        code = str(spec.get("code") or "").strip()

        from .toolforge import ToolForge

        forge = getattr(self, "forge", None) or ToolForge()
        self.forge = forge

        tid, note = forge.propose(name, why, code)
        if not tid:
            return prefix + "造不了：" + note, True

        lines = [
            f"我想加个工具：{name}",
            f"用途：{why or '（没说明）'}",
            "",
            "代码：",
            code[:1500],
            "",
            "回「批准」我就装，回「不」就丢掉。",
        ]
        return prefix + (chr(10).join(lines)), True

    def _handle_tool_approval(self, text, msg):
        """用户在回应工具安装提案。返回 (是否已处理, 回复)。"""
        forge = getattr(self, "forge", None)
        if not forge:
            return False, ""
        try:
            pending = forge.pending()
        except Exception:  # noqa: BLE001
            return False, ""
        if not pending:
            return False, ""

        t = str(text or "").strip()
        if not re.match(r"^(批准|同意|装上|装吧|可以装|批准安装|approve|yes)$", t, re.I):
            if not re.match(r"^(不|不用|别装|取消|算了|no|cancel)$", t, re.I):
                return False, ""
            n = forge.cancel()
            return True, f"好，丢掉 {n} 个提案。"

        ok_count, fails = 0, []
        for tid in list(pending):
            ok, note = forge.install(tid)
            if ok:
                ok_count += 1
            else:
                fails.append(f"{pending[tid].get('name')}：{note}")

        parts = []
        if ok_count:
            parts.append(f"装好了 {ok_count} 个工具。")
        if fails:
            parts.append("没装上：\n" + "\n".join(fails))
        return True, "\n".join(parts) or "没有可装的"

    # ---------- 嘉立创 EDA ----------

    _LCEDA_RE = re.compile(r"[【\[]\s*嘉立创\s*[】\]]\s*")
    _PCB_RE = re.compile(r"[【\[]\s*(PCB|pcb)\s*[】\]]\s*")

    def try_lceda(self, text, sender_id=""):
        """识别【嘉立创】{...}，操作嘉立创 EDA 的**界面**。

        **注意：这一层只做 GUI（开/关/截图/按键/点击）。**
        真正画板、改层、铺铜、布线、导出、跑 DRC 走 `lceda_api.py`
        ——那是直连嘉立创 EDA Pro 官方扩展 API 的，比点界面可靠。
        这个 docstring 以前写着"没有绘图 API"，是错的，会误导后来改
        代码的人以为只能靠截图点击。

        op 支持：
          open / close        开、关
          shot                截图（返回路径，会发出去）
          key                 按键（keys 字段）
          click               点击（x/y 字段，屏幕绝对坐标）
          click_ratio         按窗口比例点击（x/y 是 0~1）
          element             点已知界面元素（name 字段）
          read                读工程文件（path 字段）
        """
        if not getattr(self, "lceda", None):
            return text, False
        raw = str(text or "")
        m = self._LCEDA_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        prefix = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (prefix + NL + NL) if prefix else ""

        if spec is None:
            return prefix + "嘉立创的操作我没看懂", True

        lc = self.lceda
        op = str(spec.get("op") or spec.get("action") or "shot").strip().lower()

        if op in ("open", "打开", "启动"):
            ok, note = lc.open(str(spec.get("path") or ""))
            return prefix + ("打开好了" if ok else note), True

        if op in ("close", "关闭", "退出"):
            ok, note = lc.close()
            return prefix + ("关了" if ok else note), True

        if op in ("shot", "截图", "screenshot"):
            p, note = lc.screenshot(str(spec.get("note") or ""))
            if not p:
                return prefix + note, True
            return prefix + "截图：\\n" + p, True

        if op in ("key", "按键", "快捷键"):
            k = str(spec.get("keys") or spec.get("key") or "").strip()
            if not k:
                return prefix + "要按什么键？", True
            ok, note = lc.key(k)
            return prefix + ("按了 " + k if ok else note), True

        if op in ("click", "点击", "点"):
            if spec.get("element") or spec.get("name"):
                name = str(spec.get("element") or spec.get("name"))
                ok, note = lc.click_element(name)
                return prefix + (("点了「" + name + "」") if ok else note), True
            try:
                x = int(spec.get("x"))
                y = int(spec.get("y"))
            except (TypeError, ValueError):
                return prefix + "要点击得有 x 和 y 坐标", True
            ok, note = lc.click(x, y)
            return prefix + (("点了 (" + str(x) + "," + str(y) + ")") if ok else note), True

        if op in ("click_ratio", "比例点击"):
            try:
                rx = float(spec.get("x"))
                ry = float(spec.get("y"))
            except (TypeError, ValueError):
                return prefix + "比例点击要给 x/y（0~1）", True
            ok, note = lc.click_ratio(rx, ry)
            return prefix + (note if ok else note), True

        if op in ("read", "读", "读取"):
            path = str(spec.get("path") or "").strip()
            if not path:
                return prefix + "要读哪个工程文件？", True
            info, note = lc.read_project(path)
            if not info:
                return prefix + note, True
            return prefix + json.dumps(info, ensure_ascii=False)[:600], True

        if op in ("status", "状态"):
            return prefix + lc.status(), True

        return prefix + "不支持的嘉立创操作：" + op, True

    def try_eprj(self, text, sender_id=""):
        """识别【PCB】{...}，直接生成嘉立创工程文件（不开软件）。

        这是嘉立创自动化的**主力路径**：.eprj 是 SQLite，
        原理图内容是 gzip 压缩的 JSON-lines，纯 Python 就能写。

        op:
          read      读工程概览（path）
          elements  读原理图元素（path）
          devices   列器件库（path）
          create    新建工程并画图
        """
        if not getattr(self, "lceda", None):
            return text, False
        raw = str(text or "")
        m = self._PCB_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        prefix = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (prefix + NL + NL) if prefix else ""

        if spec is None:
            return prefix + "PCB 那边我没看懂要做什么", True

        from .senses import eprj as E

        op = str(spec.get("op") or spec.get("action") or "read").strip().lower()
        path = str(spec.get("path") or "").strip()

        try:
            if op in ("read", "读", "概览"):
                if not path:
                    return prefix + "要读哪个 .eprj？", True
                info = E.read_project(path)
                rows = [
                    f"工程：{info['name']}",
                    f"原理图：{len(info['schematics'])} 张",
                    f"文档：{len(info['documents'])} 个",
                ]
                for d in info["documents"][:5]:
                    rows.append(f"  {d['title']}（type {d['type']}，{d['size']} 字节）")
                return prefix + NL.join(rows), True

            if op in ("elements", "元素", "读元素"):
                if not path:
                    return prefix + "要读哪个 .eprj？", True
                lines = E.read_schematic(path)
                from collections import Counter

                kinds = Counter(x[0] for x in lines if x)
                rows = [f"共 {len(lines)} 个元素："]
                for k, n in kinds.most_common(10):
                    rows.append(f"  {k} × {n}")
                return prefix + NL.join(rows), True

            if op in ("devices", "器件"):
                if not path:
                    return prefix + "要读哪个 .eprj？", True
                devs = E.list_devices(path)
                if not devs:
                    return prefix + "工程里没有器件", True
                rows = [f"{d['title']}（{d['uuid'][:12]}…）" for d in devs[:10]]
                return prefix + "器件库：" + NL + NL.join(rows), True

            if op in ("layout", "自动布局", "摆放"):
                from .senses.lceda_api import LcedaApi, LcedaApiError, auto_place
                uuid = str(spec.get("pcb_uuid") or spec.get("uuid") or "")
                a = LcedaApi()
                try:
                    a.ensure_started()
                    a.connect()
                    if not uuid:
                        rows0 = a.pcbs() or []
                        if not rows0:
                            a.close()
                            return (prefix + "嘉立创里没有打开的 PCB。"
                                    "先打开一个工程"), True
                        uuid = rows0[0]["uuid"]
                    dry = bool(spec.get("dry_run", False))
                    r2 = auto_place(
                        a, uuid,
                        iterations=int(spec.get("iterations") or 400),
                        dry_run=dry)
                    a.close()
                    rows = [
                        f"布局优化：连线总长 "
                        f"{r2['wire_before']} → {r2['wire_after']}mm"
                        f"（减少 {r2['improvement_pct']}%）",
                        f"移动了 {r2['moved']}/{r2['components']} 个元件，"
                        f"板子 {r2['board_mm'][0]}×{r2['board_mm'][1]}mm",
                    ]
                    if dry:
                        rows.append("（只是试算，没有改动）")
                    else:
                        rows.append("已导回嘉立创，重新布线前记得先清掉旧走线")
                    return prefix + NL.join(rows), True
                except LcedaApiError as exc:
                    try:
                        a.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return prefix + f"布局失败：{exc}", True

            if op in ("repour", "重铺铜", "铺铜"):
                from .senses.lceda_api import (LcedaApi, LcedaApiError,
                                               list_pours, repour)
                a = LcedaApi()
                try:
                    a.ensure_started()
                    a.connect()
                    pcbs = a.pcbs() or []
                    if pcbs:
                        a.call("dmt_EditorControl.openDocument",
                               pcbs[0]["uuid"])
                        import time as _t
                        _t.sleep(5)
                    act = str(spec.get("action") or "list").lower()
                    if act in ("list", "看", "状态"):
                        pours = list_pours(a)
                        a.close()
                        if not pours:
                            return prefix + "当前没有铺铜", True
                        rows = []
                        for p2 in pours:
                            rows.append(
                                f"  {p2.get('name')}  {p2.get('net')}"
                                f"  第 {p2.get('layer')} 层  "
                                f"{p2.get('fills')} 个填充区")
                        return prefix + NL.join(rows), True
                    r2 = repour(
                        a,
                        net=str(spec.get("net") or "GND"),
                        layers=spec.get("layers"),
                        dry_run=bool(spec.get("dry_run", False)))
                    a.close()
                    if r2.get("dry_run"):
                        return (prefix + "试算：会删 "
                                f"{len(r2['before'])} 块、建 "
                                f"{len(r2['will_create'])} 块", True)
                    rows = [f"删了 {r2['deleted']} 块旧铺铜，"
                            f"新建 {len(r2['created'])} 块",
                            f"板框 {r2['outline']['w']:.1f}×"
                            f"{r2['outline']['h']:.1f}mm"]
                    if r2.get("needs_ui_repour"):
                        rows.append(
                            "⚠ 铜皮还没算出来。嘉立创没有"
                            "重算铺铜的 API，要你到界面里点一下"
                            "「重新铺铜」，或者保存重开")
                    else:
                        rows.append(f"已生成 {r2['fills']} 个填充区")
                    return prefix + NL.join(rows), True
                except LcedaApiError as exc:
                    try:
                        a.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return prefix + f"铺铜操作失败：{exc}", True

            if op in ("auto_flow", "全流程", "一步做完"):
                # 识图 → 匹配 → 建板 → 布局 → 布线，一次做完
                return self._pcb_auto_flow(prefix, spec, NL)

            if op in ("tune", "调优", "模型布局"):
                # 让主控模型参与布局参数决策
                from .senses.lceda_api import (LcedaApi, LcedaApiError,
                                               get_layout_json, enrich_with_3d,
                                               import_layout_json)
                from .senses.pcb_tune import tune, full_metrics, score_of
                import copy as _copy

                a = LcedaApi()
                try:
                    a.ensure_started()
                    a.connect()
                    pcbs = a.pcbs() or []
                    if not pcbs:
                        a.close()
                        return prefix + "嘉立创里没有打开的 PCB", True
                    a.call("dmt_EditorControl.openDocument", pcbs[0]["uuid"])
                    import time as _t
                    _t.sleep(6)

                    data = json.loads(get_layout_json(a))
                    data = enrich_with_3d(a, data)

                    m0 = full_metrics(data)
                    rows = ["当前布局诊断：",
                            f"  贴边违规 {m0['edge']['penalty']:.0f}"
                            f"（{len(m0['edge']['violations'])} 个元件没贴边）",
                            f"  分散不足 {m0['dispersion']['penalty']:.0f}"
                            f"（{m0['dispersion']['pairs_too_close']} 对太挤）",
                            f"  铺开不均 {m0['coverage']['penalty']:.1f}",
                            f"  HPWL {m0['hpwl']:.0f}mm、交叉 {m0['crossings']}",
                            ""]

                    gcfg = self.cfg.get("gateway") or {}
                    best, score, hist = tune(
                        data, self.llm,
                        gcfg.get("plan_model") or "glm-5.3",
                        requirements=str(spec.get("requirements") or ""),
                        rounds=int(spec.get("rounds") or 2),
                        iterations=int(spec.get("iterations") or 120000))

                    if not hist:
                        a.close()
                        return prefix + NL.join(rows) + "调优没跑起来", True

                    bm = full_metrics(best)
                    rows.append(f"模型调优后（评分 {score}）：")
                    rows.append(f"  贴边 {bm['edge']['penalty']:.0f}"
                                f"、分散 {bm['dispersion']['penalty']:.0f}"
                                f"、铺开 {bm['coverage']['penalty']:.1f}")
                    rows.append(f"  HPWL {bm['hpwl']:.0f}mm、"
                                f"交叉 {bm['crossings']}")
                    if spec.get("apply", True):
                        import_layout_json(
                            a, json.dumps(best, ensure_ascii=False))
                        rows.append("已应用到嘉立创")
                    a.close()
                    return prefix + NL.join(rows), True
                except Exception as exc:  # noqa: BLE001
                    try:
                        a.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return prefix + f"调优失败：{str(exc)[:200]}", True

            if op in ("sch_tiled", "分块识图", "细读原理图"):
                # 分块放大 + 多轮交叉验证，连接数比整图翻倍
                img = str(spec.get("path") or spec.get("image")
                          or spec.get("src") or "").strip()
                if not img:
                    return prefix + "要读哪张原理图？", True
                from .senses.sch_tiled import analyze_tiled, tiled_report
                gcfg = self.cfg.get("gateway") or {}
                try:
                    r2 = analyze_tiled(
                        img,
                        base_url=gcfg.get("base_url")
                        or "http://127.0.0.1:8788/v1",
                        model=gcfg.get("vision_model") or "glm-5v-turbo",
                        rows=int(spec.get("rows") or 2),
                        cols=int(spec.get("cols") or 3),
                    )
                    return prefix + tiled_report(r2), True
                except Exception as exc:  # noqa: BLE001
                    return prefix + f"分块识图失败：{str(exc)[:200]}", True

            if op in ("sch_build", "画原理图", "生成原理图"):
                # 把识别出来的元件放进嘉立创原理图
                img = str(spec.get("path") or spec.get("image") or "").strip()
                from .senses.lceda_api import (LcedaApi as _LA,
                                               open_schematic, build_schematic)
                from .senses.sch_image import analyze_image
                gcfg = self.cfg.get("gateway") or {}
                a = _LA()
                try:
                    a.ensure_started()
                    a.connect()
                    open_schematic(a)
                    if img:
                        r2 = analyze_image(
                            img, api=a,
                            base_url=gcfg.get("base_url")
                            or "http://127.0.0.1:8788/v1",
                            model=gcfg.get("vision_model")
                            or "glm-5v-turbo", do_match=True)
                        comps = r2["resolved"]
                    else:
                        # 用 spec 里直接给的元件表
                        comps = spec.get("components") or []
                    res = build_schematic(
                        a, comps,
                        add_to_pcb=bool(spec.get("add_to_pcb", True)),
                        dry_run=bool(spec.get("dry_run", False)),
                        cols=int(spec.get("cols") or 6))
                    a.close()
                    if res["dry_run"]:
                        rows = [f"试算：会放 {len(res['plan'])} 个元件",
                                "（没真放，加 {\"dry_run\":false} 才执行）"]
                        for p2 in res["plan"][:10]:
                            rows.append(f"  {p2['ref']}  {p2['device']}")
                        return prefix + NL.join(rows), True
                    rows = [f"放进原理图 {len(res['placed'])} 个"]
                    if res["failed"]:
                        rows.append(f"失败 {len(res['failed'])} 个："
                                    + "、".join(
                                        f["ref"] for f in res["failed"][:6]))
                    if res["skipped"]:
                        rows.append(f"跳过 {len(res['skipped'])} 个"
                                    "（器件没匹配上或已存在）")
                    if spec.get("add_to_pcb", True):
                        rows.append("封装已同步到 PCB")
                    return prefix + NL.join(rows), True
                except Exception as exc:  # noqa: BLE001
                    try:
                        a.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return prefix + f"画原理图失败：{str(exc)[:200]}", True

            if op in ("sch_image", "读原理图", "原理图识别", "识图"):
                # 原理图图片 → 元件清单 + 器件库匹配
                img = str(spec.get("path") or spec.get("image")
                          or spec.get("src") or "").strip()
                if not img:
                    return prefix + "要读哪张原理图？给图片路径", True
                from .senses.lceda_api import LcedaApi as _LA
                from .senses.sch_image import analyze_image
                gcfg = self.cfg.get("gateway") or {}
                a = _LA()
                try:
                    do_match = bool(spec.get("match", True))
                    if do_match:
                        a.ensure_started()
                        a.connect()
                    r2 = analyze_image(
                        img, api=a if do_match else None,
                        base_url=gcfg.get("base_url")
                        or "http://127.0.0.1:8788/v1",
                        model=gcfg.get("vision_model") or "glm-5v-turbo",
                        do_match=do_match)
                    a.close()
                    return prefix + r2["report"], True
                except Exception as exc:  # noqa: BLE001
                    try:
                        a.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return prefix + f"识图失败：{str(exc)[:200]}", True

            if op in ("autoroute", "freerouting", "专业布线"):
                # DSN → Freerouting → SES，全程在嘉立创内部完成
                from .senses.lceda_api import (LcedaApi, LcedaApiError,
                                               route_pcb_via_api)
                uuid = str(spec.get("pcb_uuid") or spec.get("uuid") or "")
                a = LcedaApi()
                try:
                    a.ensure_started()
                    a.connect()
                    if not uuid:
                        rows0 = a.pcbs() or []
                        if not rows0:
                            a.close()
                            return (prefix + "嘉立创里没有打开的 PCB。"
                                    "先用【PCB】{\"op\":\"api\","
                                    "\"action\":\"pcbs\"} 看看，"
                                    "或在嘉立创里打开工程"), True
                        uuid = rows0[0]["uuid"]
                    r2 = route_pcb_via_api(
                        a, uuid,
                        passes=int(spec.get("passes") or 10),
                    )
                    a.close()
                    rows = [
                        f"布线完成：{r2['unrouted']} 个未布通、"
                        f"{r2['violations']} 个违规",
                        f"走线 {r2['lines_before']} → {r2['lines_after']} 条、"
                        f"过孔 {r2['vias']} 个",
                        f"DSN {r2['dsn_size'] // 1024}KB → "
                        f"SES {r2['ses_size'] // 1024}KB，"
                        f"耗时 {r2['elapsed_s']}s",
                    ]
                    if r2.get("score"):
                        rows.append(f"评分 {r2['score']}")
                    rows.append("布线已导回嘉立创，记得跑一次 DRC 确认")
                    return prefix + NL.join(rows), True
                except LcedaApiError as exc:
                    try:
                        a.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return prefix + f"布线失败：{exc}", True

            if op in ("pcb", "看板", "读pcb", "板子"):
                if not path:
                    return prefix + "要看哪个 .eprj？", True
                from .senses import pcb as P
                bi = P.read_pcb(path)
                st = bi["stackup"]
                rows = [
                    f"层数：{bi['n_layers']} 层",
                    f"铜层：{'、'.join(l['name'] for l in bi['layers'])}",
                    f"网络 {len(bi['nets'])} 个、元件 {len(bi['components'])} 个、"
                    f"走线 {len(bi['traces'])} 条",
                ]
                cu = [s for s in st if s["is_copper"]]
                if cu:
                    # 只累加有厚度的层。LAYER_PHYS 里有一批厚度为 0 的
                    # 占位记录（丝印/阻焊之类），算进去会把板厚算错。
                    total = sum(s["thickness_mm"] for s in st
                                if s["thickness_mm"] > 0)
                    if total > 0:
                        rows.append(f"板厚约 {total:.2f}mm")
                return prefix + NL.join(rows), True

            if op in ("stackup", "层数", "推荐层数", "几层"):
                if not path:
                    return prefix + "要看哪个 .eprj？", True
                from .senses import pcb as P
                bi = P.read_pcb(path)
                want = spec.get("layers") or spec.get("n_layers")
                if want:
                    n = int(want)
                    why = f"按你要求的 {n} 层"
                else:
                    hs = bool(spec.get("high_speed"))
                    bga = bool(spec.get("bga"))
                    n, why = P.suggest_stackup(
                        len(bi["nets"]), len(bi["components"]),
                        has_high_speed=hs, has_bga=bga)
                plan = P.plan_stackup(n)
                rows = [f"建议 {n} 层：{why}", ""]
                for x in plan:
                    rows.append(
                        f"  {P.LAYER_NAME.get(x['layer'], x['layer'])}"
                        f"（{x['role']}）：{x['note']}")
                return prefix + NL.join(rows), True

            if op in ("route", "布线", "自动布线"):
                if not path:
                    return prefix + "要给哪个 .eprj 布线？", True
                from .senses import pcb as P
                out = str(spec.get("out") or "").strip()
                if not out:
                    stem = Path(path).stem
                    out = str(Path(path).parent / f"{stem}_routed.eprj")
                n_layers = spec.get("layers") or spec.get("n_layers")
                try:
                    saved, res = P.write_pcb(
                        path, out,
                        n_layers=int(n_layers) if n_layers else None,
                        cell_mm=float(spec.get("cell") or 0.3),
                        trace_mm=float(spec.get("trace") or 0.25),
                        clearance_mm=float(spec.get("clearance") or 0.2),
                        pour_gnd=bool(spec.get("pour", True)),
                        pour_net=str(spec.get("pour_net") or "GND"),
                        replace_traces=bool(spec.get("replace", False)),
                    )
                except ValueError as exc:
                    return prefix + f"布不了：{exc}", True
                s2 = res["stats"]
                rows = [
                    f"布线完成：{s2['nets_routed']}/{s2['nets_total']} 个网络",
                    f"走线 {s2['trace_count']} 条、过孔 {s2['via_count']} 个、"
                    f"铺铜 {res.get('pours', 0)} 层",
                    f"板子 {s2['board_mm'][0]}×{s2['board_mm'][1]}mm，"
                    f"{s2['n_layers']} 层",
                    f"存到：{saved}",
                ]
                if res["failed"]:
                    bad = [f["net"] for f in res["failed"]][:6]
                    rows.append("这几个没布通：" + "、".join(bad))
                return prefix + NL.join(rows), True

            if op in ("api", "官方api", "驱动"):
                # 通过官方扩展 API 驱动嘉立创（需要带调试端口启动）
                from .senses.lceda_api import LcedaApi, LcedaApiError
                act = str(spec.get("action") or "").strip().lower()
                a = LcedaApi()
                try:
                    if act in ("status", "状态", ""):
                        return prefix + a.status(), True
                    if act in ("layers", "层数"):
                        if spec.get("set") is not None:
                            a.ensure_started()
                            ok = a.set_copper_layers(spec["set"])
                            a.close()
                            return (prefix + f"层数改成 {spec['set']} 层："
                                    + ("成功" if ok else "失败")), True
                        a.ensure_started()
                        n = a.copper_layers()
                        a.close()
                        return prefix + f"当前 {n} 层", True
                    if act in ("pcbs", "列表"):
                        a.ensure_started()
                        rows = a.pcbs()
                        a.close()
                        if not rows:
                            return prefix + "嘉立创里没有打开的 PCB", True
                        return prefix + NL.join(
                            f"{r.get('title') or r.get('uuid')}"
                            for r in rows[:10]), True
                    if act in ("dsn", "导出dsn"):
                        out = str(spec.get("out") or "").strip()
                        if not out:
                            out = str(Path.cwd() / "data" / "eprj"
                                      / "autoroute.dsn")
                        a.ensure_started()
                        p2, size = a.export_dsn(out)
                        a.close()
                        return (prefix + f"DSN 导出了：{p2}"
                                + f"（{size // 1024}KB）。"
                                + "交给 Freerouting 布完再导回"), True
                    if act in ("drc", "检查"):
                        a.ensure_started()
                        r2 = a.drc()
                        a.close()
                        return prefix + f"DRC 结果：{str(r2)[:300]}", True
                    return prefix + f"不支持的 API 操作：{act}", True
                except LcedaApiError as exc:
                    try:
                        a.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return prefix + f"API 调不了：{exc}", True

            if op in ("create", "新建", "生成"):
                title = str(spec.get("title") or spec.get("name") or "新工程")
                out = str(spec.get("out") or "").strip()
                if not out:
                    out = str(Path.cwd() / "data" / "eprj" / f"{title}.eprj")

                b = E.SchBuilder()
                drawn = 0
                for it in (spec.get("draw") or spec.get("entities") or [])[:100]:
                    if not isinstance(it, dict):
                        continue
                    kind = str(it.get("type") or "").lower()
                    try:
                        if kind in ("wire", "线", "导线"):
                            pts = it.get("points") or []
                            if len(pts) >= 4:
                                b.polyline(pts)
                                drawn += 1
                            elif it.get("p1") and it.get("p2"):
                                b.wire(it["p1"][0], it["p1"][1],
                                       it["p2"][0], it["p2"][1])
                                drawn += 1
                        elif kind in ("rect", "矩形"):
                            p1 = it.get("p1") or [0, 0]
                            p2 = it.get("p2") or [100, 100]
                            b.rect(p1[0], p1[1], p2[0], p2[1])
                            drawn += 1
                        elif kind in ("poly", "polyline", "折线"):
                            pts = it.get("points") or []
                            if len(pts) >= 4:
                                b.polyline(pts, close=bool(it.get("close")))
                                drawn += 1
                        elif kind in ("text", "文字"):
                            b.text(str(it.get("text") or ""),
                                   *((it.get("at") or [100, 100])[:2]))
                            drawn += 1
                        elif kind in ("component", "元件"):
                            su = str(it.get("symbol") or "").strip()
                            if su:
                                b.component(
                                    su,
                                    *((it.get("at") or [0, 0])[:2]),
                                    designator=str(it.get("designator") or ""),
                                    value=str(it.get("value") or ""),
                                )
                                drawn += 1
                    except Exception:  # noqa: BLE001
                        continue

                eb = E.EprjBuilder(title).set_schematic(b.build())
                saved = eb.save(out)
                return (prefix + f"工程建好了：{saved}"
                        + (f"（{drawn} 个图元）" if drawn else "")), True
        except Exception as exc:  # noqa: BLE001
            return prefix + f"PCB 没弄成……{str(exc)[:150]}", True

        return prefix + "不支持的 PCB 操作：" + op, True


    def _pcb_auto_flow(self, prefix, spec, NL):
        """识图 → 匹配 → 建板 → 布局 → 布线，一次做完。

        用户发电路图说"画板"时用这个，不用一步步调。
        """
        import time as _t

        from .senses.lceda_api import LcedaApi, LcedaApiError
        from .senses.sch_image import analyze_image

        img = str(spec.get("path") or spec.get("image") or "").strip()
        if not img:
            return prefix + "要画哪张电路图？给图片路径", True

        gcfg = self.cfg.get("gateway") or {}
        rows = []
        a = LcedaApi()
        try:
            # ---------- 1) 识图 ----------
            a.ensure_started()
            a.connect()
            rows.append("1) 识图…")
            r = analyze_image(
                img, api=a,
                base_url=gcfg.get("base_url") or "http://127.0.0.1:8788/v1",
                model=gcfg.get("vision_model") or "glm-5v-turbo")
            parsed = r.get("parsed") or {}
            resolved = r.get("resolved") or []
            comps = parsed.get("components") or []
            nets = parsed.get("nets") or []
            matched = [x for x in resolved if x.get("status") == "matched"]
            missing = [x for x in resolved if x.get("status") != "matched"]

            rows.append(f"   {len(comps)} 个元件、{len(nets)} 个网络，"
                        f"匹配上 {len(matched)} 个")
            if missing:
                rows.append("   没匹配上：" + "、".join(
                    x.get("ref", "?") for x in missing[:6]))

            if not matched:
                a.close()
                return (prefix + NL.join(rows) +
                        "\n器件库一个都没匹配上，没法画板。"
                        "告诉我具体型号，或者检查图片清晰度。"), True

            # ---------- 2) 找目标 PCB ----------
            rows.append("2) 找目标 PCB…")
            pcbs = a.pcbs() or []
            if not pcbs:
                a.close()
                return (prefix + NL.join(rows) +
                        "\n嘉立创里没有打开的 PCB 工程。"
                        "先在嘉立创里新建一个工程，我再往里画。"), True

            pcb_uuid = str(spec.get("pcb_uuid") or pcbs[0]["uuid"])
            a.call("dmt_EditorControl.openDocument", pcb_uuid)
            _t.sleep(6)
            rows.append(f"   用 PCB1（{pcb_uuid[:8]}）")

            # ---------- 3) 放元件到原理图 ----------
            rows.append("3) 放元件到原理图…")
            try:
                from .senses.lceda_api import open_schematic, place_component
                open_schematic(a)
                ok_place = 0
                for i, x in enumerate(matched):
                    m = x.get("matched") or {}
                    try:
                        pid = place_component(
                            a, m["uuid"], m["library_uuid"],
                            300 + i * 500, 500,
                            add_to_bom=True, add_to_pcb=True)
                        if pid:
                            ok_place += 1
                    except LcedaApiError:
                        pass
                    _t.sleep(0.5)
                rows.append(f"   放了 {ok_place}/{len(matched)} 个元件")
                if ok_place == 0:
                    raise LcedaApiError("一个元件都没放进去")
            except Exception as exc:  # noqa: BLE001
                rows.append(f"   放元件失败：{str(exc)[:80]}")

            # ---------- 4) 布局 ----------
            rows.append("4) 自动布局…")
            layout_ok = False
            try:
                from .senses.lceda_api import auto_place
                pcb_info = next(
                    (p for p in (a.pcbs() or [])
                     if p.get("uuid") == pcb_uuid), None)
                if pcb_info:
                    lr = auto_place(a, pcb_uuid, iterations=80000,
                                    dry_run=False, from_scratch=True)
                    rows.append(f"   HPWL {lr.get('wire_before', 0):.0f} → "
                                f"{lr.get('wire_after', 0):.0f}mm")
                    layout_ok = True
                else:
                    rows.append("   找不到 PCB，跳过布局")
            except Exception as exc:  # noqa: BLE001
                rows.append(f"   布局失败：{str(exc)[:80]}")

            # ---------- 5) 布线 ----------
            if layout_ok and spec.get("route", True):
                rows.append("5) 自动布线…")
                try:
                    from .senses.lceda_api import route_pcb_via_api
                    a.call("dmt_EditorControl.openDocument", pcb_uuid)
                    _t.sleep(5)
                    rr = route_pcb_via_api(a, pcb_uuid, passes=20)
                    rows.append(
                        f"   {rr.get('unrouted', '?')} 个未布通、"
                        f"{rr.get('violations', '?')} 个违规，"
                        f"评分 {rr.get('score', '?')}")
                except Exception as exc:  # noqa: BLE001
                    rows.append(f"   布线失败：{str(exc)[:80]}")

            rows.append("")
            rows.append("板子画好了，在嘉立创里打开 PCB1 就能看。")
            a.close()
            return prefix + NL.join(rows), True

        except Exception as exc:  # noqa: BLE001
            try:
                a.close()
            except Exception:  # noqa: BLE001
                pass
            return prefix + f"全流程失败：{str(exc)[:200]}", True


    # ---------- VMware ----------

    _VMWARE_RE = re.compile(r"[【\[]\s*(VMware|vmware|虚拟机)\s*[】\]]\s*")

    def try_vmware(self, text, sender_id=""):
        """识别【VMware】{...}，控制虚拟机。

        op 支持：
          list / status       列出/状态
          start / stop / reset / suspend    启停
          snapshot / revert / delete_snapshot / snapshots   快照
          run                 在虚拟机里跑程序（guest_user 要配）
          copy_in / copy_out  文件进出
          shot                截虚拟机屏
        """
        if not getattr(self, "vmware", None):
            return text, False
        raw = str(text or "")
        m = self._VMWARE_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        prefix = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (prefix + NL + NL) if prefix else ""

        if spec is None:
            return prefix + "虚拟机操作我没看懂", True

        vm = self.vmware
        op = str(spec.get("op") or spec.get("action") or "list").strip().lower()
        vmx = str(spec.get("vmx") or spec.get("path") or spec.get("name") or "").strip()

        if op in ("list", "列表", "status", "状态"):
            running = vm.list_running()
            if not running:
                return prefix + "现在没有虚拟机在跑。", True
            return prefix + "在跑 " + str(len(running)) + " 台：" + NL + NL.join(running), True

        if not vmx:
            return prefix + "要给虚拟机路径（.vmx）", True

        if op in ("start", "启动", "开"):
            ok, note = vm.start(vmx, gui=bool(spec.get("gui", True)))
            return prefix + (note if ok else ("没启动：" + note)), True

        if op in ("stop", "关闭", "关机"):
            ok, note = vm.stop(vmx, hard=bool(spec.get("hard")))
            return prefix + (note if ok else ("没关上：" + note)), True

        if op in ("reset", "重启"):
            ok, note = vm.reset(vmx, hard=bool(spec.get("hard")))
            return prefix + (note if ok else ("没重启：" + note)), True

        if op in ("suspend", "挂起", "暂停"):
            ok, note = vm.suspend(vmx)
            return prefix + (note if ok else ("没挂起：" + note)), True

        if op in ("snapshot", "快照"):
            name = str(spec.get("name_snap") or spec.get("snap") or "").strip()
            if not name:
                return prefix + "快照要起个名字", True
            ok, note = vm.snapshot(vmx, name)
            return prefix + ("快照建好了：" + name if ok else ("没建上：" + note)), True

        if op in ("revert", "恢复快照"):
            name = str(spec.get("name_snap") or spec.get("snap") or "").strip()
            if not name:
                return prefix + "要恢复到哪个快照？", True
            ok, note = vm.revert(vmx, name)
            return prefix + ("恢复好了：" + name if ok else ("没恢复：" + note)), True

        if op in ("snapshots", "快照列表"):
            snaps = vm.list_snapshots(vmx)
            if not snaps:
                return prefix + "这个虚拟机还没有快照。", True
            return prefix + "快照：" + NL + NL.join(snaps), True

        if op in ("photos", "shot", "截图"):
            out = str(spec.get("out") or "").strip()
            if not out:
                return prefix + "要给保存路径（out）", True
            ok, note = vm.screenshot(vmx, out)
            return prefix + (("截好了：" + out) if ok else ("没截成：" + note)), True

        return prefix + "不支持的虚拟机操作：" + op, True

    # ---------- 远程桌面 ----------

    _RDP_RE = re.compile(r"[【\[]\s*(远程桌面|RDP|rdp)\s*[】\]]\s*")

    def try_rdp(self, text, sender_id=""):
        """识别【远程桌面】{...}。

        op 支持：
          connect    连接（host 或 path）
          save       保存一个连接配置（name/host/width/height）
          list       列出已保存的连接
          close      断开所有连接
          status     状态
        """
        if not getattr(self, "rdp", None):
            return text, False
        raw = str(text or "")
        m = self._RDP_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        prefix = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (prefix + NL + NL) if prefix else ""

        if spec is None:
            return prefix + "远程桌面的操作我没看懂", True

        rd = self.rdp
        op = str(spec.get("op") or spec.get("action") or "status").strip().lower()

        if op in ("status", "状态"):
            return prefix + rd.status(), True

        if op in ("list", "列表"):
            items = rd.list_profiles()
            if not items:
                return prefix + "还没有保存过连接。", True
            rows = [x.get("name", "") + " — " + str(x.get("host") or "")
                    for x in items]
            return prefix + "已保存：" + NL + NL.join(rows), True

        if op in ("connect", "连接"):
            ok, note = rd.connect(
                host=str(spec.get("host") or ""),
                path=str(spec.get("path") or ""),
                width=int(spec.get("width") or 0),
                height=int(spec.get("height") or 0),
                fullscreen=bool(spec.get("fullscreen")),
            )
            return prefix + (note if ok else ("没连上：" + note)), True

        if op in ("save", "保存"):
            p, note = rd.save_host(
                str(spec.get("name") or spec.get("host") or "server"),
                str(spec.get("host") or ""),
                str(spec.get("username") or ""),
                int(spec.get("width") or 1920),
                int(spec.get("height") or 1080),
            )
            return prefix + (note if p else ("没保存：" + note)), True

        if op in ("close", "断开", "关闭"):
            ok, note = rd.disconnect_all()
            return prefix + note, True

        return prefix + "不支持的远程桌面操作：" + op, True

    # ---------- MATLAB ----------

    _MATLAB_RE = re.compile(r"[【\[]\s*(MATLAB|matlab)\s*[】\]]\s*")

    def try_matlab(self, text, sender_id=""):
        """识别【MATLAB】{...}，跑 MATLAB 代码。

        op:
          eval     算表达式（expr 字段）
          run      跑代码（code 字段）
          stats    对 data 数组做描述统计
          fft      频谱分析
          hist     直方图
        """
        if not getattr(self, "matlab", None):
            return text, False
        raw = str(text or "")
        m = self._MATLAB_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        prefix = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (prefix + NL + NL) if prefix else ""

        if spec is None:
            return prefix + "MATLAB 那边我没看懂要算什么", True

        mm = self.matlab
        op = str(spec.get("op") or spec.get("action") or "run").strip().lower()

        if op in ("eval", "算", "计算"):
            expr = str(spec.get("expr") or spec.get("code") or "").strip()
            if not expr:
                return prefix + "要算什么表达式？", True
            ok, out = mm.eval_expr(expr)
            return prefix + (out if ok else ("算不出来：" + out)), True

        if op in ("stats", "统计", "描述统计"):
            data = spec.get("data") or spec.get("x") or []
            ok, out = mm.analyze(data, "stats")
            return prefix + (out if ok else ("算失败：" + out)), True

        if op in ("fft", "频谱"):
            data = spec.get("data") or spec.get("x") or []
            ok, out = mm.analyze(data, "fft")
            return prefix + (out if ok else ("算失败：" + out)), True

        if op in ("hist", "直方图"):
            data = spec.get("data") or spec.get("x") or []
            ok, out = mm.analyze(data, "hist")
            return prefix + (out if ok else ("算失败：" + out)), True

        if op in ("run", "跑", "执行"):
            code = str(spec.get("code") or "").strip()
            if not code:
                return prefix + "要跑什么代码？", True
            ok, out = mm.run(code)
            return prefix + (out if ok else ("跑失败：" + out)), True

        return prefix + "不支持的 MATLAB 操作：" + op, True

    # ---------- Cinema 4D ----------

    _C4D_RE = re.compile(r"[【\[]\s*(C4D|Cinema4D|cinema4d)\s*[】\]]\s*")

    def try_c4d(self, text, sender_id=""):
        """识别【C4D】{...}，建场景 / 渲染。

        op:
          build   建场景（shapes 数组）
          render  渲染（file 字段）
          run     跑自定义 Python 代码
        """
        if not getattr(self, "c4d", None):
            return text, False
        raw = str(text or "")
        m = self._C4D_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        prefix = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (prefix + NL + NL) if prefix else ""

        if spec is None:
            return prefix + "C4D 那边我没看懂", True

        cc = self.c4d
        op = str(spec.get("op") or spec.get("action") or "build").strip().lower()

        if op in ("build", "建", "建模"):
            ok, out = cc.build(
                spec.get("shapes") or [],
                str(spec.get("title") or "model"),
            )
            return prefix + (out if ok else ("没建成：" + out)), True

        if op in ("render", "渲染"):
            f = str(spec.get("file") or spec.get("path") or "").strip()
            if not f:
                return prefix + "要渲染哪个 .c4d？", True
            ok, out = cc.render(f, str(spec.get("out") or ""))
            return prefix + (out if ok else ("没渲出来：" + out)), True

        if op in ("run", "跑"):
            code = str(spec.get("code") or "").strip()
            if not code:
                return prefix + "要跑什么代码？", True
            ok, out = cc.run(code)
            return prefix + (out if ok else ("跑失败：" + out)), True

        return prefix + "不支持的 C4D 操作：" + op, True

    # ---------- Adobe ----------

    _ADOBE_RE = re.compile(
        r"[【\[]\s*(AE|PR|AU|AfterEffects|Premiere|Audition)\s*[】\]]\s*",
        re.I,
    )

    def try_adobe(self, text, sender_id=""):
        """识别【AE】/【PR】/【AU】{...}。

        AE 有真 CLI：op=render 能无界面渲染。
        PR/AU 只能生成脚本或启动软件——不承诺自动剪辑。
        """
        if not getattr(self, "adobe", None):
            return text, False
        raw = str(text or "")
        m = self._ADOBE_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        prefix = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (prefix + NL + NL) if prefix else ""

        tag = m.group(1).lower()
        is_ae = "ae" == tag or "aftereffects" in tag
        is_pr = "pr" == tag or "premiere" in tag

        if spec is None:
            return prefix + "Adobe 那边我没看懂", True

        ad = self.adobe
        op = str(spec.get("op") or spec.get("action") or "").strip().lower()

        if is_ae:
            if op in ("render", "渲染"):
                f = str(spec.get("project") or spec.get("path") or "").strip()
                if not f:
                    return prefix + "要渲染哪个 .aep？", True
                ok, out = ad.render_ae(
                    f,
                    comp=str(spec.get("comp") or ""),
                    out=str(spec.get("out") or ""),
                    fmt=str(spec.get("fmt") or spec.get("format") or ""),
                    start=spec.get("start"),
                    end=spec.get("end"),
                )
                return prefix + (out if ok else ("没渲出来：" + out)), True
            if op in ("comps", "合成", "list"):
                f = str(spec.get("project") or spec.get("path") or "").strip()
                if not f:
                    return prefix + "要看哪个 .aep？", True
                comps, note = ad.list_comps(f)
                if not comps:
                    return prefix + "没读到合成：" + note, True
                rows = [
                    f"{c['name']}（{c['size']}）" if c.get("size") else c["name"]
                    for c in comps
                ]
                return prefix + "这个工程里有：" + "、".join(rows), True
            return prefix + (
                "AE 支持 render（渲染）/ comps（看有哪些合成）"), True

        if is_pr:
            if op in ("script", "脚本", "template"):
                kind = str(spec.get("kind") or "import_media")
                code = ad.premiere_template(kind, spec.get("params") or {})
                if not code:
                    return prefix + f"没有这个模板：{kind}", True
                p, note = ad.make_script(code, str(spec.get("name") or kind))
                return prefix + (note if p else note), True
            if op in ("open", "打开"):
                ok, note = ad.open_app("premiere")
                return prefix + note, True
            return prefix + "PR 只支持 script（生成脚本）/ open", True

        # AU
        if op in ("open", "打开"):
            ok, note = ad.open_app("audition")
            return prefix + note, True
        return prefix + "AU 只支持 open（自动剪音频没实现）", True

    # ---------- Photoshop ----------

    _PS_RE = re.compile(r"[【\[]\s*(PS|Photoshop|ps|photoshop)\s*[】\]]\s*")

    def try_photoshop(self, text, sender_id=""):
        """识别【PS】{...}，用 Photoshop 处理图片。

        op: resize / convert / grayscale / rotate / crop /
            levels / brightness / sharpen / watermark / info / batch
        """
        if not getattr(self, "photoshop", None):
            return text, False
        raw = str(text or "")
        m = self._PS_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        prefix = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (prefix + NL + NL) if prefix else ""

        if spec is None:
            return prefix + "PS 那边我没看懂要怎么处理", True

        ps = self.photoshop
        op = str(spec.get("op") or spec.get("action") or "").strip().lower()
        path = str(spec.get("path") or spec.get("src") or spec.get("file") or "").strip()

        try:
            if op in ("info", "信息"):
                if not path:
                    return prefix + "要看哪个文件？", True
                info = ps.info(path)
                rows = [f"{k}: {v}" for k, v in info.items()]
                return prefix + NL.join(rows), True

            if op in ("resize", "改尺寸", "缩放"):
                dest, note = ps.resize(
                    path,
                    width=spec.get("width"),
                    height=spec.get("height"),
                    out=str(spec.get("out") or ""),
                )
                return prefix + note, True

            if op in ("convert", "转格式"):
                dest, note = ps.convert(
                    path,
                    fmt=str(spec.get("fmt") or "jpg"),
                    quality=int(spec.get("quality") or 10),
                    out=str(spec.get("out") or ""),
                )
                return prefix + note, True

            if op in ("grayscale", "灰度"):
                dest, note = ps.grayscale(path, out=str(spec.get("out") or ""))
                return prefix + note, True

            if op in ("rotate", "旋转"):
                dest, note = ps.rotate(
                    path, angle=int(spec.get("angle") or 90),
                    out=str(spec.get("out") or ""),
                )
                return prefix + note, True

            if op in ("crop", "裁剪"):
                dest, note = ps.crop(
                    path,
                    left=float(spec.get("left") or 0),
                    top=float(spec.get("top") or 0),
                    right=float(spec.get("right") or 100),
                    bottom=float(spec.get("bottom") or 100),
                    out=str(spec.get("out") or ""),
                )
                return prefix + note, True

            if op in ("levels", "色阶"):
                dest, note = ps.adjust_levels(
                    path,
                    black=int(spec.get("black") or 0),
                    white=int(spec.get("white") or 255),
                    gamma=float(spec.get("gamma") or 1.0),
                    out=str(spec.get("out") or ""),
                )
                return prefix + note, True

            if op in ("brightness", "亮度", "对比度"):
                dest, note = ps.adjust_brightness(
                    path,
                    brightness=int(spec.get("brightness") or 0),
                    contrast=int(spec.get("contrast") or 0),
                    out=str(spec.get("out") or ""),
                )
                return prefix + note, True

            if op in ("sharpen", "锐化"):
                dest, note = ps.sharpen(
                    path,
                    amount=int(spec.get("amount") or 100),
                    radius=float(spec.get("radius") or 1.0),
                    out=str(spec.get("out") or ""),
                )
                return prefix + note, True

            if op in ("watermark", "水印"):
                txt = str(spec.get("text") or spec.get("content") or "").strip()
                if not txt:
                    return prefix + "水印写什么字？", True
                dest, note = ps.watermark_text(
                    path, txt,
                    opacity=int(spec.get("opacity") or 60),
                    size=int(spec.get("size") or 48),
                    out=str(spec.get("out") or ""),
                )
                return prefix + note, True

            if op in ("batch", "批量"):
                files = spec.get("files") or []
                action = str(spec.get("act") or "resize")
                kwargs = {k: v for k, v in spec.items()
                          if k not in ("op", "files", "act", "path")}
                done, failed = ps.batch(files, action=action, **kwargs)
                line = f"处理了 {len(done)} 张"
                if failed:
                    line += f"，{len(failed)} 张失败"
                return prefix + line, True

        except Exception as exc:  # noqa: BLE001
            return prefix + f"PS 没弄成……{str(exc)[:150]}", True

        return prefix + "不支持的 PS 操作：" + op, True

    # ---------- LINGO ----------

    _LINGO_RE = re.compile(r"[【\[]\s*(LINGO|Lingo|lingo)\s*[】\]]\s*")

    def try_lingo(self, text, sender_id=""):
        """识别【LINGO】{...}，解优化问题。

        op: solve（传 objective/constraints/bounds/sense）/ open / close
        注意：本机 LINGO 是演示版，API 用不了，走 UIA 驱动 GUI。
        """
        if not getattr(self, "lingo", None):
            return text, False
        raw = str(text or "")
        m = self._LINGO_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        prefix = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (prefix + NL + NL) if prefix else ""

        if spec is None:
            return prefix + "LINGO 那边我没看懂要算什么", True

        lg = self.lingo
        op = str(spec.get("op") or spec.get("action") or "solve").strip().lower()

        try:
            if op in ("open", "打开"):
                ok, note = lg.open()
                return prefix + note, True
            if op in ("close", "关闭"):
                ok, note = lg.close()
                return prefix + note, True
            if op in ("solve", "求解", "算"):
                obj = spec.get("objective") or spec.get("obj") or {}
                cons = spec.get("constraints") or spec.get("cons") or []
                bnds = spec.get("bounds") or {}
                sense = str(spec.get("sense") or "MAX").upper()
                if not isinstance(obj, dict) or not obj:
                    return prefix + "要算什么？给个目标函数（objective）", True
                ok, out = lg.solve_model(obj, cons, bnds, sense)
                if not ok:
                    return prefix + f"算不出来：{str(out)[:200]}", True
                from .senses.lingo import format_result

                return prefix + format_result(out), True
            if op in ("last", "看操作"):
                cmds = lg.get_last_actions(20)
                return prefix + ("\n".join(cmds) or "没有记录"), True
        except Exception as exc:  # noqa: BLE001
            return prefix + f"LINGO 没弄成……{str(exc)[:150]}", True

        return prefix + "不支持的 LINGO 操作：" + op, True

    # ---------- Creo ----------

    _CREO_RE = re.compile(r"[【\[]\s*(Creo|CREO|creo)\s*[】\]]\s*")

    def try_creo(self, text, sender_id=""):
        """识别【Creo】{...}，跑 trail 重放。

        op: start（启动录制）/ run（重放 trail）/ list / read / close

        说明：Creo 没有命令行建模接口，UIA 也不可用。
        能做的是"录制一次操作，之后重放"——适合批量重复，
        不适合凭空生成模型。
        """
        if not getattr(self, "creo", None):
            return text, False
        raw = str(text or "")
        m = self._CREO_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        prefix = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (prefix + NL + NL) if prefix else ""

        if spec is None:
            return prefix + "Creo 那边我没看懂", True

        cr = self.creo
        op = str(spec.get("op") or spec.get("action") or "list").strip().lower()

        try:
            if op in ("list", "列表"):
                trails = cr.list_trails()
                if not trails:
                    return prefix + "还没有 trail 文件。", True
                rows = [f"{t['name']}（{t['size']} 字节，{t['mtime']}）"
                        for t in trails[:10]]
                return prefix + "已有 trail：" + NL + NL.join(rows), True

            if op in ("read", "读"):
                path = str(spec.get("path") or "").strip()
                txt, cmds = cr.read_trail(path or None)
                if not cmds:
                    return prefix + "读不到 trail", True
                return prefix + "最近的操作：" + NL + NL.join(cmds[-15:]), True

            if op in ("start", "启动", "录制"):
                ok, note = cr.start()
                return prefix + note, True

            if op in ("run", "重放"):
                path = str(spec.get("path") or "").strip()
                if not path:
                    return prefix + "要重放哪个 trail？", True
                ok, note = cr.run_trail(path)
                return prefix + note, True

            if op in ("close", "关闭"):
                ok, note = cr.close()
                return prefix + note, True
        except Exception as exc:  # noqa: BLE001
            return prefix + f"Creo 没弄成……{str(exc)[:150]}", True

        return prefix + "不支持的 Creo 操作：" + op, True

    # ---------- 图片处理 ----------

    _IMG_RE = re.compile(r"[【\[]\s*图片\s*[】\]]\s*")

    _DOC_RE = re.compile(r"[【\[]\s*文档\s*[】\]]\s*")

    def try_word(self, text, sender_id=""):
        """识别【文档】{...}，把写好的内容存成 .docx。"""
        raw = str(text or "")
        m = self._DOC_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (cleaned + NL + NL) if cleaned else ""
        if spec is None:
            return prefix + "文档内容我没解析出来", True

        from .senses import word

        if not word.available():
            return prefix + "我这边还没装写 Word 的库", True

        body = str(spec.get("content") or spec.get("text") or "").strip()
        if not body:
            return prefix + "内容还是空的，没东西可写", True

        path, note = word.write(
            body,
            title=spec.get("title") or "",
            filename=spec.get("filename") or "",
            out_dir=spec.get("dir") or spec.get("path") or None,
        )
        if not path:
            return prefix + "没写成……" + str(note), True

        # 文件已经落盘，直接把路径告诉用户即可。
        # （原先还往一个 _pending_file 字典里塞了一份，但没有任何地方读它，
        #   等于死代码，清掉免得以后误以为会自动推送文件。）
        return prefix + "写好了：\n" + path, True

    def try_images(self, text, sender_id=""):
        """识别【图片】{...}，用 ImageMagick 处理。"""
        if not self.images or not self.images.available():
            return text, False
        raw = str(text or "")
        m = self._IMG_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        seps = " " + chr(9) + chr(13) + chr(10) + chr(65306) + ":"
        while start < len(raw) and raw[start] in seps:
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        prefix = cleaned + chr(10) + chr(10) if cleaned else ""
        if spec is None:
            return prefix + "我没看懂要怎么处理图片", True

        jid, note = self.images.process(spec)
        if not jid:
            return prefix + "没处理成……" + str(note), True
        self._pending_img = getattr(self, "_pending_img", None) or pending_store.table("img")
        self._pending_img[jid] = {
            "to": sender_id, "text": cleaned, "at": time.time(),
        }
        pending_store.put("img", jid, {
            "to": sender_id, "text": cleaned, "at": time.time(),
        })
        return (prefix + note + chr(12290)), True

    def poll_images(self):
        pending = getattr(self, "_pending_img", None)
        if not pending or not self.images:
            return
        target = self._target_account()
        for jid in list(pending):
            job = self.images.jobs.get(jid) or {}
            if job.get("status") == "running":
                if time.time() - pending[jid]["at"] > 300:
                    self._take_pending("img", jid, pending)
                continue
            item = self._take_pending("img", jid, pending)
            if not item or not target:
                continue
            res = job.get("result") or {}
            account, person, _n = target
            if job.get("ok") and res.get("out"):
                try:
                    import base64
                    b64 = base64.b64encode(Path(res["out"]).read_bytes()).decode()
                    self.outbox.put(
                        account, item.get("to") or person,
                        (self.relay.humanize(
                            f"图片处理好了，操作是 {job.get('op', '处理')}",
                            "弄好了，你看。") if self.relay else "弄好了，你看。"),
                        kind="image",
                        extra={"name": Path(res["out"]).name, "b64": b64},
                    )
                    continue
                except Exception:  # noqa: BLE001
                    pass
            msg = str(res.get("error") or "没处理成")[:150]
            self._relay(account, item.get("to") or person,
                        f"处理图片失败了，原因：{msg}", f"没弄成……{msg[:100]}")

    # ---------- 浏览器 ----------

    _WEB_RE = re.compile(r"[【\[]\s*网页\s*[】\]]\s*")

    def try_browser(self, text, sender_id=""):
        """识别【网页】{...}，用无头浏览器操作网站。"""
        if not self.browser or not self.browser.available():
            return text, False
        raw = str(text or "")
        m = self._WEB_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (cleaned + NL + NL) if cleaned else ""
        if spec is None:
            return prefix + "我没看懂要打开哪个网页", True

        op = str(spec.get("op", "读")).strip()
        url = str(spec.get("url") or "").strip()

        if op in ("读", "读网页", "read"):
            if not url:
                q = str(spec.get("q") or "").strip()
                if not q:
                    return prefix + "要读哪个网页？", True
                body, note = self.browser.search(
                    spec.get("engine") or "bing", q)
            else:
                body, note = self.browser.read(
                    url, spec.get("selector"), int(spec.get("chars") or 1500))
            if body is None:
                return prefix + "没读到……" + str(note), True
            return prefix + body, True

        if op in ("截图", "shot"):
            if not url:
                return prefix + "要截哪个网页？", True
            path, note = self.browser.shot(url)
            if not path:
                return prefix + "没截成……" + str(note), True
            self._pending_img = getattr(self, "_pending_img", None) or pending_store.table("img")
            self._pending_img[path] = {
                "to": sender_id, "text": cleaned, "at": time.time(),
            }
            return (prefix + "截好了。") if prefix else "截好了。", True

        if op in ("搜索", "search"):
            q = str(spec.get("q") or "").strip()
            if not q:
                return prefix + "要查什么？", True
            body, note = self.browser.search(
                spec.get("engine") or "bing", q,
                int(spec.get("chars") or 1500))
            if body is None:
                return prefix + "没查到……" + str(note), True
            return prefix + body, True

        if op in ("点击", "click"):
            target = str(spec.get("target") or spec.get("text") or "").strip()
            if not url or not target:
                return prefix + "要打开哪个页面、点什么？", True
            ok, note = self.browser.click(url, target, spec.get("by") or "text")
            return prefix + ("点了。" if ok else ("没点成……" + str(note))), True

        if op in ("登录", "login"):
            if not url:
                return prefix + "要登录哪个网站？", True
            ok, note = self.browser.login(
                url, int(spec.get("wait") or 180))
            return prefix + (str(note) if ok else ("登录没成……" + str(note))), True

        return text, False

        # ---------- 给用户发文件 ----------

    _SENDFILE_RE = re.compile(r"[【\[]\s*发文件\s*[】\]]\s*")

    def try_send_file(self, text, sender_id=""):
        """识别【发文件】{...}：把电脑上的文件直接发到当前微信对话。

        和【我的微信】里的"发文件"不同——那个是操作用户的微信客户端发给别人，
        这个是机器人把自己这边的文件发到跟用户的对话里。

        **可能一次出现多条。** 实测用户说"把那个 dxf 发给我"、目录里有
        三个时，模型会写：
            【发文件】{"path":"a.dxf"}
            【发文件】{"path":"b.dxf"}
        原来只处理第一条，剩下的连同 JSON 一起原样发出去，用户屏幕上
        就是"目录中有 3 个 DXF，均发给你：【发文件】{"path":"..."}"。
        所以这里循环，把所有标记都消化掉。
        """
        raw = str(text or "")
        if not self._SENDFILE_RE.search(raw):
            return text, False

        NL = chr(10)
        notes = []
        guard = 0
        while self._SENDFILE_RE.search(raw) and guard < 10:
            guard += 1
            m = self._SENDFILE_RE.search(raw)
            start = m.end()
            SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
            while start < len(raw) and raw[start] in SEPS:
                start += 1
            spec, end = _scan_json_object(raw, start)
            # 先把这个标记从正文里剥掉，剩下的交给下一轮
            before = raw[: m.start()]
            after = raw[end:] if (spec and end) else ""
            raw = (before + after).strip()
            note, stop = self._one_send_file(spec, sender_id)
            notes.append(note)
            if stop:
                break

        prefix = raw.strip()
        body = NL.join(n for n in notes if n)
        if prefix and body:
            return prefix + NL + NL + body, True
        return (prefix or body), True

    def _one_send_file(self, spec, sender_id):
        """发一个文件。返回 (这句话, 是否该中止后续)。"""
        NL = chr(10)
        if spec is None:
            return "我不知道要发哪个文件", True

        path = str(spec.get("path") or "").strip().strip('"')

        # 只给了名字没给路径（比如"把面试表发给我"）：先搜再发。
        # 模型经常先输出 find，但任务链只跑一步就结束了，
        # 所以这里补上"搜到唯一一个就直接发"。
        if not path:
            name = str(spec.get("name") or spec.get("keyword")
                       or spec.get("pattern") or "").strip()
            if name:
                try:
                    from .senses import files as _files

                    hits = [x for x in str(
                        _files.search_files(name, self.engine.file_roots, limit=5)
                    ).split("\n") if x.strip()]
                    if len(hits) == 1:
                        path = hits[0].strip()
                    elif len(hits) > 1:
                        return ("找到好几个，你要哪个？\n"
                                + "\n".join(hits[:5])), True
                except Exception:  # noqa: BLE001
                    pass
        if not path:
            return "没给文件路径", False

        from pathlib import Path as _P

        p = _P(path).expanduser()
        if not p.is_file():
            # 名字对不上时，在允许目录里按文件名找一次
            try:
                from .senses import files as _files

                found = _files.search_files(p.name, self.engine.file_roots, limit=5)
                if found and found != "没有找到":
                    return ("没找到这个路径。相近的有：" + NL
                            + "\n".join(found[:3])), False
            except Exception:  # noqa: BLE001
                pass
            return "电脑上没有这个文件：" + path, False

        # 大小上限：微信文件最大 100MB，留点余量
        try:
            size = p.stat().st_size
        except OSError:
            return "读不到文件大小", False
        if size > 95 * 1024 * 1024:
            return (f"文件太大（{size/1048576:.1f}MB），"
                    "微信发不了超过 100MB 的"), False

        if not self.outbox or not sender_id:
            return "现在没有可以发送的通道", False

        account = next((a for a, pid, _ in (self.accounts or [])
                        if pid == sender_id), "")
        try:
            self.outbox.put(account, sender_id, "", kind="file",
                            extra={"path": str(p), "name": p.name})
        except Exception as exc:  # noqa: BLE001
            return "发送失败：" + str(exc)[:80], False
        return f"发你了：{p.name}（{size/1024:.0f}KB）", False

    # ---------- 用户的微信 ----------

    _WX_RE = re.compile(r"[【\[]\s*我的微信\s*[】\]]\s*")

    def try_wechat_desktop(self, text, sender_id=""):
        """识别【我的微信】{...}，操作用户自己的微信客户端。"""
        if not self.wxdesk or not self.wxdesk.available():
            return text, False
        raw = str(text or "")
        m = self._WX_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (cleaned + NL + NL) if cleaned else ""
        if spec is None:
            return prefix + "我没看懂要怎么操作微信", True

        op = str(spec.get("op", "查看会话")).strip()
        who = str(spec.get("who") or "").strip()

        if op in ("查看会话", "会话", "list"):
            items, note = self.wxdesk.sessions(int(spec.get("limit") or 20))
            if items is None:
                return prefix + "看不了……" + str(note), True
            rows = ["最近 " + str(len(items)) + " 个会话："]
            for it in items[:15]:
                rows.append("- " + str(it["name"]) + "：" + str(it["content"]))
            return prefix + NL.join(rows), True

        if op in ("读消息", "读", "read"):
            if not who:
                return prefix + "要读谁的？", True
            msgs, note = self.wxdesk.read(who, int(spec.get("limit") or 20))
            if msgs is None:
                return prefix + "读不了……" + str(note), True
            rows = ["跟「" + who + "」最近 " + str(len(msgs)) + " 条："]
            for mm in msgs[-10:]:
                txt = str(mm["content"])
                if txt.startswith("<?xml"):
                    txt = "[" + str(mm["type"]) + "]"
                rows.append("- " + txt[:80])
            return prefix + NL.join(rows), True

        if op in ("发消息", "发送", "send"):
            content = str(spec.get("text") or spec.get("content") or "").strip()
            if not who or not content:
                return prefix + "要发给谁、发什么？", True
            # 「微信朋友」是通道对"还不知道名字的人"的占位名，
            # 不是真实联系人。模型偶尔会把当前说话人当成收件人填进来，
            # 结果去微信里搜一个不存在的会话。这种情况直接拒绝，
            # 让用户说清楚发给谁。
            if _is_placeholder(who):
                return (prefix + "没说要发给谁——「" + who
                        + "」是占位名，不是真实联系人。"), True
            ok, note = self.wxdesk.send(who, content)
            if ok:
                return prefix + "发给「" + who + "」了。", True
            return prefix + "没发出去……" + str(note), True

        if op in ("发文件", "文件", "file"):
            path = str(spec.get("path") or "").strip()
            if not who or not path:
                return prefix + "要发给谁、发哪个文件？", True
            if _is_placeholder(who):
                return (prefix + "没说要发给谁——「" + who
                        + "」是占位名，不是真实联系人。"), True
            ok, note = self.wxdesk.send_file(who, path)
            body = ("发给「" + who + "」了。") if ok else ("没发出去……" + str(note))
            return prefix + body, True

        return text, False

    # ---------- 用户的 QQ ----------

    _QQ_RE = re.compile(r"[【\[]\s*我的QQ\s*[】\]]\s*")

    def try_qq_desktop(self, text, sender_id=""):
        """识别【我的QQ】{...}，通过 NapCat OneBot 操作用户自己的 QQ。"""
        if not self.qqdesk or not self.qqdesk.available():
            return text, False
        raw = str(text or "")
        m = self._QQ_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        SEPS = " " + chr(9) + chr(13) + chr(10) + chr(65306) + chr(58)
        while start < len(raw) and raw[start] in SEPS:
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        NL = chr(10)
        prefix = (cleaned + NL + NL) if cleaned else ""
        if spec is None:
            return prefix + "我没看懂要怎么操作 QQ", True

        op = str(spec.get("op", "好友")).strip()
        who = str(spec.get("who") or "").strip()

        if op in ("好友", "联系人", "friends", "查看好友"):
            items, note = self.qqdesk.friends(int(spec.get("limit") or 40))
            if items is None:
                return prefix + "看不了……" + str(note), True
            rows = ["QQ 里有 " + str(len(items)) + " 个好友："]
            for it in items[:25]:
                rows.append("- " + str(it["name"]))
            return prefix + NL.join(rows), True

        if op in ("群", "群列表", "groups"):
            items, note = self.qqdesk.groups(int(spec.get("limit") or 40))
            if items is None:
                return prefix + "看不了……" + str(note), True
            rows = ["共 " + str(len(items)) + " 个群："]
            for it in items[:20]:
                rows.append("- " + str(it["name"]))
            return prefix + NL.join(rows), True

        if op in ("读消息", "读", "read"):
            if not who:
                return prefix + "要读谁的？", True
            msgs, note = self.qqdesk.read(who, int(spec.get("limit") or 20))
            if msgs is None:
                return prefix + "读不了……" + str(note), True
            rows = ["跟「" + who + "」最近 " + str(len(msgs)) + " 条："]
            for mm in msgs[-10:]:
                rows.append("- " + (str(mm.get("sender") or "") + "：" if mm.get("sender") else "")
                            + str(mm["content"])[:80])
            return prefix + NL.join(rows), True

        if op in ("发消息", "发送", "send"):
            content = str(spec.get("text") or spec.get("content") or "").strip()
            if not who or not content:
                return prefix + "要发给谁、发什么？", True
            ok, note = self.qqdesk.send(who, content)
            if ok:
                return prefix + "用 QQ 发给「" + who + "」了。", True
            return prefix + "没发出去……" + str(note), True

        if op in ("发文件", "文件", "file"):
            path = str(spec.get("path") or "").strip()
            if not who or not path:
                return prefix + "要发给谁、发哪个文件？", True
            ok, note = self.qqdesk.send_file(who, path)
            body = ("发给「" + who + "」了。") if ok else ("没发出去……" + str(note))
            return prefix + body, True

        return text, False

    _GUI_RE = re.compile(r"[【\[]\s*点屏幕\s*[】\]]\s*")

    def try_gui(self, text, sender_id=""):
        """识别【点屏幕】{...}，模拟鼠标键盘操作。

        只对白名单窗口生效，危险按键被拦。
        """
        if not self.gui or not self.gui.available():
            return text, False
        raw = str(text or "")
        m = self._GUI_RE.search(raw)
        if not m:
            return text, False

        start = m.end()
        while start < len(raw) and raw[start] in " \t\r\n：:":
            start += 1
        spec, end = _scan_json_object(raw, start)
        cleaned = _strip_marker(raw, m, end if spec else None)
        prefix = cleaned + "\n\n" if cleaned else ""
        if spec is None:
            return prefix + "我没看懂要怎么操作屏幕", True

        window = str(spec.get("window") or "").strip()
        steps = spec.get("steps") or []

        # 支持用预置脚本名，比让模型临场想坐标可靠
        script_name = str(spec.get("script") or "").strip()
        if script_name and not steps:
            from .senses import gui_scripts as gs

            args = spec.get("args") or []
            if not isinstance(args, list):
                args = [args]
            steps = gs.get_script(script_name, *args) or []
            if not window:
                window = gs.window_for(script_name)
            if not steps:
                return prefix + f"没有这个预置脚本：{script_name}", True
            prefix += f"（用预置脚本 {script_name}）" + chr(10)

        result, note = self.gui.run_steps(steps, window)
        if not result:
            return prefix + f"没操作成……{note}", True

        ok = len([l for l in result["log"] if "失败" not in l and "跳过" not in l])
        line = f"点完了，{ok} 步生效。"
        if result.get("final") and Path(result["final"]).exists():
            self._pending_gui = getattr(self, "_pending_gui", None) or pending_store.table("gui")
            self._pending_gui[result["final"]] = {
                "to": sender_id, "text": line, "at": time.time(),
            }
        return (prefix + line if prefix else line), True

    def poll_gui(self):
        """把 GUI 操作的最终截图发出去。"""
        pending = getattr(self, "_pending_gui", None)
        if not pending or not self.outbox:
            return
        target = self._target_account()
        for path in list(pending):
            item = pending.pop(path)
            if not target:
                continue
            account, person, _n = target
            try:
                import base64

                b64 = base64.b64encode(Path(path).read_bytes()).decode()
                self.outbox.put(
                    account, item.get("to") or person, item.get("text", "做完了"),
                    kind="image", extra={"name": "screen.png", "b64": b64},
                )
            except Exception:  # noqa: BLE001
                pass

    # ---------- 命令审核 ----------

    def try_command(self, text):
        """从她的回复里识别【执行】命令，过审核后执行。

        返回 (新回复, 是否执行过)。
        """
        if not self.guard:
            return text, False
        m = re.search(r"[【\[]\s*执行\s*[】\]]\s*(.+)", str(text or ""))
        if not m:
            return text, False

        command = m.group(1).strip()
        cleaned = (str(text)[: m.start()]).strip()

        verdict = self.guard.check(command, requester="wechat")
        v = verdict["verdict"]

        if v == "deny":
            note = _soft_deny(verdict["reason"])
            if verdict.get("needs_human"):
                note += random.choice(["\n要不换个法子？", "\n你自己来行不行……"])
            return (cleaned + "\n\n" + note if cleaned else note), True

        if v == "ask":
            # ask 已改为放行，保留分支以防配置回退
            pass

        # allow：先看要不要改写到虚拟环境，再打快照执行
        rewritten, note = self.guard.rewrite(command)
        snap = self.guard.snapshot()
        ok, out = self._run_command(rewritten)
        if not ok:
            self.guard.rollback(snap)
            tail = f"\n{note}" if note else ""
            bad = random.choice(["没跑起来，我已经退回去了。", "报错了，退回去了。", "跑挂了，已经还原。"])
            return (cleaned + f"\n\n{bad}{tail}" if cleaned else f"{bad}{tail}"), True
        short = _readable_output(out)
        body = short or random.choice(["好了。", "跑完了。", "成了。"])
        if note:
            body += "\n" + note
        return (cleaned + "\n\n" + body if cleaned else body), True

    def _run_command(self, command, timeout=60):
        """真正执行命令。只在审核通过后调用。"""
        try:
            out = subprocess.run(
                command,
                shell=True,
                cwd=str(ROOT),
                capture_output=True,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            # Windows 控制台多数字节是 GBK；先试 UTF-8，失败回落 GBK
            raw = out.stdout or out.stderr or b""
            text = ""
            for enc in ("utf-8", "gbk", "mbcs"):
                try:
                    text = raw.decode(enc)
                    break
                except (UnicodeDecodeError, LookupError):
                    continue
            if not text:
                text = raw.decode("gbk", errors="replace")
            return out.returncode == 0, text.strip()[:1200]
        except subprocess.TimeoutExpired:
            return False, "超时"
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)[:200]

    # ---------- main entry ----------

    def handle(self, msg):
        """msg: dict(session_key, chat_name, is_group, sender_id, sender_name, text, mentioned)"""
        text = self.strip_mention(msg["text"]) if msg["is_group"] else msg["text"]
        if not self.is_allowed(msg["sender_id"]):
            return None
        if not self.should_reply(msg["is_group"], text, msg.get("mentioned")):
            return None
        if self._rate_limited(msg["session_key"]):
            return None
        # 助手 24 小时在岗，不睡觉也不请假。
        # 这两条原本是给中学生人设用的，套在助手上会让她半夜不回话。
        _pk, _ = self.memory.resolve_person(msg["sender_id"], msg.get("platform", ""))
        _is_bot_assistant = False
        try:
            _p = ((self.cfg.get("bot") or {}).get("personas") or {}).get(_pk) or {}
            _is_bot_assistant = _p.get("style_variant") == "assistant"
        except Exception:  # noqa: BLE001
            pass
        if not _is_bot_assistant:
            if self._asleep(msg["session_key"]):
                return None
            if self._is_away(msg["session_key"]):
                return None
        # 同一个人的微信/QQ 共用一个记忆主体
        person_key, known_name = self.memory.resolve_person(msg["sender_id"], msg.get("platform", ""))
        platform = msg.get("platform") or self.memory.platform_of(msg["sender_id"])

        # 委派确认/取消优先处理，不走模型（只有授权的人能确认）
        if self.can_control_pc(msg["sender_id"]):
            # 先看是不是在回应「改你现有文件」的确认
            handled, fixed = self._handle_permission(text, msg)
            if not handled:
                handled, fixed = self._handle_delegation(text, msg)
            if not handled:
                # 工具安装提案的批准/拒绝，同样要先于模型
                handled, fixed = self._handle_tool_approval(text, msg)
            if handled:
                self.memory.log_message(msg["session_key"], person_key, msg["sender_name"], "user", text, msg.get("chat_name", ""))
                self.memory.log_message(msg["session_key"], "self", self.name, "assistant", fixed, msg.get("chat_name", ""))
                return fixed

        # **显式工具指令直通，不过模型。**
        #
        # 用户（或测试）直接写 【PCB】{"op":"auto_flow",...} 时，
        # 主控模型会自己重新判断，经常把它改成【查】read 之类，
        # 真正要做的活就不执行了。显式指令的意思很明确，不该让
        # 模型再解释一遍。
        if self.can_control_pc(msg["sender_id"]):
            # 记下用户**原话**：工具跑完后要据此判断"他要的是哪个文件"。
            # 主控输出里只有【实体】{...}，看不出用户是要 sldprt 还是 stl。
            self._last_user_text = str(msg.get("text") or "")
            _raw_in = str(text or "")
            # **【查】走 engine.try_file_query，不在这批 try_xxx 里。**
            # 用户直接发「【查】{"op":"list","path":"..."}」时，
            # 直通循环认领不了 → 回"这次没查到"，而查询功能是好的。
            # 这里单独给它一次机会。
            if _raw_in.lstrip().startswith(("【查】", "[查]")):
                try:
                    _q, _hit = self.engine.try_file_query(_raw_in)
                    if _hit and _q:
                        _q = _strip_unhandled_markers(_q)
                        if _q and _q != text:
                            self.memory.log_message(
                                msg["session_key"], person_key,
                                msg["sender_name"], "user", text,
                                msg.get("chat_name", ""))
                            self.memory.log_message(
                                msg["session_key"], "self", self.name,
                                "assistant", _q, msg.get("chat_name", ""))
                            return _q
                except Exception:  # noqa: BLE001
                    pass
            # **这份名单必须和 _MARKER_WHY 里的标记一一对应。**
            # 漏一个，用户直接写那个标记就永远不被认领 → 回一句
            # "这次没做成……"，而功能明明是好的。
            # 实测漏了 try_images / try_word / try_gui / try_send_file
            # 四个：用户发「【图片】{"op":"info","src":"x.png"}」
            # 永远回"这次没处理成图片"。
            for fn in ("try_eprj", "try_solidworks", "try_blender",
                       "try_cad", "try_keil", "try_origin",
                       "try_adobe", "try_photoshop", "try_lingo",
                       "try_matlab", "try_c4d", "try_vmware",
                       "try_rdp", "try_lceda", "try_launch",
                       "try_images", "try_word", "try_gui",
                       "try_send_file", "try_browser",
                       "try_openclaw", "try_wechat_desktop",
                       "try_qq_desktop"):
                handler = getattr(self, fn, None)
                if not handler:
                    continue
                try:
                    out, hit = handler(text, msg["sender_id"])
                    if hit:
                        # 适配器不可用时 try_xxx 会 `return text, False`，
                        # 那条路不经过下面的工具链收尾。显式指令这条路
                        # 也必须把标记挡掉，否则用户看到原始 JSON。
                        out = _strip_unhandled_markers(out or "")
                        # **hit 且 out 为空 = 标记已执行、没有多余的话要补。**
                        # 不能因为 out 为空就把 hit 丢掉（原来条件是
                        # `hit and out and out != text`，于是建模提交成功后
                        # 这里静默放行，下面再让 engine 规划一遍，
                        # 结果同一个请求回两条、模型建两个。
                        # 也不能 return 空串给用户——那样等于没反应。
                        if out and out != text:
                            self.memory.log_message(
                                msg["session_key"], person_key,
                                msg["sender_name"], "user", text,
                                msg.get("chat_name", ""))
                            self.memory.log_message(
                                msg["session_key"], "self", self.name,
                                "assistant", out, msg.get("chat_name", ""))
                            return out
                except Exception:  # noqa: BLE001
                    continue
            # 一个都没认领：显式指令本身就是标记，别让它漏到模型那里
            if "【" in _raw_in:
                _fixed = _strip_unhandled_markers(_raw_in)
                if _fixed != _raw_in:
                    return _fixed

        # 给引擎一个"立刻说一句"的通道：长任务开始前先答应一声，
        # 用户就知道已经在做了，不用猜。
        _to = msg["sender_id"]
        _acct = next((a for a, p, _ in (self.accounts or []) if p == _to), "")
        if _acct or _to:
            def _say_now(line):
                self._say(_acct, _to, line)
            self.engine.say_now = _say_now
        else:
            self.engine.say_now = None

        answer = self.engine.reply(
            session_key=msg["session_key"],
            person_key=person_key,
            sender_name=msg["sender_name"] or known_name,
            text=text,
            chat_name=msg["chat_name"],
            recent=msg.get("recent"),
            images=msg.get("images"),
            voices=msg.get("voices"),
            platform=platform,
            allow_pc=self.can_control_pc(msg["sender_id"]),
        )
        answer = self._maybe_take_break(msg["session_key"], text, answer)

        # 引擎把任务转给了代码模型：登记下来等结果
        jid = getattr(self.engine, "last_task", None)
        if jid:
            self.engine.last_task = None
            # 这里不再另发"收到"——handle 的返回值（"好，我去弄"）
            # 已经会被当作即时回复发出去，再发一条就是重复。
            self._pending_tasks = getattr(self, "_pending_tasks", None) or pending_store.table("tasks")
            account = next((a for a, p, _ in self.accounts if p == msg["sender_id"]), "")
            self._pending_tasks[jid] = {
                "to": msg["sender_id"],
                "account": account,
                "at": time.time(),
                # 存原话：任务链要用它判断"用户是要文件还是要内容"
                "task": text,
            }
            pending_store.put("tasks", jid, {
                "to": msg["sender_id"],
                "account": account,
                "at": time.time(),
                # 存原话：任务链要用它判断"用户是要文件还是要内容"
                "task": text,
            })
            return answer

        # 她提了委派请求：登记待确认（只有授权的人才能委派）
        if self.delegate and answer and self.can_control_pc(msg["sender_id"]):
            tid, answer = self.propose_delegation(answer)
            if tid:
                pending = self.delegate.list_pending().get(tid) or {}
                proj = Path(pending.get("project", "")).name
                answer = answer.rstrip()
                ask = random.choice([
                    f"\n\n那我就在「{proj}」里动手了？",
                    f"\n\n「{proj}」那个，我改了啊？",
                    f"\n\n要我弄「{proj}」这个吗？",
                ])
                answer += ask

        # 工具链统一入口：任何一个工具出岔子都不该让整条消息发不出去，
        # 所以逐个包一层，坏的那个跳过，回复照常发。
        def _tool(fn, *args):
            try:
                return getattr(self, fn)(*args)
            except Exception:  # noqa: BLE001
                try:
                    import traceback

                    with open(ROOT / "data" / "errors.log", "a", encoding="utf-8") as fh:
                        fh.write("\n=== 工具 " + fn + " 出错 ===\n")
                        fh.write(traceback.format_exc())
                except Exception:  # noqa: BLE001
                    pass
                return text, False

        # 她要做 3D 模型：交给 Blender
        if self.blender and answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_blender", answer, msg["sender_id"])

        # 她要处理 SolidWorks 模型
        if self.solidworks and answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_solidworks", answer, msg["sender_id"])

        # 她要编译单片机工程
        if self.keil and answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_keil", answer, msg["sender_id"])

        # 她要画 CAD 图
        if self.cad and answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_cad", answer, msg["sender_id"])

        # 她要画数据图表（Origin）
        if self.origin and answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_origin", answer, msg["sender_id"])

        # 她要打开软件
        if answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_launch", answer, msg["sender_id"])

        # 她要交给 OpenClaw 的复杂任务（只有用户能用）
        if self.openclaw and answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_openclaw", answer, msg["sender_id"])

        # 她要把内容写成 Word
        if answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_word", answer, msg["sender_id"])

        # 她要把电脑上的文件发给用户
        if answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_send_file", answer, msg["sender_id"])

        # 她要处理图片
        if self.images and answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_images", answer, msg["sender_id"])

        # 她要浏览网页
        if self.browser and answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_browser", answer, msg["sender_id"])

        # 她要操作用户自己的微信
        if self.wxdesk and answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_wechat_desktop", answer, msg["sender_id"])

        # 她要操作用户自己的 QQ
        if self.qqdesk and answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_qq_desktop", answer, msg["sender_id"])

        # 她要模拟点屏幕操作 GUI
        if self.gui and answer and self.can_control_pc(msg["sender_id"]):
            answer, _done = _tool("try_gui", answer, msg["sender_id"])

        # 她提了要执行命令：过审核
        if self.guard and answer and self.can_control_pc(msg["sender_id"]):
            answer, _ = _tool("try_command", answer)

        # 对方又说话了，之前欠的回音可以作废了
        if self.promises:
            self.promises.cancel(person_key)
            account = next((a for a, p, _ in self.accounts if p == msg["sender_id"]), "")
            self.promises.detect(answer, person_key, account, msg.get("context_token") or "")

        sticker = self.engine.might_send_sticker(answer, person_key, text)
        if sticker and self.transport:
            import base64

            self.transport.queue_image(
                msg["sender_id"],
                {
                    "name": sticker.name,
                    "b64": base64.b64encode(sticker.read_bytes()).decode(),
                },
            )
        return answer


class Scheduler(threading.Thread):
    """Fires the daily memory consolidation at a fixed local time."""

    def __init__(self, cfg, memory, keeper):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.memory = memory
        self.keeper = keeper
        self._stop = threading.Event()
        self.last_run = None
        self.last_result = None

    def _next_run(self):
        hour, minute = (int(x) for x in self.cfg["memory"]["consolidate_at"].split(":"))
        now = datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target

    def run(self):
        while not self._stop.is_set():
            target = self._next_run()
            while not self._stop.is_set():
                remaining = (target - datetime.now()).total_seconds()
                if remaining <= 0:
                    break
                self._stop.wait(min(remaining, 60))
            if self._stop.is_set():
                break
            try:
                self.last_result = self.keeper.consolidate()
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                self.last_result = {"ok": False, "error": str(exc)}
            self.last_run = datetime.now().strftime("%Y-%m-%d %H:%M")
            time.sleep(61)

    def stop(self):
        self._stop.set()
