import json
import random
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..config import DATA_DIR, env_or


class WebhookTransport:
    """HTTP endpoint the chat channel posts to.

    Inbound  POST /message  ... -> {"reply": "..."} (synchronous)
    Outbound -> POST {transport.upstream} with the same envelope plus {"reply"}
    """

    name = "webhook"

    def __init__(self, cfg, router, outbox=None):
        self.cfg = cfg["transport"]
        self.router = router
        self.outbox = outbox
        self.token = env_or(self.cfg.get("token", ""), "BOT_TOKEN")
        self.upstream = self.cfg.get("upstream") or ""
        self.server = None
        self._pending_images = {}
        self.known_names = {}
        # key 必须是**微信 ID**，不是人物键（father/mother）：
        # 通道拿到的 from 是 o9cq80-xxx@im.wechat，用人物键去查永远查不到，
        # 结果所有人在通道里都显示成「微信朋友」——之前发文件/发消息
        # 报"微信里没找到「微信朋友」这个会话"就是这原因。
        for pid, entry in (cfg["bot"].get("identities") or {}).items():
            name = entry.get("name") or ""
            for key in ("wechat", "qq", "wecom"):
                wx = str(entry.get(key) or "").strip()
                if wx and name:
                    self.known_names[wx] = name
        # 没配 identities 的退回 profiles（至少有个名字可用）
        if not self.known_names:
            for pid, profile in (cfg["bot"].get("profiles") or {}).items():
                if profile.get("name"):
                    self.known_names[pid] = profile["name"]

    def queue_image(self, person_id, payload):
        """把这次要发的表情包暂存起来，随回复一起返回给通道。"""
        self._pending_images[person_id] = payload

    def take_pending_image(self, person_id):
        return self._pending_images.pop(person_id, None)

    def _authorized(self, headers):
        if not self.token:
            return True
        return headers.get("X-Bot-Token") == self.token

    def _forward(self, payload):
        if not self.upstream:
            return
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.upstream, data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            urllib.request.urlopen(req, timeout=15).read()
        except Exception:  # noqa: BLE001 - outbound failure must not kill the loop
            pass

    def start(self):
        transport = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, code, payload):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.startswith("/health"):
                    self._json(200, {"ok": True})
                elif self.path.startswith("/names"):
                    self._json(200, {"names": transport.known_names})
                elif self.path.startswith("/outbox"):
                    if not transport._authorized(self.headers):
                        self._json(401, {"error": "unauthorized"})
                        return
                    # 支持 ?limit=N：积压时通道要一次多看几条，
                    # 否则最老的那批永远排不进固定窗口。
                    limit = None
                    if "?" in self.path:
                        from urllib.parse import parse_qs

                        qs = parse_qs(self.path.split("?", 1)[1])
                        try:
                            limit = int((qs.get("limit") or [""])[0])
                        except (TypeError, ValueError):
                            limit = None
                    items = (
                        transport.outbox.items(limit)
                        if transport.outbox else []
                    )
                    self._json(200, {"items": items})
                else:
                    self._json(404, {"error": "not found"})

            def do_POST(self):
                if not transport._authorized(self.headers):
                    self._json(401, {"error": "unauthorized"})
                    return
                if self.path.startswith("/outbox/ack"):
                    # 通道确认这些消息已经送达，服务端从队列里删掉。
                    # 不做这个的话队列只增不减，涨到上限会把没发的挤掉。
                    try:
                        n = int(self.headers.get("Content-Length") or 0)
                        raw = self.rfile.read(n) if n else b"{}"
                        body = json.loads(raw.decode("utf-8") or "{}")
                        ids = body.get("ids") or []
                        removed = (
                            transport.outbox.ack(ids) if transport.outbox else 0
                        )
                        self._json(200, {"ok": True, "removed": removed})
                    except Exception as exc:  # noqa: BLE001
                        self._json(400, {"error": str(exc)[:120]})
                    return
                if self.path not in ("/message", "/"):
                    self._json(404, {"error": "not found"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    msg = json.loads(self.rfile.read(length).decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "bad json"})
                    return
                missing = [k for k in ("session_key", "sender_id", "text") if k not in msg]
                if missing:
                    self._json(400, {"error": f"missing {missing}"})
                    return
                msg.setdefault("sender_name", msg["sender_id"])
                msg.setdefault("chat_name", msg["session_key"])
                msg.setdefault("is_group", False)
                msg.setdefault("mentioned", False)

                try:
                    answer = transport.router.handle(msg) or ""
                except Exception as exc:  # noqa: BLE001 - report instead of hanging the caller
                    # 500 不能只回给调用方，本地也得留一份，否则事后无从查起
                    try:
                        import traceback

                        with open(DATA_DIR / "errors.log", "a", encoding="utf-8") as fh:
                            fh.write(
                                "\n=== " + str(msg.get("text", ""))[:80] + " ===\n"
                            )
                            fh.write(traceback.format_exc())
                    except Exception:  # noqa: BLE001
                        pass
                    self._json(500, {"error": str(exc)[:200], "reply": ""})
                    return
                # 同一条消息里带上的表情包，由通道层立刻跟着文字发出
                pending = transport.take_pending_image(msg["sender_id"])
                payload = {"ok": True, "reply": answer}
                if pending:
                    payload["image"] = pending
                transport._forward({**msg, "reply": answer})
                self._json(200, payload)

        self.server = ThreadingHTTPServer((self.cfg["host"], int(self.cfg["port"])), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address

    def stop(self):
        if self.server:
            self.server.shutdown()


class MomentScheduler(threading.Thread):
    """Drafts one Moment a day at a randomized evening hour."""

    def __init__(self, cfg, engine, out_dir):
        super().__init__(daemon=True)
        self.cfg = cfg["bot"].get("moments") or {}
        self.engine = engine
        self.out_dir = out_dir
        self.last = None
        self._stop = threading.Event()

    def _next_run(self):
        start, end = self.cfg.get("window", ["19:30", "23:10"])
        now = datetime.now()
        sh, sm = (int(x) for x in start.split(":"))
        eh, em = (int(x) for x in end.split(":"))
        lo = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
        hi = now.replace(hour=eh, minute=em, second=0, microsecond=0)
        target = lo + (hi - lo) * random.random()
        if target <= now:
            target += timedelta(days=1)
        return target

    def run(self):
        while not self._stop.is_set():
            target = self._next_run()
            while not self._stop.is_set() and datetime.now() < target:
                self._stop.wait(min((target - datetime.now()).total_seconds(), 60))
            if self._stop.is_set():
                break
            try:
                text = self.engine.draft_moment()
                self.out_dir.mkdir(parents=True, exist_ok=True)
                path = self.out_dir / f"{datetime.now():%Y-%m-%d}.txt"
                path.write_text(text, encoding="utf-8")
                self.last = {"at": datetime.now().strftime("%Y-%m-%d %H:%M"), "text": text}
            except Exception as exc:  # noqa: BLE001 - never kill the loop
                self.last = {"at": datetime.now().strftime("%Y-%m-%d %H:%M"), "error": str(exc)}
            time.sleep(90)

    def stop(self):
        self._stop.set()
