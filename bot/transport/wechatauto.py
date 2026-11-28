import re
import threading

GROUP_SUFFIX = "@chatroom"
SENDER_PREFIX = re.compile(r"^(wxid_[0-9A-Za-z_-]+|.*@chatroom):\n")


def _attr(obj, name, default=None):
    value = getattr(obj, name, None)
    if value is None and isinstance(obj, dict):
        value = obj.get(name)
    return default if value is None else value


class WechatTransport:
    """Drives the local WeChat 4.x client: DB polling for reads, UIA for sends."""

    name = "wechatauto"

    def __init__(self, cfg, router):
        self.cfg = cfg["transport"]
        self.router = router
        self.wechat = None
        self.self_wxid = ""
        self.self_name = ""

    def _setup_identity(self):
        db = getattr(self.wechat, "_db", None)
        if db is not None:
            try:
                info = db.get_self_info() or {}
                self.self_wxid = info.get("username", "") or ""
                self.self_name = info.get("nickname", "") or ""
            except Exception:  # noqa: BLE001 - identity is nice-to-have
                pass

    def _is_for_me(self, text, chat):
        markers = [chat.nickname, self.self_name, self.cfg.get("name", "")]
        markers += list(self.cfg.get("alias") or [])
        return any(m and f"@{m}" in text for m in markers)

    def _normalize(self, raw_msg, chat):
        username = str(getattr(chat, "who", "") or "")
        nickname = str(getattr(chat, "nickname", "") or username)
        is_group = username.endswith(GROUP_SUFFIX)

        content = str(_attr(raw_msg, "content", "") or "")
        sender_id = str(_attr(raw_msg, "sender_wxid", "") or "")
        if is_group and content:
            content = SENDER_PREFIX.sub("", content)
        sender_name = str(_attr(raw_msg, "sender", "") or sender_id or username)

        return {
            "session_key": username,
            "chat_name": nickname,
            "is_group": is_group,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "text": content,
            "mentioned": is_group and self._is_for_me(content, chat),
        }

    def _on_message(self, raw_msg, chat):
        if str(_attr(raw_msg, "attr", "")) == "self":
            return
        msg = self._normalize(raw_msg, chat)
        if not msg["text"].strip() or msg["sender_id"] == self.self_wxid:
            return
        answer = self.router.handle(msg)
        if not answer:
            return
        if msg["is_group"]:
            answer = f"@{msg['sender_name']} {answer}"
        threading.Thread(target=self._send, args=(chat.who, answer), daemon=True).start()

    def _send(self, who, text):
        try:
            self.wechat.ChatWith(who)
            self.wechat.SendMsg(text)
        except Exception:  # noqa: BLE001 - a failed send must not stop listening
            pass

    def start(self):
        from wechatauto import WeChat

        self.wechat = WeChat()
        self._setup_identity()
        self.wechat.AddListenAll(self._on_message)
        threading.Thread(target=self.wechat.KeepRunning, daemon=True).start()
        return f"wechatauto (self={self.self_name or self.self_wxid})"

    def stop(self):
        try:
            self.wechat.RemoveListenAll()
        except Exception:  # noqa: BLE001
            pass
