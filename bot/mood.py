"""Mood: a slow-moving state that colours how she talks.

Design goals:
- random, but never jumps: every change is a small step toward a target, and
  the state is persisted so a restart does not reset her.
- mostly periodic (time of day, recent chatting), with a little noise, so it
  feels alive without flip-flopping between "very warm" and "cold".
"""

import json
import math
import random
import threading
import time
from datetime import datetime

from .config import DATA_DIR, atomic_write

# 四维情绪，都在 0..1 之间
DIMENSIONS = ("energy", "warmth", "playfulness", "focus")

LABELS = {
    "energy": {0: "很累", 1: "有点累", 2: "还行", 3: "精神不错", 4: "很有活力"},
    "warmth": {0: "有点冷淡", 1: "比较平淡", 2: "正常", 3: "挺亲近", 4: "很热情"},
    "playfulness": {0: "很安静", 1: "安静", 2: "一般", 3: "有点皮", 4: "很想闹"},
    "focus": {0: "心不在焉", 1: "有点走神", 2: "一般", 3: "在状态", 4: "很专注"},
}


def _label(dim, value):
    idx = min(4, max(0, int(round(value * 4))))
    return LABELS[dim][idx]


class MoodStore:
    """Persisted mood. It only moves a little per tick, so it can't swing."""

    def __init__(self, path=None, seed=None):
        self.path = path or (DATA_DIR / "mood.json")
        self.lock = threading.RLock()
        self.state = self._load(seed)
        self.updated = time.time()
        if not self.path.exists():
            self.save()

    # ---------- persistence ----------

    def _default(self):
        return {
            "energy": 0.62,
            "warmth": 0.60,
            "playfulness": 0.55,
            "focus": 0.55,
            "since": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }

    def _load(self, seed):
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if all(isinstance(data.get(d), (int, float)) for d in DIMENSIONS):
                    return data
            except (OSError, ValueError):
                pass
        return self._default()

    def save(self):
        with self.lock:
            atomic_write(
                self.path,
                json.dumps(self.state, ensure_ascii=False, indent=1),
            )

    # ---------- movement ----------

    def _targets(self, now):
        """Time-of-day baselines: low energy at night, brighter mid-morning."""
        hour = now.hour + now.minute / 60
        # 昼夜曲线，用余弦做平滑
        curve = 0.5 + 0.5 * math.cos((hour - 15) / 24 * 2 * math.pi)
        energy = 0.25 + 0.55 * curve
        if hour < 6 or hour >= 23:
            energy = 0.18
        warmth = 0.55 + 0.15 * curve
        playful = 0.45 + 0.25 * curve
        focus = 0.5 + 0.15 * (1 - curve)
        return {
            "energy": energy,
            "warmth": warmth,
            "playfulness": playful,
            "focus": focus,
        }

    def tick(self, minutes=None):
        """Move one small step. Call regularly; each step is bounded."""
        with self.lock:
            now = datetime.now()
            if minutes is None:
                minutes = max(0.1, (time.time() - self.updated) / 60)
            targets = self._targets(now)
            # 惯性系数：越小越稳，单次变化不超过 step_limit
            inertia = 0.18
            step_limit = 0.06
            changed = False
            for dim in DIMENSIONS:
                current = float(self.state.get(dim, 0.5))
                pull = (targets[dim] - current) * min(1.0, inertia * (minutes / 30))
                noise = random.uniform(-0.012, 0.012)
                step = max(-step_limit, min(step_limit, pull + noise))
                new = max(0.05, min(0.98, current + step))
                if abs(new - current) > 0.001:
                    changed = True
                self.state[dim] = round(new, 4)
            self.updated = time.time()
            if changed:
                self.state["since"] = now.strftime("%Y-%m-%d %H:%M")
                self.save()
            return dict(self.state)

    # ---------- behaviour ----------

    def profile(self):
        """How this mood translates into behaviour the prompt can use."""
        with self.lock:
            s = dict(self.state)
        energy = s["energy"]
        warmth = s["warmth"]
        playful = s["playfulness"]

        if energy < 0.3:
            bubble_count = 1
            max_chars = 40
            tone = "有点累，不太想多说，回得简短一些，不要连续追问"
        elif energy < 0.5:
            bubble_count = 1
            max_chars = 90
            tone = "有点没精神，回得比平时短，但不是冷淡"
        elif warmth > 0.75 and energy > 0.7:
            bubble_count = 3
            max_chars = 260
            tone = "心情很好，很想聊，会主动多问几句、多说点自己的事"
        elif warmth > 0.6:
            bubble_count = 2
            max_chars = 180
            tone = "挺放松的，愿意多聊两句"
        else:
            bubble_count = 2
            max_chars = 150
            tone = "比较平静，正常回应，不太主动展开"

        if playful > 0.7:
            tone += "，可以开点小玩笑、用点可爱的语气"
        elif playful < 0.3:
            tone += "，说话正经一点，别闹"

        return {
            "energy": energy,
            "warmth": warmth,
            "playfulness": playful,
            "focus": s["focus"],
            "labels": {d: _label(d, s[d]) for d in DIMENSIONS},
            "bubbles": bubble_count,
            "max_chars": max_chars,
            "tone": tone,
        }

    def describe(self):
        p = self.profile()
        return (
            f"你现在{_label('energy', p['energy'])}、{_label('warmth', p['warmth'])}、"
            f"{_label('playfulness', p['playfulness'])}。{p['tone']}。"
        )

    def snapshot(self):
        with self.lock:
            return dict(self.state)
