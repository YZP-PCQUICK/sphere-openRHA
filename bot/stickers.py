"""Sending real images (stickers / photos) through the WeChat channel.

The Python side queues an image request in the outbox; the Node channel uploads
it to the WeChat CDN and sends it as a real IMAGE message.
"""

import base64
import hashlib
import json
import random
import threading
from pathlib import Path

from .config import DATA_DIR

STICKER_DIR = DATA_DIR / "stickers"
SUPPORTED = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
TAGS_FILE = "tags.json"

# 标签 -> 适合出现的语境
MOOD_TAGS = ("开心", "委屈", "生气", "累了", "撒娇", "无语", "震惊", "疑惑", "鼓励", "晚安", "无语")
SCENE_TAGS = ("日常", "吃饭", "学习", "工作", "吐槽", "安慰", "道别", "打招呼", "夸奖")

# 带明确语义的图：只有上下文提到这些词才发，否则很容易答非所问
_SPECIFIC_WORDS = {
    "emotion_才没有.jpg": ("才没有", "没有啦", "哪有"),
    "emotion_收到.jpg": ("收到", "好的", "知道了", "明白"),
    "emotion_包在我身上.jpg": ("拜托", "帮我", "靠你了", "交给你"),
    "emotion_你最棒.jpg": ("厉害", "棒", "真行", "加油"),
    "emotion_晚安.jpg": ("晚安", "睡了", "睡觉"),
    "emotion_困困.jpg": ("困", "睡", "累"),
    "emotion_躺平.jpg": ("累", "躺", "摆烂", "不想动"),
    "emotion_震惊.jpg": ("震惊", "真的假的", "什么", "竟然"),
    "emotion_迷茫.jpg": ("为什么", "不懂", "迷茫", "怎么办"),
    "emotion_委屈.jpg": ("委屈", "欺负", "难过"),
    "emotion_哼.jpg": ("哼", "生气", "不理"),
    "emotion_呜呜.jpg": ("呜呜", "想哭", "难过", "委屈"),
}


class StickerPack:
    """A folder of images she may send when it fits the moment."""

    def __init__(self, directory=None):
        self.dir = Path(directory) if directory else STICKER_DIR
        self.lock = threading.Lock()
        self._recent = []
        self._tags = self._load_tags()

    # ---------- 标签 ----------

    def _tags_path(self):
        return self.dir / TAGS_FILE

    def _load_tags(self):
        try:
            return json.loads(self._tags_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save_tags(self, tags):
        self.dir.mkdir(parents=True, exist_ok=True)
        self._tags_path().write_text(
            json.dumps(tags, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        self._tags = tags

    def tagged(self):
        return {k: v for k, v in self._tags.items() if (self.dir / k).exists()}

    def available(self):
        if not self.dir.exists():
            return []
        return [
            p
            for p in sorted(self.dir.iterdir())
            if p.is_file() and p.suffix.lower() in SUPPORTED
        ]

    # ---------- 选择 ----------

    def pick(self, mood="", context="", exclude_recent=3):
        """按当前情绪和聊天内容挑一张；没有合适的就返回 None，宁可不发。"""
        with self.lock:
            files = self.available()
            if not files:
                return None
            tags = self.tagged()

            scored = []
            for f in files:
                meta = tags.get(f.name) or {}
                if not meta:
                    continue  # 没标注的图不参与匹配
                score = 0.0
                desc = str(meta.get("desc", ""))
                moods = meta.get("mood") or []
                scenes = meta.get("scene") or []

                # 情绪必须对得上，否则根本不考虑
                if mood:
                    if mood in moods:
                        score += 4.0
                    else:
                        continue  # 情绪不符直接跳过

                # 情绪对上了就基本可以发，场景只做加分
                scene_hits = 0
                if context:
                    scene_hits = sum(1 for kw in scenes if kw and kw in context)
                    score += scene_hits * 1.2

                if score < 0.5:
                    continue
                # 纯表情图（文件名 emotion_ 开头）比梗图更通用，优先
                if f.name.startswith("emotion_"):
                    score += 1.2
                if meta.get("has_text"):
                    score -= 0.3
                # 文字太多的梗图不适合撒娇/开心这种日常情绪
                if mood in ("撒娇", "开心", "晚安", "鼓励") and len(desc) > 30:
                    score -= 0.8
                # 有明确语义的回应词，只有上下文真的对得上才发
                specific = _SPECIFIC_WORDS.get(f.name)
                if specific and not any(w in context for w in specific):
                    score -= 4.0
                # 吃饭主题的图只在聊到吃饭时发
                if "吃饭" in scenes and not any(
                    w in context for w in ("吃", "饭", "饿", "好吃", "食堂", "外卖", "夜宵", "零食")
                ):
                    score -= 3.5
                if f.name in self._recent:
                    score -= 3.0
                scored.append((score, f))

            if not scored:
                return None
            scored.sort(key=lambda x: -x[0])
            top = [f for s, f in scored[:4] if s > 0.4]
            if not top:
                return None
            choice = random.choice(top)
            self._recent.append(choice.name)
            self._recent = self._recent[-exclude_recent:]
            return choice

    def describe_catalog(self):
        tags = self.tagged()
        if not tags:
            return ""
        lines = []
        for name, meta in list(tags.items())[:40]:
            desc = meta.get("desc", "")
            if desc:
                lines.append(f"- {desc}")
        return "【你收藏的表情包】\n" + "\n".join(lines) if lines else ""


def encode_file(path):
    data = Path(path).read_bytes()
    return {
        "name": Path(path).name,
        "sha": hashlib.sha256(data).hexdigest()[:16],
        "b64": base64.b64encode(data).decode(),
    }


class ImageOutbox:
    """Lets the model decide to send an image; the channel does the upload."""

    def __init__(self, outbox):
        self.outbox = outbox

    def send(self, account, to, path, caption="", context_token=""):
        payload = encode_file(path)
        payload.update({"caption": caption, "contextToken": context_token})
        return self.outbox.put(account, to, caption or "[图片]", kind="image", extra=payload)
