"""Her day: a few small things that happened to her, so proactive messages have
something concrete to say instead of "想到你了".
"""

import json
import random
import threading
from datetime import datetime, timedelta

from .config import DATA_DIR, atomic_write
from . import clock

DAY_PROMPT = """你在给一个中学女生（{name}）编排今天的日常，用来让她之后聊微信时有真实的生活可讲。

今天是 {date}，{weekday}，{season}{festival}。
现在的作息：{school_line}

写 20 件今天发生在她身上的小事，按发生时间从早到晚排列。输出严格 JSON：
{{"events": [{{"time": "07:20", "what": "…"}}, …], "mood_note": "今天整体的感觉，20字内"}}

要求：
- 每件 15~35 字，具体、琐碎、有画面感，像真的过了一天。
- **时间要合理**：早上 6-8 点起床通勤，8-12 点上课，12-13 点吃饭，13-17 点下午课或活动，
  17-19 点放学晚饭，19-22 点作业，22 点后洗漱准备睡。放假时时间可以松散些。
- **内容不要重复**：20 件要覆盖不同方面——学习、吃的、同学、路上见闻、家里的事、手机看到的、
  身体感受、情绪起伏。同一类事最多出现两次。
- **要有起伏**：大部分平淡，穿插一两件小开心和一两件小烦心，不要全甜也不要全丧。
- 必须是中学生会做的事和会操心的东西。
- 不要提到 AI、机器人、模型、用户、客户。
- 不要写重大事件（生病住院、事故、恋爱告白、家庭变故）。
- 只输出 JSON。"""


def _dedupe(events):
    """去掉内容太像的重复项，保留时间有序。"""
    out = []
    seen = []
    for ev in events:
        what = ev.get("what", "")
        key = what[:8]
        # 前 8 个字相同、或与已有项重合度高，就算重复
        if key in seen:
            continue
        if any(key in s or s in key for s in seen if len(s) >= 4):
            continue
        seen.append(key)
        out.append(ev)
    return out


class LifeLog:
    def __init__(self, cfg, llm, name, profile):
        self.cfg = cfg
        self.llm = llm
        self.name = name
        self.profile = profile
        self.path = DATA_DIR / "life" / "days.json"
        self.lock = threading.RLock()
        self._used = []

    # ---------- storage ----------

    def _load(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self, data):
        atomic_write(
            self.path, json.dumps(data, ensure_ascii=False, indent=1)
        )

    # ---------- generation ----------

    def for_today(self, force=False):
        today = datetime.now().strftime("%Y-%m-%d")
        with self.lock:
            data = self._load()
            if not force and today in data and data[today].get("events"):
                return data[today]
        entry = self._generate(today)
        with self.lock:
            data = self._load()
            data[today] = entry
            # 只留最近 14 天
            keep = sorted(data)[-14:]
            self._save({k: data[k] for k in keep})
        return entry

    def _generate(self, today):
        info = clock.describe()
        festival = f"，今天是{('、'.join(info['festivals']))}" if info["festivals"] else ""
        school_line = "在上学，平时有课和作业" if info["school"] else "在放假，时间比较自由"
        prompt = DAY_PROMPT.format(
            name=self.name,
            date=today,
            weekday=info["weekday"],
            season=info["season"],
            festival=festival,
            school_line=school_line,
        )
        events, note = [], ""
        for budget in (2400, 5000):
            try:
                data = self.llm.chat_json(
                    [{"role": "user", "content": prompt}],
                    model=self.cfg["gateway"]["summary_model"],
                    max_tokens=budget,
                )
            except Exception:  # noqa: BLE001 - retry with a bigger budget
                continue
            raw = data.get("events") or []
            events = []
            for item in raw:
                if isinstance(item, dict):
                    what = str(item.get("what") or "").strip()
                    when = str(item.get("time") or "").strip()[:5]
                    if what:
                        events.append({"time": when, "what": what[:45]})
                elif str(item).strip():
                    events.append({"time": "", "what": str(item).strip()[:45]})
            events = _dedupe(events)[:20]
            note = str(data.get("mood_note") or "")[:30]
            if len(events) >= 12:
                break
        return {
            "events": events,
            "note": note,
            "made": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }

    # ---------- usage ----------

    def recent_events(self, days=2):
        data = self._load()
        rows = []
        for day in sorted(data)[-days:]:
            entry = data[day]
            for ev in entry.get("events") or []:
                if isinstance(ev, dict):
                    when = ev.get("time") or ""
                    what = ev.get("what") or ""
                    rows.append(f"{day[5:]} {when}：{what}" if when else f"{day[5:]}：{what}")
                else:
                    rows.append(f"{day[5:]}：{ev}")
        return rows

    def pick_today(self):
        """挑一件今天的事，用于主动消息。避开最近已经用过的。"""
        entry = self.for_today()
        events = entry.get("events") or []
        if not events:
            return ""
        used = set(self._used)
        pool = [e for e in events if (e.get("what") if isinstance(e, dict) else e) not in used]
        if not pool:
            self._used = []
            pool = events
        choice = random.choice(pool)
        what = choice.get("what") if isinstance(choice, dict) else choice
        self._used.append(what)
        self._used = self._used[-30:]
        # 带上时间让模型知道是什么时候的事
        when = choice.get("time") if isinstance(choice, dict) else ""
        return f"{when} 那会儿{what}" if when else what
