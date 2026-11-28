"""操作用户自己的 QQ（通过 NapCat 的 OneBot 接口）。

和 WeChatDesktop 的区别：
- 微信：模拟点窗口（Qt 自绘，只能这么干）
- QQ：QQNT 是 Electron，NapCat 注入后提供标准 OneBot HTTP API，
  不用抢焦点、不用 OCR，锁屏也能用

依赖：
- QQNT + NapCat.Shell（D:\\software\\napcat\\unpacked）
- NapCat 暴露 HTTP 服务端在 127.0.0.1:3000

安全边界：
- 只发文本/图片，不做群发
- 发送有频率限制
- 只连本机，不监听外网
"""
import json
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

from . import name_match


class QQDesktop:
    """用户自己的 QQ。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("qq_desktop") or {}
        self.enabled = bool(self.cfg.get("enabled", True))
        self.base = str(self.cfg.get("api") or "http://127.0.0.1:3000").rstrip("/")
        self.token = str(self.cfg.get("token") or "")
        self.uin = str(self.cfg.get("uin") or "")
        self.min_gap = float(self.cfg.get("min_gap_s", 2.0))
        self.lock = threading.RLock()
        self._last_send = 0.0
        self._friends = {}
        self.log = []

    # ---------- 底层 ----------

    def _call(self, action, **params):
        """调 OneBot 接口。返回 (ok, data_or_error)。"""
        url = self.base + "/" + action
        body = json.dumps(params, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                payload = json.loads(r.read().decode("utf-8"))
        except urllib.error.URLError as exc:
            return False, "连不上 NapCat（QQ 没开或没登录？）：" + str(exc)[:120]
        except Exception as exc:  # noqa: BLE001
            return False, "调用失败：" + str(exc)[:120]

        if payload.get("status") == "failed" or payload.get("retcode") not in (0, None):
            return False, str(payload.get("message") or payload.get("wording") or payload)[:150]
        return True, payload.get("data")

    # ---------- 状态 ----------

    def available(self):
        return bool(self.enabled)

    def status(self):
        if not self.enabled:
            return "操作 QQ 已关闭"
        ok, data = self._call("get_login_info")
        if not ok:
            return str(data)[:80]
        if isinstance(data, dict):
            return "已连上 QQ " + str(data.get("user_id") or "")
        return "已连上 QQ"

    def me(self):
        ok, data = self._call("get_login_info")
        if not ok:
            return None, data
        return data, ""

    # ---------- 联系人 ----------

    def friends(self, limit=200):
        """好友列表（带缓存）。"""
        with self.lock:
            if self._friends:
                return list(self._friends.values())[:limit], "缓存"
        ok, data = self._call("get_friend_list")
        if not ok:
            return None, data
        out = []
        for f in (data or []):
            if not isinstance(f, dict):
                continue
            name = str(f.get("remark") or f.get("nickname") or "")
            uid = f.get("user_id")
            if not name or uid is None:
                continue
            self._friends[name] = {"name": name, "id": str(uid),
                                   "nickname": str(f.get("nickname") or "")}
            out.append(self._friends[name])
        return out[:limit], f"{len(out)} 个好友"

    def groups(self, limit=100):
        ok, data = self._call("get_group_list")
        if not ok:
            return None, data
        out = []
        for g in (data or []):
            if not isinstance(g, dict):
                continue
            out.append({
                "name": str(g.get("group_name") or ""),
                "id": str(g.get("group_id") or ""),
            })
        return out[:limit], f"{len(out)} 个群"

    def resolve(self, who):
        """把名字换成 user_id / group_id。返回 (kind, id, 错误)."""
        who = str(who or "").strip()
        if not who:
            return None, None, "没说发给谁"
        if who.isdigit():
            return "private", who, ""

        self.friends()
        if who in self._friends:
            return "private", self._friends[who]["id"], ""

        # 先按真实名字精确对上，再走模糊（tyf -> 唐义峰）
        hit, why, cands = name_match.best(list(self._friends), who)
        if hit:
            return "private", self._friends[hit]["id"], ""

        # 群
        gs, _ = self.groups()
        for g in (gs or []):
            if who == g["id"]:
                return "group", g["id"], ""
        if gs:
            ghit, _, gcands = name_match.best([g["name"] for g in gs], who)
            if ghit:
                gid = next((g["id"] for g in gs if g["name"] == ghit), None)
                if gid:
                    return "group", gid, ""
            cands = list(cands) + list(gcands)

        if why == "有歧义":
            return None, None, ("「" + who + "」能对上好几个：" + "、".join(cands[:4])
                                + "，你说哪个？")
        return None, None, "QQ 里没找到「" + who + "」这个人或群"

    # ---------- 读 ----------

    def sessions(self, limit=20):
        """最近会话。OneBot 没有直接接口，用好友列表顶上。"""
        items, note = self.friends(limit)
        if items is None:
            return None, note
        return (
            [{"name": it["name"], "content": it["nickname"] or "-"} for it in items],
            f"{len(items)} 个好友（OneBot 不提供最近会话）",
        )

    def read(self, who, limit=20):
        """读某人最近的消息。

        OneBot 正向上报是推送式的，想拉历史得调 get_friend_msg_history
        （部分版本支持）。不支持就只能靠监听缓存。
        """
        kind, tid, err = self.resolve(who)
        if not kind:
            return None, err
        if kind == "group":
            ok, data = self._call("get_group_msg_history",
                                  group_id=int(tid), count=limit)
        else:
            ok, data = self._call("get_friend_msg_history",
                                  user_id=int(tid), count=limit)
        if ok:
            msgs = (data or {}).get("messages") or []
            return self._norm(msgs)[-limit:], f"{len(msgs)} 条"

        # 回退到本地缓存
        with self.lock:
            cached = list(self._cache.get(tid, []))
        if cached:
            return cached[-limit:], f"{len(cached)} 条（缓存）"
        return None, "拉不到历史消息：" + str(data)[:100]

    _cache = {}

    def _norm(self, msgs):
        out = []
        for m in (msgs or []):
            try:
                sender = m.get("sender") or {}
                out.append({
                    "type": "msg",
                    "sender": str(sender.get("nickname") or sender.get("card") or ""),
                    "content": self._text(m.get("message")),
                })
            except Exception:  # noqa: BLE001
                continue
        return out

    @staticmethod
    def _text(message):
        """把 OneBot 消息段转成纯文本。"""
        if isinstance(message, str):
            return message
        parts = []
        for seg in (message or []):
            if not isinstance(seg, dict):
                continue
            t = seg.get("type")
            d = seg.get("data") or {}
            if t == "text":
                parts.append(str(d.get("text") or ""))
            elif t == "image":
                parts.append("[图片]")
            elif t == "face":
                parts.append("[表情]")
            elif t == "at":
                parts.append("@" + str(d.get("qq") or ""))
            elif t == "file":
                parts.append("[文件 " + str(d.get("name") or "") + "]")
        return "".join(parts)

    def new_messages(self, since_ts=0):
        """NapCat 推来的消息（需要配合上报）。目前用缓存。"""
        with self.lock:
            rows = [m for m in self._inbox if m.get("ts", 0) > since_ts]
        return rows, f"{len(rows)} 条"

    _inbox = []

    def feed(self, event):
        """外部把 NapCat 上报的消息喂进来。"""
        try:
            uid = str(event.get("user_id") or event.get("group_id") or "")
            row = {
                "ts": time.time(),
                "who": uid,
                "sender": str((event.get("sender") or {}).get("nickname") or ""),
                "content": self._text(event.get("message")),
            }
            with self.lock:
                self._inbox.append(row)
                self._cache.setdefault(uid, []).append(
                    {"type": "msg", "sender": row["sender"],
                     "content": row["content"]})
                if len(self._inbox) > 300:
                    del self._inbox[:-300]
        except Exception:  # noqa: BLE001
            pass

    # ---------- 发 ----------

    def send(self, who, text):
        """发一条文字消息。"""
        kind, tid, err = self.resolve(who)
        if not kind:
            return False, err
        text = str(text or "").strip()
        if not text:
            return False, "内容是空的"

        with self.lock:
            gap = time.time() - self._last_send
            if gap < self.min_gap:
                time.sleep(self.min_gap - gap)

        if kind == "group":
            ok, data = self._call("send_group_msg",
                                  group_id=int(tid),
                                  message=[{"type": "text", "data": {"text": text}}])
        else:
            ok, data = self._call("send_private_msg",
                                  user_id=int(tid),
                                  message=[{"type": "text", "data": {"text": text}}])

        with self.lock:
            self._last_send = time.time()
        self.log.append({
            "at": datetime.now().strftime("%H:%M:%S"),
            "to": who, "len": len(text), "ok": bool(ok),
        })
        if not ok:
            return False, "没发出去：" + str(data)[:120]
        return True, "发给《" + who + "》了"

    def send_file(self, who, path):
        """发图片或文件。"""
        from pathlib import Path

        kind, tid, err = self.resolve(who)
        if not kind:
            return False, err
        p = Path(str(path)).expanduser()
        if not p.is_file():
            return False, "文件不存在"

        seg = ({"type": "image",
                "data": {"file": "file:///" + str(p).replace(chr(92), "/")}}
               if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".webp")
               else {"type": "file",
                     "data": {"file": "file:///" + str(p).replace(chr(92), "/"),
                              "name": p.name}})
        if kind == "group":
            ok, data = self._call("send_group_msg", group_id=int(tid), message=[seg])
        else:
            ok, data = self._call("send_private_msg", user_id=int(tid), message=[seg])
        return bool(ok), ("发出去了" if ok else "没发出去：" + str(data)[:120])

    def recent_sends(self, n=5):
        return self.log[-n:]
