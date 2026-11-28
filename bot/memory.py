import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .config import DATA_DIR, ensure_dirs
from . import salience

LOCK = threading.RLock()
MASK = re.compile(r"wxid_[A-Za-z0-9_-]+|@chatroom\b")
# 自己否认跟某人聊过的话：回灌进下一轮上下文会强化错误，必须过滤
_DENIAL = re.compile(r"(没|还没|没有).{0,6}(跟|和|找).{0,4}(妈妈|爸爸|妈|爸).{0,6}(聊|说|联系)|"
                     r"(妈妈|爸爸).{0,6}(没|还没|没有).{0,6}(找|聊)")


def _self_denial(text):
    return bool(_DENIAL.search(text))


def _now():
    return datetime.now()


def _stamp(dt=None):
    return (dt or _now()).strftime("%Y-%m-%d %H:%M")


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _clamp(text, limit):
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip("，,、;； ") + "…"


# 判断两句话是不是在讲同一件事：共享足够多的实义词
def _same_topic(a, b):
    wa, wb = salience.topics_in(a), salience.topics_in(b)
    if not wa or not wb:
        return False
    shared = wa & wb
    # 至少共享两个二字词，且占较短那方的 30% 以上
    return len(shared) >= 2 and len(shared) / max(1, min(len(wa), len(wb))) >= 0.3


class MemoryStore:
    def __init__(self, cfg):
        ensure_dirs()
        self.cfg = cfg["memory"]
        self.bot_cfg = cfg["bot"]
        self.root = DATA_DIR
        self.core_path = self.root / "memory" / "memory.json"
        self.readable_path = self.root / "memory" / "MEMORY.md"
        self.daily_dir = self.root / "memory" / "daily"
        self.archive_dir = self.root / "memory" / "archive"
        self.history_dir = self.root / "history" / "sessions"
        self.raw_dir = self.root / "logs"
        self.core = self._load_core()

    # ---------- persistence ----------

    def _load_core(self):
        if self.core_path.exists():
            try:
                return json.loads(self.core_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        return {"version": 1, "global": {"facts": [], "style": ""}, "people": {}, "updated": _stamp()}

    def _save_core(self):
        self.core["updated"] = _stamp()
        self.core = self._enforce_cap(self.core)
        _atomic_write(self.core_path, json.dumps(self.core, ensure_ascii=False, indent=1))
        _atomic_write(self.readable_path, self._render_readable())

    def _enforce_cap(self, core):
        limit = self.cfg["core_max_chars"]
        # 路径类的习惯一条要写全，所以单条给到 150；条数放宽到 40
        facts = core["global"].get("facts", [])[:40]
        core["global"]["facts"] = [_clamp(f, 150) for f in facts]
        core["global"]["style"] = _clamp(core["global"].get("style", ""), 200)

        people = core.setdefault("people", {})
        for key, person in people.items():
            person["name"] = _clamp(person.get("name") or key, 24)
            person["calls"] = _clamp(person.get("calls", ""), 20)
            person["mood"] = _clamp(person.get("mood", ""), 60)
            person["notes"] = _clamp(person.get("notes", ""), 180)
            person["facts"] = [_clamp(f, 80) for f in person.get("facts", [])[:12]]
            person["affinity"] = max(0, min(100, int(person.get("affinity", 50))))
            if not person["facts"] and not person["notes"] and person.get("affinity") == 50:
                person["_weight"] = 0
            else:
                person["_weight"] = person.get("affinity", 50) + len(person["facts"]) * 5

        while len(json.dumps(core, ensure_ascii=False)) > limit and len(people) > 1:
            weakest = min(people, key=lambda k: people[k].get("_weight", 0))
            people.pop(weakest)

        for person in people.values():
            while len(json.dumps(core, ensure_ascii=False)) > limit and len(person["facts"]) > 1:
                person["facts"].pop(0)

        for person in people.values():
            person.pop("_weight", None)
        return core

    def _render_readable(self):
        lines = ["# 长期记忆", "", f"更新时间：{self.core.get('updated')}", "", "## 全局", ""]
        facts = self.core["global"].get("facts") or ["（还没有长期事实）"]
        lines += [f"- {f}" for f in facts]
        if self.core["global"].get("style"):
            lines += ["", f"说话风格：{self.core['global']['style']}"]
        lines += ["", "## 人物", ""]
        if not self.core.get("people"):
            lines.append("（还没有认识的人）")
        for key, p in self.core.get("people", {}).items():
            lines.append(f"### {p.get('name') or key} `{key}`")
            lines.append(f"- 好感度：{p.get('affinity', 50)}/100")
            if p.get("calls"):
                lines.append(f"- 称呼：{p['calls']}")
            if p.get("mood"):
                lines.append(f"- 最近情绪：{p['mood']}")
            for f in p.get("facts", []):
                lines.append(f"- {f}")
            if p.get("notes"):
                lines.append(f"- 备注：{p['notes']}")
            lines.append("")
        text = "\n".join(lines).strip() + "\n"
        return text[: self.cfg["core_max_chars"] * 2]

    def person(self, key, fallback_name=""):
        # 统一身份：任何平台的原始 ID 都先映射到 father/mother
        key, _ = self.resolve_person(key)
        with LOCK:
            people = self.core.setdefault("people", {})
            profile = self.profile_of(key)
            wanted = profile.get("name") or fallback_name
            person = people.get(key)
            if person is None:
                person = {"name": wanted or key, "affinity": 50, "facts": []}
                people[key] = person
                self._save_core()
            elif wanted and (not person.get("name") or person["name"] != wanted and (
                len(person["name"]) > 20 or person["name"] == key
            )):
                # 档案里写了真名，就用真名覆盖被截断的 ID 或空名字
                person["name"] = wanted
                self._save_core()
            return person

    # ---------- conversation log ----------

    def log_message(self, session_key, sender_id, sender_name, role, text, chat_name=""):
        record = {
            "ts": _stamp(),
            "session": session_key,
            "chat": chat_name,
            "sender_id": sender_id,
            "sender": sender_name,
            "role": role,
            "text": MASK.sub("[ID]", text[:1000]),
        }
        path = self.raw_dir / f"raw-{_now():%Y-%m-%d}.jsonl"
        with LOCK:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _history_path(self, session_key):
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_key)[:80]
        return self.history_dir / f"{safe}.json"

    def history(self, session_key):
        path = self._history_path(session_key)
        if not path.exists():
            return []
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return []

    def append_history(self, session_key, role, name, text, limit):
        with LOCK:
            items = self.history(session_key)
            items.append({"role": role, "name": name, "text": text[:800], "ts": _stamp()})
            items = items[-limit * 2 :]
            _atomic_write(
                self._history_path(session_key), json.dumps(items, ensure_ascii=False, indent=1)
            )

    # ---------- prompt context ----------

    def profile_of(self, person_key):
        """档案按统一身份取（father/mother），也兼容直接传平台原始 ID。"""
        profiles = self.bot_cfg.get("profiles") or {}
        if person_key in profiles:
            return profiles[person_key]
        for key, entry in (self.bot_cfg.get("identities") or {}).items():
            ids = [entry.get("wechat"), entry.get("qq"), entry.get("wecom")]
            if person_key in [str(i) for i in ids if i]:
                return profiles.get(key) or {}
        return {}

    # ---------- 跨平台身份 ----------

    def resolve_person(self, raw_id, platform=""):
        """把任意平台的 ID 映射到统一记忆主体。

        微信里是 o9cq80-xxx@im.wechat，QQ 里是 QQ 号，但都是同一个人。
        返回 (记忆键, 显示名)。没配置映射就原样返回。
        """
        raw_id = str(raw_id or "")
        for key, entry in (self.bot_cfg.get("identities") or {}).items():
            ids = [entry.get("wechat"), entry.get("qq"), entry.get("wecom")]
            if raw_id in [str(i) for i in ids if i]:
                return key, entry.get("name") or raw_id
        return raw_id, self.core.get("people", {}).get(raw_id, {}).get("name") or ""

    def platform_of(self, raw_id):
        raw_id = str(raw_id or "")
        if raw_id.endswith("@im.wechat") or raw_id.startswith("wxid_"):
            return "微信"
        if raw_id.isdigit():
            return "QQ"
        return ""

    def recent_raw(self, session_key, hours=None):
        """近几小时的原文对话（直接读，不做总结）。"""
        hours = float(hours if hours is not None else self.cfg.get("recent_hours", 4))
        cutoff = _now() - timedelta(hours=hours)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_key)[:80]
        out = []
        for path in sorted(self.raw_dir.glob("raw-*.jsonl")):
            try:
                day = datetime.strptime(path.stem[4:], "%Y-%m-%d")
            except ValueError:
                continue
            if day.date() < cutoff.date():
                continue
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if re.sub(r"[^A-Za-z0-9_.-]", "_", row.get("session", ""))[:80] != safe:
                        continue
                    try:
                        ts = datetime.strptime(row["ts"], "%Y-%m-%d %H:%M")
                    except (KeyError, ValueError):
                        continue
                    if ts >= cutoff:
                        out.append(row)
        return out

    def recent_episodes(self, person_key, limit=8, query=""):
        """分段记忆排序：相关度 + 权重 + 时近性混合。

        有 query 时优先召回相关的；没有就按权重和时间排。
        """
        person_key, _ = self.resolve_person(person_key)
        person = self.core.get("people", {}).get(person_key) or {}
        episodes = person.get("episodes") or []
        self._decay_all(person_key)
        if not episodes:
            return []

        def score(ep):
            imp = float(ep.get("importance", 0.5))
            days = salience.age_days(ep.get("to"))
            recency = 0.5 ** (days / 60.0)
            if query:
                rel = salience.overlap_score(ep.get("gist", ""), query)
                return rel * 0.55 + imp * 0.3 + recency * 0.15
            return imp * 0.6 + recency * 0.4

        # 被标为纠正过的降权
        def adjusted(ep):
            s = score(ep)
            if ep.get("stale"):
                s *= 0.3
            return s

        ranked = sorted(episodes, key=adjusted, reverse=True)
        return ranked[:limit]

    # ---------- 事实层（带有效期，参考 Zep） ----------

    def facts_of(self, person_key):
        person_key, _ = self.resolve_person(person_key)
        person = self.core.get("people", {}).get(person_key) or {}
        return person.get("fact_items") or []

    # ---------- 反馈纠错（参考 A-Memorix） ----------

    def remember_claim(self, person_key, session_key, claim, episode_ids=None):
        """记下"我说过什么"，之后对方如果说"不对"才能定位到是哪句。"""
        person_key, _ = self.resolve_person(person_key)
        with LOCK:
            core = self._load_core()
            claims = core.setdefault("claims", [])
            claims.append(
                {
                    "person": person_key,
                    "session": session_key,
                    "claim": _clamp(claim, 200),
                    "episodes": episode_ids or [],
                    "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "checked": False,
                }
            )
            core["claims"] = claims[-200:]
            self.core = core
            self._save_core()

    def pending_claims(self, person_key, within_hours=None):
        """还没被检验过的说法（最近说的先查）。"""
        person_key, _ = self.resolve_person(person_key)
        within = within_hours or float(self.cfg.get("feedback_window_hours", 12))
        out = []
        for c in (self.core.get("claims") or []):
            if c.get("person") != person_key or c.get("checked"):
                continue
            if salience.age_days(c.get("at")) * 24 <= within:
                out.append(c)
        return out

    def mark_claim_checked(self, claim_at):
        with LOCK:
            core = self._load_core()
            for c in core.get("claims") or []:
                if c.get("at") == claim_at:
                    c["checked"] = True
            self.core = core
            self._save_core()

    def correct_episode(self, person_key, episode_id, note=""):
        """把某段记忆标成"已纠正"，之后检索时降权。"""
        person_key, _ = self.resolve_person(person_key)
        with LOCK:
            core = self._load_core()
            person = core.get("people", {}).get(person_key) or {}
            for ep in person.get("episodes") or []:
                if ep.get("id") == episode_id:
                    ep["stale"] = True
                    ep["correction"] = _clamp(note, 60)
                    ep["importance"] = max(0.15, float(ep.get("importance", 0.5)) * 0.4)
                    self.core = core
                    self._save_core()
                    return True
        return False

    def apply_facts(self, person_key, facts, project=""):
        """写入事实。矛盾时不是删旧的，而是给旧的标失效时间。

        project 不为空时，这条事实只属于那个项目，别的项目不会读到。
        不传就是通用记忆（比如"用户喜欢简洁的回复"）。

        判定矛盾的规则（按顺序）：
          1. 同一主体、语义高度重合(>=0.8) → 只是重复，加强置信度
          2. 同一主体、共享关键话题(>=0.25)且表述不同 → 视为更新，旧事实失效
          3. 否则 → 新增
        """
        person_key, _ = self.resolve_person(person_key)
        if not facts:
            return []
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        applied = []
        with LOCK:
            core = self._load_core()
            person = core.setdefault("people", {}).setdefault(
                person_key, {"name": person_key, "affinity": 50, "facts": []}
            )
            items = person.setdefault("fact_items", [])
            for f in facts:
                statement = _clamp(f.get("statement", ""), 60)
                if not statement:
                    continue
                subject = _clamp(f.get("subject", ""), 20) or "TA"
                # 每条事实属于哪个项目：显式指定的优先，否则用本次调用的项目
                scope = str(f.get("project") or project or "").strip()
                conflict = None
                for old in items:
                    if old.get("invalid_at") or old.get("subject") != subject:
                        continue
                    # 不同项目的"同一主体"不该互相压制
                    if str(old.get("project") or "").strip() != scope:
                        continue
                    sim = salience.similarity(old.get("statement", ""), statement)
                    if sim >= 0.8:
                        old["confidence"] = min(1.0, float(old.get("confidence", 0.6)) + 0.1)
                        old["last_seen"] = now
                        applied.append({"action": "reinforce", "id": old.get("id")})
                        conflict = "same"
                        break
                    if sim >= 0.25 or _same_topic(old.get("statement", ""), statement):
                        conflict = old
                        break
                if conflict == "same":
                    continue
                if conflict:
                    conflict["invalid_at"] = now
                    applied.append({"action": "supersede", "id": conflict.get("id")})
                new_id = uuid.uuid4().hex[:10]
                items.append(
                    {
                        "id": new_id,
                        "subject": subject,
                        "statement": statement,
                        "project": scope,
                        "valid_at": f.get("valid_at") or now,
                        "invalid_at": "",
                        "confidence": float(f.get("confidence", 0.6)),
                        "source": f.get("source", ""),
                        "recorded": now,
                        "last_seen": now,
                    }
                )
                applied.append({"action": "add", "id": new_id})
            person["fact_items"] = items[-400:]
            self.core = core
            self._save_core()
        return applied

    def active_facts(self, person_key):
        person_key, _ = self.resolve_person(person_key)
        person = self.core.get("people", {}).get(person_key) or {}
        return [f for f in (person.get("fact_items") or []) if not f.get("invalid_at")]

    def recently_invalid_facts(self, person_key, days=90):
        person_key, _ = self.resolve_person(person_key)
        person = self.core.get("people", {}).get(person_key) or {}
        out = []
        for f in person.get("fact_items") or []:
            if not f.get("invalid_at"):
                continue
            if salience.age_days(f["invalid_at"]) <= days:
                out.append(f)
        return out

    # ---------- 关系层（会衰减的部分） ----------

    def apply_relations(self, person_key, relations):
        person_key, _ = self.resolve_person(person_key)
        if not relations:
            return 0
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        n = 0
        with LOCK:
            core = self._load_core()
            person = core.setdefault("people", {}).setdefault(
                person_key, {"name": person_key, "affinity": 50, "facts": []}
            )
            rels = person.setdefault("relations", [])
            for r in relations:
                subject = _clamp(r.get("subject", ""), 40)
                if not subject:
                    continue
                state = _clamp(r.get("state", ""), 40)
                found = None
                for old in rels:
                    if salience.similarity(old.get("subject", ""), subject) >= 0.6:
                        found = old
                        break
                if found:
                    found["state"] = state or found.get("state", "")
                    found["weight"] = salience.reinforce_relation(float(found.get("weight", 0.6)))
                    found["last_seen"] = now
                else:
                    rels.append(
                        {
                            "subject": subject,
                            "state": state,
                            "weight": 0.7,
                            "last_seen": now,
                            "decayed_at": now,
                        }
                    )
                n += 1
            person["relations"] = rels[-80:]
            self.core = core
            self._save_core()
        return n

    def search_episodes(self, person_key, query, limit=12):
        """按语义相关度检索历史记忆片段。

        网关不支持 embedding，这里用「二字组重合度 + 权重 + 时近性」的混合打分，
        效果不如向量检索，但在小规模语料上够用。
        """
        person_key, _ = self.resolve_person(person_key)
        person = self.core.get("people", {}).get(person_key) or {}
        eps = person.get("episodes") or []
        if not eps or not query:
            return []
        scored = []
        for ep in eps:
            if ep.get("stale"):
                continue
            gist = ep.get("gist", "")
            rel = salience.overlap_score(gist, query)
            imp = float(ep.get("importance", 0.5))
            days = salience.age_days(ep.get("to"))
            recency = 0.5 ** (days / 30.0)   # 30 天半衰的时近性
            score = rel * 0.6 + imp * 0.25 + recency * 0.15
            if rel > 0:
                scored.append((score, ep))
        scored.sort(key=lambda x: -x[0])
        hits = [ep for _s, ep in scored[:limit]]
        # 被动使用：轻微加强
        if hits:
            self.mark_used(person_key, [e.get("id") for e in hits])
        return hits

    def search_facts(self, person_key, query, limit=10):
        person_key, _ = self.resolve_person(person_key)
        facts = self.active_facts(person_key)
        if not facts or not query:
            return []
        scored = []
        for f in facts:
            rel = salience.overlap_score(f.get("statement", ""), query)
            if rel > 0:
                scored.append((rel * float(f.get("confidence", 0.6)), f))
        scored.sort(key=lambda x: -x[0])
        return [f for _s, f in scored[:limit]]

    def _prune_episodes(self, eps, keep=None):
        """按权重淘汰：Episode 不再因时间衰减，但总量超了仍要控制。

        关键：每个项目单独算配额。否则项目一多，做得多的那个项目
        会把别的项目的记忆全挤掉——那些记忆其实还有用。
        """
        keep = keep or int(self.cfg.get("episode_keep", 80))
        if len(eps) <= keep:
            return eps

        # 按项目分组，每组各自保留配额（通用记忆算一组）
        buckets = {}
        for e in eps:
            buckets.setdefault(str(e.get("project") or "").strip(), []).append(e)
        if len(buckets) <= 1:
            ranked = sorted(eps, key=lambda e: float(e.get("importance", 0.5)), reverse=True)
            return sorted(ranked[:keep], key=lambda e: e.get("to", ""))

        # 先给每个项目保底，剩下的按总权重分配
        per = max(6, keep // max(1, len(buckets)))
        kept = []
        for group in buckets.values():
            ranked = sorted(group, key=lambda e: float(e.get("importance", 0.5)), reverse=True)
            kept.extend(ranked[:per])
        # 还有余量就把各项目里被砍掉的、权重最高的补回来
        if len(kept) < keep:
            rest = [e for e in eps if e not in kept]
            rest.sort(key=lambda e: float(e.get("importance", 0.5)), reverse=True)
            kept.extend(rest[: keep - len(kept)])
        return sorted(kept, key=lambda e: e.get("to", ""))

    def _decay_all(self, person_key):
        """只衰减「关系」，不衰减 Episode。

        Episode 是"某天聊过什么"的既成事实，不会因为时间久就不真。
        真正会过时的是关系（谁最近在做什么），所以衰减只作用在 relations 上。
        """
        person = self.core.get("people", {}).get(person_key)
        if not person:
            return
        changed = False
        half_life = float(self.cfg.get("relation_half_life_hours", 24.0))
        for rel in person.get("relations") or []:
            base = float(rel.get("weight", 0.6))
            hours = salience.age_days(rel.get("decayed_at") or rel.get("last_seen")) * 24
            if hours < 1:
                continue
            new = salience.decay_relation(base, hours, half_life)
            if abs(new - base) > 0.001:
                rel["weight"] = new
                rel["decayed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                changed = True
        if changed:
            self._save_core()

    def reinforce_topic(self, person_key, text):
        """用户明确提到某件事：相关记忆和关系都加强。"""
        person_key, _ = self.resolve_person(person_key)
        person = self.core.get("people", {}).get(person_key)
        if not person or not text:
            return
        changed = False
        for ep in person.get("episodes") or []:
            gist = ep.get("gist", "")
            if gist and salience.overlap_score(gist, text) >= 0.25:
                ep["importance"] = salience.reinforce(
                    float(ep.get("importance", 0.5)), salience.ALPHA["explicit"]
                )
                changed = True
        for rel in person.get("relations") or []:
            subject = rel.get("subject", "")
            if subject and salience.overlap_score(subject, text) >= 0.25:
                rel["weight"] = salience.reinforce(
                    float(rel.get("weight", 0.6)), salience.ALPHA["explicit"]
                )
                rel["last_seen"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                changed = True
        if changed:
            self._save_core()

    def mark_used(self, person_key, episode_ids):
        """AI 自己检索命中：只轻微加强，避免记忆虚高。"""
        person_key, _ = self.resolve_person(person_key)
        person = self.core.get("people", {}).get(person_key)
        if not person:
            return
        changed = False
        for ep in person.get("episodes") or []:
            if ep.get("id") in episode_ids:
                ep["importance"] = salience.reinforce(
                    float(ep.get("importance", 0.5)), salience.ALPHA["passive"]
                )
                ep["used"] = int(ep.get("used", 0)) + 1
                changed = True
        if changed:
            self._save_core()

    def add_episode(self, person_key, start, end, summary, feeling, threads=None,
                    importance=0.5, project=""):
        person_key, _ = self.resolve_person(person_key)
        with LOCK:
            core = self._load_core()
            person = core.setdefault("people", {}).setdefault(
                person_key, {"name": person_key, "affinity": 50, "facts": []}
            )
            eps = person.setdefault("episodes", [])
            eps.append(
                {
                    "id": uuid.uuid4().hex[:12],
                    "from": start,
                    "to": end,
                    "gist": _clamp(summary, 160),
                    "feeling": _clamp(feeling, 80),
                    "project": str(project or "").strip(),
                    "importance": salience.fresh(float(importance)),
                    "created": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "used": 0,
                }
            )
            eps = self._prune_episodes(eps)
            person["episodes"] = eps

            # 未了结的话题：等着以后找机会问一句
            if threads:
                existing = person.setdefault("threads", [])
                known = {t.get("topic") for t in existing}
                for item in threads[:3]:
                    topic = _clamp(item.get("topic", ""), 24)
                    if not topic or topic in known:
                        continue
                    existing.append(
                        {
                            "topic": topic,
                            "since": end,
                            "ask": _clamp(item.get("ask", ""), 40),
                        }
                    )
                person["threads"] = existing[-6:]
            self.core = core
            self._save_core()
            return person["episodes"]

    def open_threads(self, person_key, limit=2):
        person = self.core.get("people", {}).get(person_key) or {}
        return (person.get("threads") or [])[-limit:]

    def relation_of(self, person_key):
        """这个人在家庭里是谁（父亲/母亲），不是家人返回空串。"""
        import json

        from .config import ROOT

        # 统一身份（father/mother）
        for key, entry in (self.bot_cfg.get("identities") or {}).items():
            if person_key == key or person_key in str(entry.get("wechat") or ""):
                return {"father": "父亲", "mother": "母亲"}.get(key, "")
        rels = self.bot_cfg.get("relationships") or {}
        if person_key in rels:
            return rels[person_key]
        for path, relation in (self.bot_cfg.get("owner_relations") or {}).items():
            try:
                data = json.loads((ROOT / path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if data.get("userId") and data["userId"] == person_key:
                return relation
        return ""

    def _is_assistant(self, person_key):
        """这个人对应的是不是「助手」人设。

        学生人设才有「爸爸/妈妈」这层关系；助手视角按名字称呼，
        旧记忆里那些家庭称呼不该再带进提示词。
        """
        p = (self.bot_cfg.get("personas") or {}).get(person_key) or {}
        return bool(p.get("style_variant") == "assistant" or p.get("mode") == "assistant")

    def recall(self, person_key, session_key, query=""):
        """按 token 预算组装上下文：优先级高的先放，剩下的额度全给最近原文。

        项目隔离：先看出当前在聊哪个项目，只注入「这个项目的」+「通用的」
        记忆，别的项目的记忆不进上下文，免得白占额度还串味。
        """
        budget = int(self.cfg.get("context_token_budget", 900000))
        used = 0
        parts = []

        # 当前项目（认不出就是空，表示只看通用记忆）
        try:
            from . import project_scope

            current_project = project_scope.detect(query)
        except Exception:  # noqa: BLE001
            current_project = ""

        def add(text, weight=1.0):
            nonlocal used
            if not text:
                return
            cost = int(len(text) * weight)
            if used + cost > budget:
                # 放不下就截断到剩余额度，尽量不浪费
                remain = max(0, budget - used)
                if remain < 200:
                    return
                text = text[: int(remain / weight)]
            parts.append(text)
            used += int(len(text) * weight)

        people = self.core.get("people", {})
        person = people.get(person_key)
        profile = self.profile_of(person_key)
        if person or profile:
            person = person or {}
            relation = self.relation_of(person_key)
            block = [f"名字：{profile.get('name') or person.get('name')}"]
            block.append(f"你对TA的好感度：{person.get('affinity', 50)}/100")
            as_assistant = self._is_assistant(person_key)
            if relation and not as_assistant:
                block.append(f"TA是你的{relation}，你要用「{'爸爸' if relation == '父亲' else '妈妈'}」称呼TA")
            if profile.get("facts"):
                block.append("TA的基本情况：\n" + "\n".join(f"- {f}" for f in profile["facts"]))
            calls = person.get("calls")
            # 学生人设下"爸爸"是对的，助手人设下就是错的，别把旧称呼带过去
            if calls and not (as_assistant and calls in ("爸爸", "妈妈")):
                block.append(f"你平时叫TA：{calls}")
            if person.get("mood"):
                block.append(f"上次聊天TA的状态：{person['mood']}")
            if person.get("facts"):
                block.append("你还记得：\n" + "\n".join(f"- {f}" for f in person["facts"]))
            if person.get("notes"):
                block.append(f"备注：{person['notes']}")
            add("【你对这个人的记忆】\n" + "\n".join(block))

        # 事实层：有效事实 + 最近失效的（标出什么时候改的）
        # 注意：只有内容时才加块。空块会让模型误以为"除此之外什么都不知道"。
        active = self.active_facts(person_key)
        scoped = [
            f for f in active
            if project_scope.is_relevant(f.get("project"), current_project)
        ] if active else []
        if scoped:
            lines = ["【你确定知道的事】"]
            for f in sorted(scoped, key=lambda x: -float(x.get("confidence", 0.6)))[:40]:
                age = salience.years_ago_text(salience.age_days(f.get("valid_at")))
                lines.append(f"- {f.get('statement')}（{age}起）")
            add("\n".join(lines))

        stale = self.recently_invalid_facts(person_key, days=180)
        if stale:
            lines = ["【已经变了的事】（别说成现在的状态）"]
            for f in stale[-8:]:
                when = str(f.get("invalid_at", ""))[:10]
                lines.append(f"- 以前：{f.get('statement')}（{when} 起就不成立了）")
            add("\n".join(lines))
        # 关系层：会随时间衰减的那部分
        rels = [r for r in (person.get("relations") or []) if float(r.get("weight", 0)) >= 0.15]
        if rels:
            rels.sort(key=lambda r: -float(r.get("weight", 0)))
            lines = ["【最近的状况】"]
            for r in rels[:15]:
                state = r.get("state") or ""
                seen = salience.years_ago_text(salience.age_days(r.get("last_seen")))
                lines.append(f"- {r.get('subject')}{('：' + state) if state else ''}（{seen}提到）")
            add("\n".join(lines))

        # 分段记忆：按权重从高到低尽量塞，预算内能放多少放多少
        episodes = self.recent_episodes(
            person_key, limit=int(self.cfg.get("episode_recall", 400)), query=query
        )
        episodes = [
            ep for ep in (episodes or [])
            if project_scope.is_relevant(ep.get("project"), current_project)
        ]
        if episodes:
            lines = ["【更早聊过的事】（★最重要，·快忘了）"]
            for ep in episodes:
                imp = float(ep.get("importance", 0.5))
                gist = salience.render(ep.get("gist"), imp)
                if not gist:
                    continue
                tag = {"core": "★", "solid": "", "faint": "·"}.get(salience.level_of(imp), "·")
                feeling = ""
                if imp >= 0.5 and ep.get("feeling"):
                    feeling = f"（当时觉得：{str(ep['feeling'])[:80]}）"
                lines.append(f"- {tag}{ep.get('from','')[:10]}~{ep.get('to','')[5:]}: {gist}{feeling}")
            add("\n".join(lines))

        threads = self.open_threads(person_key)
        if threads:
            lines = [
                f"- {t.get('topic')}（{t.get('since')}提到过）：可以问「{t.get('ask')}」"
                for t in threads
                if t.get("topic")
            ]
            if lines:
                add("【还没聊完的事】（有合适时机可以问一句，别硬问）\n" + "\n".join(lines))

        others = self._others(person_key)
        if others:
            add("【你认识的其他人】（你确实聊过的记录，被问到就照实说）\n" + "\n".join(others))

        global_facts = self.core["global"].get("facts") or []
        if global_facts:
            add("【你的长期记忆】\n" + "\n".join(f"- {f}" for f in global_facts[:60]))

        # 剩余额度全部给最近原文，这是最能提升真实感的材料
        hours = float(self.cfg.get("recent_hours", 4))
        raw = self.recent_raw(session_key, hours)
        if raw:
            raw = [r for r in raw if not _self_denial(str(r.get("text", "")))]
            lines = []
            for row in raw:
                who = "你" if row.get("role") == "assistant" else "TA"
                body = str(row.get("text", ""))
                lines.append(f"{who}：{body}")
            add(f"【最近 {hours:g} 小时的聊天原文】\n" + "\n".join(lines))

        # 还有余量就把更早的原文也带上（recent_hours 之外的时段）
        if budget - used > 2000 and raw:
            older_all = self.recent_raw(session_key, hours * 3)
            older_all = [r for r in older_all if not _self_denial(str(r.get("text", "")))]
            # 去掉已经放进"最近"的那部分
            seen_ts = {(r.get("ts"), r.get("text")) for r in raw}
            older = [r for r in older_all if (r.get("ts"), r.get("text")) not in seen_ts]
            if older:
                lines = [
                    f"{'你' if r.get('role') == 'assistant' else 'TA'}：{str(r.get('text',''))}"
                    for r in older
                ]
                add(f"【更早的聊天原文】\n" + "\n".join(lines))

        return "\n\n".join(parts)

    def _others(self, person_key):
        """给别人看的"你认识的人"摘要：要带上最近聊过什么，不能只有名字。"""
        rows = []
        for key, p in self.core.get("people", {}).items():
            if key == person_key:
                continue
            name = p.get("name") or key
            relation = self.relation_of(key)
            facts = (p.get("facts") or [])[-2:]

            bits = []
            # 优先用最近几小时的原文（最新鲜）
            live = self.recent_raw(f"ilink:{key}", self.cfg.get("recent_hours", 4))
            if live:
                user_lines = [str(r.get("text", "")) for r in live if r.get("role") == "user"]
                if user_lines:
                    last = user_lines[-1][:50]
                    bits.append(f"最近（{live[-1].get('ts','')[5:16]}）TA 跟你说过「{last}」")
            # 再补上更早的摘要
            episodes = (p.get("episodes") or [])[-1:]
            for ep in episodes:
                if ep.get("gist"):
                    bits.append(f"之前（{str(ep.get('to',''))[5:16]}）聊到：{ep['gist'][:60]}")
            if p.get("mood"):
                bits.append(f"最近{p['mood']}")
            bits.extend(facts)

            line = f"- {name}"
            if relation:
                line += f"（你的{'爸爸' if relation == '父亲' else '妈妈'}）"
            line += f"，好感度{p.get('affinity', 50)}"
            if bits:
                line += "：" + "；".join(bits)
            rows.append(line)

        def rank(r):
            m = re.search(r"好感度(\d+)", r)
            return -int(m.group(1)) if m else 0

        rows.sort(key=rank)
        return rows[:8]

    def recent_daily(self):
        days = max(1, int(self.cfg.get("recall_days", 3)))
        out = []
        for offset in range(days - 1, -1, -1):
            path = self.daily_dir / f"{(_now() - timedelta(days=offset)):%Y-%m-%d}.md"
            if path.exists():
                out.append(path.read_text(encoding="utf-8").strip())
        text = "\n\n".join(out)
        return text[-int(self.cfg["daily_max_chars"]) * days :]

    # ---------- daily consolidation ----------

    def todays_raw(self, date=None):
        day = date or _now().strftime("%Y-%m-%d")
        path = self.raw_dir / f"raw-{day}.jsonl"
        if not path.exists():
            return []
        rows = []
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return rows

    def write_daily(self, date, text):
        path = self.daily_dir / f"{date}.md"
        _atomic_write(path, f"# {date} 记忆\n\n{text.strip()[: self.cfg['daily_max_chars']]}\n")
        return path

    def apply_consolidation(self, result):
        """Merge one LLM extraction result into the core memory."""
        with LOCK:
            core = self._load_core()
            for fact in result.get("global_facts", [])[:8]:
                fact = _clamp(fact, 90)
                if fact and fact not in core["global"]["facts"]:
                    core["global"]["facts"].append(fact)
            core["global"]["facts"] = core["global"]["facts"][-20:]
            if result.get("style"):
                core["global"]["style"] = _clamp(result["style"], 200)

            people = core.setdefault("people", {})
            for entry in result.get("people", [])[:20]:
                key = str(entry.get("id") or entry.get("name") or "").strip()
                if not key:
                    continue
                person = people.setdefault(
                    key, {"name": entry.get("name") or key, "affinity": 50, "facts": []}
                )
                if entry.get("name"):
                    person["name"] = entry["name"]
                if entry.get("calls"):
                    person["calls"] = entry["calls"]
                if entry.get("mood"):
                    person["mood"] = entry["mood"]
                if entry.get("notes"):
                    person["notes"] = entry["notes"]
                if entry.get("affinity") is not None:
                    try:
                        person["affinity"] = max(0, min(100, int(entry["affinity"])))
                    except (TypeError, ValueError):
                        pass
                for fact in entry.get("new_facts", [])[:6]:
                    fact = _clamp(fact, 80)
                    if fact and fact not in person.setdefault("facts", []):
                        person["facts"].append(fact)
                person["facts"] = person.get("facts", [])[-12:]
            self.core = core
            self._save_core()
            return self.core

    def prune(self):
        with LOCK:
            keep = int(self.cfg.get("recall_days", 3))
            cutoff = (_now() - timedelta(days=keep)).date()
            for path in self.daily_dir.glob("*.md"):
                try:
                    day = datetime.strptime(path.stem, "%Y-%m-%d").date()
                except ValueError:
                    continue
                if day >= cutoff:
                    continue
                archive = self.archive_dir / f"{path.stem[:7]}.md"
                with open(archive, "a", encoding="utf-8") as fh:
                    fh.write("\n" + path.read_text(encoding="utf-8").strip() + "\n")
                path.unlink()

            raw_keep = int(self.cfg.get("raw_retention_days", 7))
            raw_cutoff = (_now() - timedelta(days=raw_keep)).date()
            for path in self.raw_dir.glob("raw-*.jsonl"):
                try:
                    day = datetime.strptime(path.stem[4:], "%Y-%m-%d").date()
                except ValueError:
                    continue
                if day < raw_cutoff:
                    path.unlink()

            for path in self.archive_dir.glob("*.md"):
                text = path.read_text(encoding="utf-8")
                limit = int(self.cfg["daily_max_chars"]) * 6
                if len(text) > limit:
                    _atomic_write(path, text[-limit:])
