import json
import os
import random
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .config import DATA_DIR, atomic_write
from .engine import _clean_reply
from . import clock

# outbox 保留条数。图片是 base64 内嵌的，单条能有几十 KB。
#
# 这是**软上限**：满了优先丢已经发出去的（Node 端发成功会记进 seen），
# 未送达的一条都不丢——token 过期时消息会积压，用硬上限会把还没发出去的
# 汇报直接挤掉，用户永远收不到。真到了硬上限才按最老的丢。
_OUTBOX_KEEP = 200
_OUTBOX_HARD_LIMIT = 2000


def _leaked_prompt(text):
    """模型偶尔会把要求复述出来，这种不能发。"""
    markers = ("我们需要", "需求：", "要求：", "只输出", "prompt", "用户要求", "任务：")
    return any(m in text for m in markers) or len(text) > 160


class MoodTicker(threading.Thread):
    """Moves her mood a small step every few minutes; never jumps."""

    def __init__(self, mood, interval_minutes=15):
        super().__init__(daemon=True)
        self.mood = mood
        self.interval = max(1, interval_minutes) * 60
        self._stop = threading.Event()

    def run(self):
        while not self._stop.is_set():
            self._stop.wait(self.interval)
            if self._stop.is_set():
                break
            try:
                self.mood.tick(minutes=self.interval / 60)
            except Exception:  # noqa: BLE001 - mood must never take the service down
                pass

    def stop(self):
        self._stop.set()


# 这些异常是"自己会好"的：网关没起来、网络抖动、超时。
# 发给用户没有任何意义——他既不能修，也不需要知道。
_TRANSIENT_ERRORS = (
    "ConnectionRefusedError",
    "ConnectionResetError",
    "ConnectionAbortedError",
    "RemoteDisconnected",
    "TimeoutError",
    "URLError",
    "10061",          # WinError 目标计算机积极拒绝
    "10053",          # WinError 主机中止连接
    "10054",          # WinError 远程主机强迫关闭
)


def _brief_error(block):
    """把一段 traceback 压成一句用户能看懂的话。

    不暴露文件路径、行号和内部函数名——那些对用户毫无意义。
    """
    s = str(block or "")

    if any(k in s for k in _TRANSIENT_ERRORS):
        return "模型网关刚才连不上，已经自己恢复了，不用管。"

    # traceback 最后一行通常是 "SomeError: message"
    last = ""
    for ln in reversed(s.splitlines()):
        if ln.strip() and not ln.startswith(" "):
            last = ln.strip()
            break

    low = last.lower()
    if "llmerror" in low:
        body = last.split("LLMError:", 1)[-1].strip()
        return f"模型接口报错（{body[:80]}），我这边会重试。"
    if "solidworks" in low:
        return "SolidWorks 那边出错了，文件可能没生成成功。"
    if "permission" in low or "拒绝访问" in low:
        return "有个文件没权限访问，我换个方式再试。"
    if "timeout" in low or "超时" in low:
        return "刚才那个操作超时了，我稍后重试。"

    name = last.split(":", 1)[0] if ":" in last else last
    return f"{name[:60]}，已经记到日志里了。"


class Outbox:
    """Queue of messages the bot wants to push on its own.

    Node polls GET /outbox and sends anything for its own account that it has
    not seen yet, so one queue serves every WeChat identity.

    性能：这个文件会涨到几百 KB（每条消息带图片 base64），原来每次 put
    都要「读全文件 + 解析 + 重写」，锁内做三次磁盘 IO。现在内存里留一份，
    只有内容真的变了才落盘，而且落盘走 tmp+replace 原子写，
    轮询的 Node 端不会读到写了一半的 JSON。
    """

    def __init__(self, path=None):
        self.path = path or (DATA_DIR / "outbox.json")
        self.lock = threading.Lock()
        self._cache = None
        # 缓存要跟着文件走：写队列的可能不是本进程。
        # 实测踩过的坑：serve 12:40 起来读了个空队列，12:52 另一个进程
        # 往同一个 outbox.json 写消息，serve 的内存缓存永不失效，
        # /outbox 一直回空列表，通道轮询正常却永远拿不到东西。
        self._mtime = None

    def _load(self):
        # 文件没变就用内存里的，变了（或消失）就重读，
        # 否则跨进程写入永远看不见。
        try:
            mtime = self.path.stat().st_mtime_ns
        except OSError:
            mtime = None
        if self._cache is not None and mtime == self._mtime:
            return self._cache
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {"items": []}
        except (OSError, ValueError):
            data = {"items": []}
        data.setdefault("items", [])
        self._cache = data
        self._mtime = mtime
        return data

    def _flush(self):
        """原子落盘：先写 tmp 再 replace。调用方必须持锁。"""
        data = self._cache if self._cache is not None else {"items": []}
        try:
            atomic_write(
                self.path, json.dumps(data, ensure_ascii=False, indent=1)
            )
            # 自己刚写的，记下新 mtime，下轮 _load 不用重读。
            self._mtime = self.path.stat().st_mtime_ns
        except OSError:
            pass

    def put(self, account, to, text, context_token="", kind="text", extra=None):
        item = {
            "id": uuid.uuid4().hex,
            "kind": kind,
            "account": account,
            "to": to,
            "text": text,
            "contextToken": context_token,
            "created": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        if extra:
            item.update(extra)
        with self.lock:
            data = self._load()
            items = data["items"]
            items.append(item)

            # 软上限：超过保留条数时，按时间淘汰最老的。
            # Node 端发成功会记进自己的 seen 集合，所以这里淘汰只是清历史；
            # 真正的送达状态不由这边判断——宁可在文件里多留，也不能丢掉
            # 还没发出去的（token 过期时积压是常态，硬删等于静默丢消息）。
            if len(items) > _OUTBOX_KEEP:
                # 先砍掉超过 2 小时的：Node 端本来也会放弃它们，
                # 留着只是占地方，不会造成消息丢失。
                cutoff = time.time() - 2 * 3600
                fresh = []
                for it in items:
                    try:
                        born = datetime.strptime(
                            str(it.get("created") or ""), "%Y-%m-%d %H:%M"
                        ).timestamp()
                    except (TypeError, ValueError):
                        fresh.append(it)
                        continue
                    if born >= cutoff:
                        fresh.append(it)
                items = fresh if fresh else items

            # 硬上限兜底：真堆到这么多，说明积压已久，只能丢最老的
            if len(items) > _OUTBOX_HARD_LIMIT:
                items = items[-_OUTBOX_HARD_LIMIT:]

            data["items"] = items
            self._flush()
        return item

    def items(self, limit=None):
        """取待发消息。

        默认给最近 40 条（一次轮询的量）。积压时要把窗口调大，
        否则最老的那批永远排不进窗口——它们在文件里躺着，
        但 Node 每轮只看到最后 40 条，前面的一辈子轮不到。
        """
        with self.lock:
            all_items = self._load().get("items", [])
            n = 40 if limit is None else max(1, int(limit))
            return list(all_items[-n:])

    def ack(self, ids):
        """通道确认已送达，从队列里删掉。

        为什么需要：通道自己维护了一个 seen 集合做去重，但服务端的
        队列从不收缩——发过的消息一直堆在 outbox.json 里，涨到上限
        还会把真正没发的挤掉。让通道回执，这里才能真正清掉。
        """
        if not ids:
            return 0
        drop = {str(i) for i in ids if i}
        with self.lock:
            data = self._load()
            items = data.get("items", [])
            keep = [it for it in items if str(it.get("id")) not in drop]
            removed = len(items) - len(keep)
            if removed:
                data["items"] = keep
                self._flush()
            return removed


class ProactiveScheduler(threading.Thread):
    """Every so often, pick someone worth messaging and draft one.

    It is a timer, not a running model: the LLM is only called when a message
    is actually due, so idle time costs nothing.
    """

    def __init__(self, cfg, engine, memory, outbox, accounts, promises=None):
        super().__init__(daemon=True)
        self.cfg = cfg["bot"].get("proactive") or {}
        self.engine = engine
        self.memory = memory
        self.outbox = outbox
        self.accounts = accounts  # [(account_id, person_id, name)]
        self.promises = promises
        self._stop = threading.Event()
        self.last = None
        self.sent_today = 0
        self.night_sent = 0
        self.sent_per_person = {}   # 每个人今天发了几条，各自算上限
        self._day = datetime.now().date()
        # 实时告警：记录已经报过的异常，避免同一个错反复刷屏。
        # key 是异常内容的前 120 字，value 是报过的时间戳。
        self._alerted = {}
        self._alert_lock = threading.Lock()

    def _is_muted(self, person_id):
        """用户说"别吵我"之后，主动消息停一会儿。

        "离开"状态记在 router 上（_away_until），不在 engine，
        之前从 engine 找永远拿不到，等于这个开关从来没生效。
        """
        eng = self.engine
        away = (getattr(eng, "away_until", None)
                or getattr(eng, "router_away_until", None)
                or {})
        try:
            if float(away.get(person_id) or 0) > time.time():
                return True
        except (TypeError, ValueError):
            pass
        # 也看 router 上按 session_key 记的那份
        try:
            for k, v in (away.items() if away else []):
                if str(k).endswith(str(person_id)) and float(v or 0) > time.time():
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    # ---------- timing ----------

    def _person_key(self, person_id):
        """微信 ID → 人物键（father/mother）。

        配置里的 personas / proactive 都用人物键做 key，
        而 accounts 里存的是微信 ID。直接用 ID 去查 policies 永远查不到，
        会退回落进全局策略——之前 Pearl 的 work_only 一直没生效、
        按妈妈的闲聊策略跑，就是这个原因。
        """
        try:
            key, _ = self.memory.resolve_person(person_id)
            return key
        except Exception:  # noqa: BLE001
            return person_id

    def _policy(self, person_id):
        """这个人的主动消息策略。没单独配就用全局那套。"""
        getter = getattr(self.engine, "proactive_for", None)
        if getter:
            try:
                return getter(self._person_key(person_id))
            except Exception:  # noqa: BLE001
                pass
        return self.cfg

    def _in_night(self, now, cfg=None):
        cfg = cfg or self.cfg
        start = cfg.get("night_start", "23:40")
        end = cfg.get("night_end", "07:30")
        sh, sm = (int(x) for x in start.split(":"))
        eh, em = (int(x) for x in end.split(":"))
        t = now.hour * 60 + now.minute
        a = sh * 60 + sm
        b = eh * 60 + em
        return (t >= a or t < b) if a > b else (a <= t < b)

    def _work_signal(self):
        """有没有值得主动汇报的事。没有就返回空，绝不为了说话而说话。

        看三样：服务最近的非预期异常、失败的定时任务、等着拍板的权限请求。
        """
        notes = []
        # 1) 服务自己记的异常
        try:
            from .config import DATA_DIR

            p = DATA_DIR / "errors.log"
            if p.exists():
                age = time.time() - p.stat().st_mtime
                if age < 900:  # 15 分钟内的新异常
                    tail = p.read_text(encoding="utf-8", errors="replace")[-1200:]
                    last = [ln for ln in tail.splitlines() if ln.strip()][-3:]
                    if last:
                        notes.append("最近有报错：" + " / ".join(last)[:300])
        except Exception:  # noqa: BLE001
            pass

        # 2) 等着确认的操作（权限队列）
        try:
            d = getattr(self.engine, "perm_pending", None)
            if d:
                notes.append(f"有 {len(d)} 个操作等你确认")
        except Exception:  # noqa: BLE001
            pass

        return "；".join(notes)

    def _next_delay(self):
        lo, hi = self.cfg.get("idle_minutes", [90, 240])
        return random.randint(int(lo) * 60, int(hi) * 60)

    # ---------- 实时告警 ----------

    def _new_errors(self):
        """读 errors.log，返回还没报过的新异常。

        原来的做法是等随机延迟到了才检查一次（间隔 90~240 分钟），
        真正出问题时用户可能要等两小时才知道。这里改成随时可查，
        外层线程每 60 秒看一次。
        """
        try:
            from .config import DATA_DIR

            p = DATA_DIR / "errors.log"
            if not p.exists():
                return []
            age = time.time() - p.stat().st_mtime
            if age > 900:      # 15 分钟前的旧异常不追报
                return []
            tail = p.read_text(encoding="utf-8", errors="replace")[-3000:]
            # 每个异常块以 "=== ... ===" 开头，取最后几块
            blocks = [b.strip() for b in tail.split("===") if b.strip()]
            return blocks[-3:]
        except Exception:  # noqa: BLE001
            return []

    def _unreported(self):
        """过滤掉已经报过的异常。"""
        out = []
        now = time.time()
        with self._alert_lock:
            # 超过 6 小时的旧记录清掉，避免无限增长
            for k in list(self._alerted):
                if now - self._alerted[k] > 6 * 3600:
                    self._alerted.pop(k, None)
            for block in self._new_errors():
                key = block[:120]
                if key in self._alerted:
                    continue
                out.append((key, block))
        return out

    def check_alerts(self):
        """有没报过的新异常就立刻发。返回发出去的条数。

        和普通主动消息的区别：不等随机延迟、不看每日上限，
        因为报错是"必须让人知道"的事，不是闲聊。
        但仍然守两条：夜里不吵、用户说过"别吵我"就不发。
        """
        items = self._unreported()
        if not items:
            return 0

        now = datetime.now()
        sent = 0
        for key, block in items:
            for _, pid, name in self.accounts:
                pol = self._policy(pid)
                if not pol.get("enabled", True):
                    continue
                if pol.get("mode") != "work_only":
                    continue        # 只有工作助手才做告警
                if self._is_muted(pid):
                    continue
                if self._in_night(now, pol):
                    continue        # 夜里照常不打扰

                # **只发一句人话，绝不把 traceback 发到微信。**
                # 之前直接把前 6 行异常原文发过去，用户收到的是一屏
                # File "C:\...\client.py", line 1025, in send —— 看不懂
                # 也帮不上，纯属噪音。
                # 网络抖动/网关重启这类错误会自己好，**根本不发**。
                # 用户看到"出问题了"只会紧张，实际什么也不用他做。
                if any(k in block for k in _TRANSIENT_ERRORS):
                    with self._alert_lock:
                        self._alerted[key] = time.time()
                    continue
                text = f"出问题了：{_brief_error(block)}"

                account = next((a for a, p, _ in self.accounts if p == pid), "")
                try:
                    self.outbox.put(account, pid, text)
                except Exception:  # noqa: BLE001
                    continue

                with self._alert_lock:
                    self._alerted[key] = time.time()
                self.last = {"at": now.strftime("%H:%M"), "to": name,
                             "text": text[:80], "alert": True}
                sent += 1
                break
        return sent

    def _retry_delay(self):
        """这次没发出去（都在聊天/夜里/超量），过一会儿再看，不用等满一轮。"""
        return random.randint(8 * 60, 20 * 60)

    def _recent_chat_minutes(self, person_key):
        # session_key 用人物键拼，不是微信 ID——recent_raw 按 session 存
        key = self._person_key(person_key)
        rows = self.memory.recent_raw(f"ilink:{key}", hours=3)
        if not rows:
            return 10**6
        try:
            last = datetime.strptime(rows[-1]["ts"], "%Y-%m-%d %H:%M")
        except (KeyError, ValueError):
            return 10**6
        return (datetime.now() - last).total_seconds() / 60

    # ---------- drafting ----------

    def _draft(self, person_id, name):
        recall = self.memory.recall(person_id, f"ilink:{person_id}")
        now_line = clock.prompt_line()
        mood_line = f"{self.engine.mood.describe()}" if self.engine.mood else ""
        who = self.engine.persona_for(self._person_key(person_id)) if hasattr(
            self.engine, "persona_for") else {
            "name": self.engine.name, "profile": self.engine.profile, "persona": ""}
        policy = self._policy(person_id)

        if policy.get("mode") == "work_only":
            # 工作助手：只有真的有情况才开口，不闲聊
            signal = self._work_signal()
            if not signal:
                return ""
            prompt = f"""{now_line}

你是「{who['name']}」，{who['profile']}。现在有情况需要向用户汇报。

{signal}

{recall}

要求：
- 先说结论：出了什么事、影响什么，一句话讲清。
- 再说需要用户做什么：要拍板的给选项，要修的给位置。
- 平铺直叙，不寒暄、不问"在吗"、不卖萌。
- 不加 emoji，不用感叹号堆情绪。

只输出要发的那句话，不超过 200 字。"""
            sys_line = (
                f"你是{who['name']}，{who['profile']}，正在用微信汇报工作。"
                "直接说事，不要解释、不要复述要求、不要输出思考过程。"
            )
        else:
            life = ""
            if self.engine.life:
                today_event = self.engine.life.pick_today()
                if today_event:
                    life = f"你今天刚发生的事：{today_event}"
            threads = self.memory.open_threads(person_id, limit=2)
            thread_line = ""
            if threads:
                thread_line = "；".join(
                    f"{t.get('topic')}（可以问：{t.get('ask')}）"
                    for t in threads if t.get("topic")
                )
            prompt = f"""{now_line}

你是「{who['name']}」，{who['profile']}。{mood_line}你想主动找{name}说句话。

{life}
{thread_line}

{recall}

要求：
- 像真人随手发微信，一两句话，30字以内。
- 优先聊你自己刚发生的事，或者问一句上面提到的没聊完的事。
- 结合现在的时段/季节/节日说点应景的，但别刻意点出日期。
- 不要每次都问"在干嘛"，不要客套，不要提AI。
- 不要编造没发生的事。

只输出要发的那句话。"""
            sys_line = (
                f"你是{who['name']}，{who['profile']}，正在用微信。"
                "直接说一句要发的话，不要解释、不要复述要求、不要输出思考过程。"
            )

        messages = [
            {"role": "system", "content": sys_line},
            {"role": "user", "content": prompt},
        ]
        text = ""
        for budget in (1200, 2400):
            result = self.engine.llm.chat(messages, temperature=1.0, max_tokens=budget)
            text = _clean_reply(result["text"], "")
            if text and not _leaked_prompt(text):
                break
            text = ""
        return text[:200] if policy.get("mode") == "work_only" else text[:120]

    # ---------- loop ----------

    def _who_was_i_supposed_to_ask(self, promise_text, asker_person):
        """承诺里说"去问妈妈/爸爸"时，返回被问的那个人的 (平台ID, 名字)。"""
        text = str(promise_text or "")
        # 家庭称呼 -> 统一身份
        mapping = {"妈妈": "mother", "妈": "mother", "爸爸": "father", "爸": "father"}
        for word, key in mapping.items():
            if word not in text:
                continue
            entry = (self.memory.bot_cfg.get("identities") or {}).get(key) or {}
            target = entry.get("wechat") or ""
            if not target or target == asker_person:
                continue
            name = entry.get("name") or word
            return target, name
        return None

    def _fulfill_promises(self):
        """到点了就把之前答应的事做个了结，别让对方等。

        关键是：如果这个承诺是"去问/去说某人"，必须把它替对方说完之后
        对方真实的回话读出来，不能凭空编。
        """
        if not self.promises:
            return 0
        done = 0
        for item in self.promises.due_now():
            person = item.get("person", "")
            account = item.get("account", "")
            name = next((n for _, p, n in self.accounts if p == person), "")
            if not account or not person:
                continue

            promise_text = item.get("promise", "")
            other = self._who_was_i_supposed_to_ask(promise_text, person)
            evidence = ""
            if other:
                other_key, other_name = other
                rows = self.memory.recent_raw(f"ilink:{other_key}", hours=6)
                said = [str(r.get("text", "")).strip() for r in rows if r.get("role") == "user"]
                said = [s for s in said if s][-3:]
                if said:
                    evidence = (
                        f"{other_name} 最近确实说过：\n"
                        + "\n".join(f"- 「{s[:60]}」" for s in said)
                        + "\n你就按这些真实内容回话，不要自己编。"
                    )
                else:
                    evidence = (
                        f"但{other_name}这段时间没有回过话。\n"
                        f"那就照实说没等到，不要编造 TA 说过什么。"
                    )

            prompt = (
                f"你之前答应对方要回话，原话是：「{promise_text}」。\n"
                f"{evidence}\n"
                f"现在主动补一句，把这件事圆上。\n"
                f"要求：\n"
                f"- 一两句话，30 字以内，像真人随口一提。\n"
                f"- 如果上面有真实内容，要说清楚是谁说的，别只说半句让人摸不着头脑。\n"
                f"- 不要解释为什么没及时说。\n"
                f"只输出要发的那句话。"
            )
            try:
                pw = (self.engine.persona_for(self._person_key(person))
                      if hasattr(self.engine, "persona_for") else None)
                sys_name = pw["name"] if pw else self.engine.name
                sys_prof = pw["profile"] if pw else self.engine.profile
                r = self.engine.llm.chat(
                    [
                        {"role": "system", "content": f"你是{sys_name}，{sys_prof}。"},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=1.0,
                    max_tokens=1200,
                )
                text = _clean_reply(r["text"], "")
            except Exception:  # noqa: BLE001
                continue
            if not text:
                continue
            self.outbox.put(account, person, text, item.get("contextToken") or "")
            done += 1
            self.last = {"at": datetime.now().strftime("%H:%M"), "to": name, "text": text, "promise": True}
        return done

    def run(self):
        delay = self._next_delay()
        while not self._stop.is_set():
            self._stop.wait(min(delay, 60))
            if self._stop.is_set():
                break
            delay -= min(delay, 60)

            # 承诺到点优先处理，不占用正常主动消息的节奏
            fulfilled = self._fulfill_promises()

            # 实时告警：每一轮（最多 60 秒）都检查一次是否有新异常。
            # 出错这件事不能等随机延迟——真出问题时用户可能两小时后才知道。
            try:
                self.check_alerts()
            except Exception:  # noqa: BLE001 - 告警失败不能拖垮调度线程
                pass

            if delay > 0:
                continue

            now = datetime.now()
            if now.date() != self._day:
                self._day = now.date()
                self.sent_today = 0
                self.sent_per_person = {}

            # 按人算：每个人有自己的空闲阈值、夜间策略和每日上限
            candidates = []
            for _, pid, name in self.accounts:
                pol = self._policy(pid)
                if not pol.get("enabled", True):
                    continue
                muted = self._is_muted(pid)
                if muted:
                    # 用户说了"别吵我"，就别主动找他
                    continue
                night = self._in_night(now, pol)
                sent_today = (self.sent_per_person.get(pid) or {}).get("day") == now.date()
                sent_today = ((self.sent_per_person.get(pid) or {}).get("n") or 0
                              if sent_today else 0)

                if night:
                    if float(pol.get("night_probability", 0)) <= 0:
                        continue
                    if random.random() > float(pol.get("night_probability", 0)):
                        continue
                    if (self.sent_per_person.get(pid) or {}).get("night", 0) >= int(
                            pol.get("night_daily_cap", 1)):
                        continue
                elif sent_today >= int(pol.get("daily_cap", 5)):
                    continue

                lo, _hi = pol.get("idle_minutes", [45, 120]) or [45, 120]
                # 工作助手不看空闲时长，只看有没有事；闲聊型才等 lo 分钟
                need_idle = int(lo) if pol.get("mode") != "work_only" else 0
                if self._recent_chat_minutes(pid) < max(need_idle, 45 if pol.get("mode") != "work_only" else 0):
                    if pol.get("mode") != "work_only":
                        continue
                candidates.append((pid, name, pol, night))

            if not candidates:
                delay = self._retry_delay()
                continue
            person_id, name, pol, night = random.choice(candidates)
            account = next((a for a, p, _ in self.accounts if p == person_id), "")
            # 真正要发的时候才重置长间隔
            delay = self._next_delay()
            try:
                text = self._draft(person_id, name)
            except Exception as exc:  # noqa: BLE001 - keep the timer alive
                self.last = {"at": now.strftime("%H:%M"), "error": str(exc)}
                continue
            if not text:
                continue
            self.outbox.put(account, person_id, text)
            slot = self.sent_per_person.setdefault(
                person_id, {"day": now.date(), "n": 0, "night": 0})
            if slot.get("day") != now.date():
                slot.update(day=now.date(), n=0, night=0)
            slot["n"] += 1
            if night:
                slot["night"] += 1
            self.sent_today += 1
            self.last = {"at": now.strftime("%H:%M"), "to": name, "text": text, "night": night}

    def stop(self):
        self._stop.set()


class EpisodeKeeper(threading.Thread):
    """Compresses chats older than the raw window into short summaries.

    Runs on a fixed cadence and only touches rows that have aged out, so the
    raw transcript stays small while nothing is lost.
    """

    def __init__(self, cfg, engine, memory, accounts):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.engine = engine
        self.memory = memory
        self.accounts = accounts
        self.last_pressure = 0.0
        self.interval = int(cfg["memory"].get("episode_cadence_minutes", 45)) * 60
        self.window_hours = float(cfg["memory"].get("recent_hours", 4))
        self.state_path = DATA_DIR / "memory" / "episode_state.json"
        self._stop = threading.Event()
        self.last = None

    def _load_state(self):
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_state(self, state):
        atomic_write(
            self.state_path, json.dumps(state, ensure_ascii=False, indent=1)
        )

    def _aged_rows(self, session_key, since):
        cutoff = datetime.now() - timedelta(hours=self.window_hours)
        safe_key = session_key
        rows = []
        for path in sorted((DATA_DIR / "logs").glob("raw-*.jsonl")):
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if row.get("session") != safe_key:
                        continue
                    try:
                        ts = datetime.strptime(row["ts"], "%Y-%m-%d %H:%M")
                    except (KeyError, ValueError):
                        continue
                    if ts >= cutoff:
                        continue
                    if since and row["ts"] <= since:
                        continue
                    rows.append(row)
        return rows

    def run(self):
        """压力驱动（参考 MemGPT）：按累积的原始消息量决定何时压缩，
        而不是固定按时间跑。消息少的时候不打扰模型，消息多的时候尽快压。
        """
        while not self._stop.is_set():
            for _, person_id, name in self.accounts:
                self.memory.person(person_id, name)
            self._stop.wait(60)
            if self._stop.is_set():
                break
            try:
                pressure = self._pressure()
            except Exception:  # noqa: BLE001
                pressure = 0
            if pressure >= 0.7:
                self.cycle()
                self.last_pressure = round(pressure, 2)
            elif datetime.now().minute % max(1, self.interval // 60) == 0:
                # 低压力时按原来的慢节奏兜底，避免一直不整理
                self.cycle()

    def _pressure(self):
        """估算待压缩消息占了多少：和 soft_limit 比。"""
        soft = int(self.cfg["memory"].get("episode_pressure_limit", 200))
        pending = 0
        for _, person_id, _name in self.accounts:
            session_key = f"ilink:{person_id}"
            since = self._load_state().get(session_key, "")
            pending += len([r for r in self._aged_rows(session_key, since)])
        return min(1.0, pending / max(1, soft))

    def cycle(self):
        state = self._load_state()
        done = 0
        for _, person_id, name in self.accounts:
            # 先确保这个人的记忆条目存在，哪怕还没聊过
            self.memory.person(person_id, name)
            session_key = f"ilink:{person_id}"
            since = state.get(session_key, "")
            rows = self._aged_rows(session_key, since)
            if len(rows) < 4:
                continue
            try:
                ep = self.engine.summarize_episode(person_id, rows)
            except Exception as exc:  # noqa: BLE001
                self.last = {"at": datetime.now().strftime("%H:%M"), "error": str(exc)}
                continue
            if not ep.get("summary"):
                continue
            # 这段对话聊的是哪个项目：从原文里认，认不出算通用记忆
            try:
                from . import project_scope

                blob = " ".join(str(r.get("text", "")) for r in rows[:40])
                proj = project_scope.detect(blob)
            except Exception:  # noqa: BLE001
                proj = ""
            self.memory.add_episode(
                person_id,
                ep["from"],
                ep["to"],
                ep["summary"],
                ep["feeling"],
                ep.get("threads"),
                importance=float(ep.get("importance", 0.5)),
                project=proj,
            )
            # 事实（稳定）和关系（会变）分开存
            if ep.get("facts"):
                self.memory.apply_facts(person_id, ep["facts"], project=proj)
            if ep.get("relations"):
                self.memory.apply_relations(person_id, ep["relations"])
            state[session_key] = ep["to"]
            done += 1
        if done:
            self._save_state(state)
            self.last = {"at": datetime.now().strftime("%H:%M"), "episodes": done}
        return done

    def stop(self):
        self._stop.set()
