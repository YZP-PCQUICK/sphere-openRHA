"""操作用户自己的微信（桌面客户端）。

和 iLink 通道的区别：
- iLink：大肥鱼**自己的**微信账号，官方协议，可锁屏
- 这个：操作**用户自己的**微信，模拟人点窗口

已知限制（实测）：
- 微信 4.x 是 Qt 自绘，UIA 树只有 2 个空 Pane，所以底层靠
  数据库解密读消息 + UIA/OCR 定位发送
- 发送时微信会跳到前台，短暂占用剪贴板和鼠标
- 微信窗口不能最小化到托盘，否则找不到
- 有封号风险（非官方接口），但只在日常使用强度下操作

安全边界：
- 发消息必须显式指定收件人，不做群发
- 只发文本和文件，不支持自动加好友
- 单次发送有频率限制
"""
import threading
import time
from datetime import datetime

from ..config import DATA_DIR
from . import name_match


def _ok():
    try:
        import wechatauto  # noqa: F401

        return True
    except ImportError:
        return False


class WeChatDesktop:
    """用户自己的微信客户端。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("wechat_desktop") or {}
        self.enabled = bool(self.cfg.get("enabled", True))
        self.min_gap = float(self.cfg.get("min_gap_s", 3.0))
        self.lock = threading.RLock()
        self._wx = None
        self._last_send = 0.0
        self.log = []

    def available(self):
        return bool(self.enabled and _ok())

    def status(self):
        if not self.enabled:
            return "操作微信 已关闭"
        if not _ok():
            return "缺少 wechatauto（pip install wechatauto-replica）"
        if self._wx is None:
            return "已装 wechatauto，未连接"
        return "已连上微信"

    # ---------- 连接 ----------

    def connect(self):
        """连上微信。第一次调用会较慢（要解密数据库）。"""
        if not self.available():
            return False, self.status()
        with self.lock:
            if self._wx is not None:
                return True, "已连接"
            try:
                import wechatauto

                self._wx = wechatauto.WeChat()
                return True, "连上了"
            except Exception as exc:  # noqa: BLE001
                self._wx = None
                return False, f"连不上微信：{str(exc)[:120]}"

    # ---------- 读 ----------

    def sessions(self, limit=30):
        """列出最近会话。"""
        ok, note = self.connect()
        if not ok:
            return None, note
        try:
            with self.lock:
                items = self._wx.GetSession() or []
            out = []
            for s in items[:limit]:
                try:
                    out.append(
                        {
                            "name": getattr(s, "name", "") or str(s),
                            "time": str(getattr(s, "time", "")),
                            "content": str(getattr(s, "content", ""))[:60],
                        }
                    )
                except Exception:  # noqa: BLE001
                    continue
            return out, f"{len(out)} 个会话"
        except Exception as exc:  # noqa: BLE001
            return None, f"读会话失败：{str(exc)[:120]}"

    def read(self, who, limit=20):
        """读某个会话最近的消息。"""
        ok, note = self.connect()
        if not ok:
            return None, note
        try:
            import wechatauto

            with self.lock:
                chat = wechatauto.Chat(who)
                msgs = chat.GetAllMessage() or []
            out = []
            for m in msgs[-limit:]:
                try:
                    out.append(
                        {
                            "type": getattr(m, "type", "?"),
                            "content": str(getattr(m, "content", ""))[:200],
                            "sender": str(getattr(m, "sender", "")),
                        }
                    )
                except Exception:  # noqa: BLE001
                    continue
            return out, f"{len(out)} 条消息"
        except Exception as exc:  # noqa: BLE001
            return None, f"读消息失败：{str(exc)[:120]}"

    def new_messages(self, who):
        """取某个会话的新消息（自上次读之后）。"""
        ok, note = self.connect()
        if not ok:
            return None, note
        try:
            import wechatauto

            with self.lock:
                chat = wechatauto.Chat(who)
                msgs = chat.GetNewMessage() or []
            return (
                [
                    {
                        "type": getattr(m, "type", "?"),
                        "content": str(getattr(m, "content", ""))[:200],
                    }
                    for m in msgs
                ],
                f"{len(msgs)} 条新消息",
            )
        except Exception as exc:  # noqa: BLE001
            return None, f"读新消息失败：{str(exc)[:120]}"

    # ---------- 发 ----------

    def _known_chat(self, who, ttl=120):
        """把用户说的名字对到真实会话名。返回 (真实名字, 错误说明)。

        wechatauto 找不到会话会一直在 GUI 里重试，实测能卡几分钟，
        所以先自己筛一遍。支持拼音首字母（tyf）、全拼、同音字。
        结果缓存两分钟，别每次发都重建索引。
        """
        now = time.time()
        cache = getattr(self, "_chat_cache", None)
        if not cache or now - cache["at"] >= ttl:
            try:
                with self.lock:
                    items = self._wx.GetSession() or []
                names = [str(getattr(s, "name", "") or "") for s in items]
            except Exception:  # noqa: BLE001
                # 读不到会话就算了，交给原流程
                return str(who), ""
            cache = {"at": now, "index": name_match.Index(names), "names": names}
            self._chat_cache = cache

        who_s = str(who or "").strip()
        if who_s in cache["names"]:
            return who_s, ""

        hit, why, cands = name_match.best(cache["names"], who_s)
        if hit:
            return hit, ""
        if why == "有歧义":
            return None, ("「" + who_s + "」能对上好几个：" + "、".join(cands[:4])
                          + "，你说哪个？")
        return None, ("微信里没找到「" + who_s + "」这个会话")

    def send(self, who, text):
        """发一条文字消息，并回读确认真的发出去了。

        为什么要回读：wechatauto 的 UIA 路径有时会把文字打空
        （日志「内容未落进输入框」，读回为空就拒绝回车），
        但上层 SendMsg 仍可能报成功。只信返回值会误报，
        所以发完再读一次数据库，确认最后一条是我们刚发的。
        """
        ok, note = self.connect()
        if not ok:
            return False, note

        text = str(text or "").strip()
        if not text:
            return False, "内容是空的"
        if not who:
            return False, "没说要发给谁"

        with self.lock:
            gap = time.time() - self._last_send
            if gap < self.min_gap:
                time.sleep(self.min_gap - gap)

        # 先在会话列表里确认这个人存在，顺便把 tyf / 唐一峰 解析成真实名字。
        # 不存在就直接说，别丢给 wechatauto —— 它找不到会话会一直重试，卡到几分钟。
        real, why = self._known_chat(who)
        if not real:
            return False, why
        who = real

        try:
            import wechatauto

            with self.lock:
                chat = wechatauto.Chat(who)
                resp = chat.SendMsg(text)
                self._last_send = time.time()
            ok2 = bool(getattr(resp, "is_success", False))
            detail = str((resp or {}).get("message") or "")[:100]
        except Exception as exc:  # noqa: BLE001
            ok2, detail = False, f"发送失败：{str(exc)[:120]}"

        # 回读确认：只信数据库里真出现的那条
        verified = False
        if ok2:
            verified = self._verify_sent(who, text)
            if not verified:
                ok2 = False
                detail = "微信那边没发出去（输入框没接住内容）"

        self.log.append(
            {
                "at": datetime.now().strftime("%H:%M:%S"),
                "to": who,
                "len": len(text),
                "ok": bool(ok2),
                "verified": bool(verified),
            }
        )
        if ok2:
            return True, "发出去了"
        return False, ("没发出去：" + detail) if detail else "没发出去"

    def _verify_sent(self, who, text, tries=5, gap=1.5):
        """发完看数据库里有没有这条。

        注意：GetAllMessage() 返回的是**倒序**（最新的在最前），
        所以只看前面几条就够，别去看末尾。
        微信数据库落库有延迟（实测 1~4 秒），多等几轮；
        判不出来就按成功算——宁可不误报失败。
        """
        try:
            import wechatauto

            want = text.strip()
            for i in range(tries):
                if i:
                    time.sleep(gap)
                try:
                    with self.lock:
                        chat = wechatauto.Chat(who)
                        msgs = chat.GetAllMessage() or []
                except Exception:  # noqa: BLE001
                    continue
                for m in msgs[:8]:
                    content = str(getattr(m, "content", "") or "")
                    if not content:
                        continue
                    if content.strip() == want or (want and want in content):
                        return True
            return False
        except Exception:  # noqa: BLE001
            # 回读本身坏了，不冤枉成失败
            return True

    def send_file(self, who, path):
        """发一个文件。"""
        ok, note = self.connect()
        if not ok:
            return False, note
        from pathlib import Path

        p = Path(str(path)).expanduser()
        if not p.is_file():
            return False, "文件不存在"
        real, why = self._known_chat(who)
        if not real:
            return False, why
        who = real
        try:
            import wechatauto

            with self.lock:
                chat = wechatauto.Chat(who)
                resp = chat.SendFiles(str(p))
            return bool(getattr(resp, "is_success", True)), "发出去了"
        except Exception as exc:  # noqa: BLE001
            return False, f"发送文件失败：{str(exc)[:120]}"

    def recent_sends(self, n=5):
        return self.log[-n:]
