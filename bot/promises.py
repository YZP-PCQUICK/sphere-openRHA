"""承诺追踪：她答应了"等下回来汇报"就得真回来。

不说机制层面的话术，只是把"她欠对方一个回音"记下来，到点提醒她自己去说。
"""

import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

from .config import DATA_DIR, atomic_write

# 这些话说明她答应了一会儿再回来
_PROMISE = re.compile(
    # 明确说要回来/稍后做某事
    r"(回来|等下|待会|一会儿|马上|等等|稍后|再去|这就)[^。！？]{0,15}"
    r"(汇报|告诉你|跟你讲|跟你说|找你|回你|再聊|发你|问你|喊你|补一句|说一声|问问|看看)"
    # 让对方等消息 / 答应去办
    r"|(等|等着)[^。！？]{0,6}(消息|我|一会儿|一下)"
    r"|(我)(这就|马上|现在|这就去|去)?(去|帮你)(说|问|喊|告诉|看看)"
    r"|(我)[^。！？]{0,8}(再去|再问|再说|再补)"
)

# 估算多久之后该兑现
_DELAYS = (
    (re.compile(r"马上|这就|立刻"), 3),
    (re.compile(r"等下|待会|一会儿|稍后"), 15),
    (re.compile(r"回来"), 10),
)


class Promises:
    """记录她答应要做但还没做的事。"""

    def __init__(self, path=None):
        self.path = Path(path) if path else (DATA_DIR / "promises.json")
        self.lock = threading.RLock()

    def _load(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []

    def _save(self, items):
        atomic_write(
            self.path, json.dumps(items, ensure_ascii=False, indent=1)
        )

    # ---------- 记录 ----------

    def detect(self, reply_text, person_key, account, context_token=""):
        """从她的回复里认出承诺，记下来。"""
        text = str(reply_text or "")
        if not text or not _PROMISE.search(text):
            return None
        minutes = 10
        for pattern, delay in _DELAYS:
            if pattern.search(text):
                minutes = delay
                break
        due = datetime.now() + timedelta(minutes=minutes)
        item = {
            "person": person_key,
            "account": account,
            "contextToken": context_token,
            "promise": text[-120:],
            "due": due.strftime("%Y-%m-%d %H:%M"),
            "made": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        with self.lock:
            items = [i for i in self._load() if i.get("person") != person_key]
            items.append(item)
            self._save(items[-20:])
        return item

    def cancel(self, person_key):
        """她已经开始兑现或者对方又说话了，就别再提醒。"""
        with self.lock:
            items = [i for i in self._load() if i.get("person") != person_key]
            self._save(items)

    # ---------- 兑现 ----------

    def due_now(self):
        """到点还没兑现的承诺。"""
        now = datetime.now()
        out = []
        with self.lock:
            items = self._load()
            keep = []
            for item in items:
                try:
                    due = datetime.strptime(item["due"], "%Y-%m-%d %H:%M")
                except (KeyError, ValueError):
                    continue
                if due <= now:
                    out.append(item)
                elif (now - due) < timedelta(hours=6):
                    keep.append(item)
            if out:
                self._save(keep)
        return out
