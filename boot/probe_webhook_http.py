"""Webhook 传输层：**真起 HTTP 服务、真发请求**。

`transport/webhook.py` 是微信通道和机器人之间的接口：
通道 POST 一条消息进来，机器人回 {"reply": ...}；机器人主动发的话
走 /outbox 让通道来取。

之前这块覆盖率只有 25%，因为它要真起服务。这里用一个假 router
（只回固定的话）把服务跑起来，然后：
  - GET  /health           探活
  - GET  /outbox           拿待发消息（要鉴权）
  - POST /outbox/ack       确认已发
  - GET  /names            查人名映射
  - POST /message          收一条用户消息
  - 鉴权失败要 401
  - 不存在的路径要 404

**全部绑在 127.0.0.1 的随机端口上，不对外。**

用法：
    python boot/probe_webhook_http.py
"""

import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS = [0]
FAIL = []
CUR = ["?"]


def check(cond, what):
    if cond:
        PASS[0] += 1
    else:
        FAIL.append(f"{CUR[0]} :: {what}")
        print(f"  ❌ {what}")


def eq(got, want, what=""):
    check(got == want, f"{what} got={got!r} want={want!r}")


class FakeRouter:
    """假的 router：只回一句固定的话，记录收到了什么。"""

    def __init__(self):
        self.got = []

    def handle(self, msg):
        self.got.append(msg)
        return f"收到：{msg.get('text', '')}"


class FakeOutbox:
    def __init__(self):
        self.items_list = []

    def put(self, acct, to, text, **kw):
        self.items_list.append({
            "id": "i%d" % len(self.items_list),
            "account": acct, "to": to, "text": text, **kw,
        })

    def items(self, limit=None):
        return self.items_list[:limit] if limit else list(self.items_list)

    def ack(self, ids):
        self.items_list = [i for i in self.items_list
                           if i.get("id") not in set(ids)]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http_get(port, path, headers=None, timeout=5):
    req = urllib.request.Request(
        "http://127.0.0.1:%d%s" % (port, path), headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)


def http_post(port, path, payload, headers=None, timeout=10):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(
        "http://127.0.0.1:%d%s" % (port, path), data=body, headers=h,
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)


def main():
    from bot.config import load_config
    from bot.transport.webhook import WebhookTransport

    cfg = load_config()
    port = free_port()
    cfg = dict(cfg)
    cfg["transport"] = dict(cfg.get("transport") or {})
    cfg["transport"]["port"] = port
    cfg["transport"]["host"] = "127.0.0.1"
    cfg["transport"]["token"] = "testtoken123"

    router = FakeRouter()
    outbox = FakeOutbox()

    t = WebhookTransport(cfg, router=router, outbox=outbox)
    # 强制改端口（构造可能从 cfg 读别的键）
    t.cfg = dict(t.cfg)
    t.cfg["port"] = port
    t.cfg["host"] = "127.0.0.1"

    try:
        t.start()
    except Exception as exc:  # noqa: BLE001
        print("❌ start 失败：%s: %s" % (type(exc).__name__, exc))
        return 1

    # 等端口起来
    up = False
    for _ in range(40):
        s, _b = http_get(port, "/health")
        if s == 200:
            up = True
            break
        time.sleep(0.25)
    if not up:
        print("❌ 服务没起来（端口 %d）" % port)
        try:
            t.stop()
        except Exception:  # noqa: BLE001
            pass
        return 1
    print("  服务已启动：127.0.0.1:%d" % port)

    try:
        # ---------- /health ----------
        CUR[0] = "/health"
        s, body = http_get(port, "/health")
        eq(s, 200, "/health 返回 200")
        try:
            check(json.loads(body).get("ok") is True, "/health 回 ok=true")
        except ValueError:
            check(False, "/health 返回的不是 JSON：%r" % body[:60])

        # ---------- /names ----------
        CUR[0] = "/names"
        s, body = http_get(port, "/names")
        eq(s, 200, "/names 返回 200")
        try:
            check(isinstance(json.loads(body).get("names"), dict),
                  "/names 返回 names dict")
        except ValueError:
            check(False, "/names 不是 JSON")

        # ---------- /outbox 鉴权 ----------
        CUR[0] = "/outbox 鉴权"
        s, _b = http_get(port, "/outbox")
        eq(s, 401, "没 token 时 /outbox 返回 401")

        s, _b = http_get(port, "/outbox",
                         headers={"X-Bot-Token": "wrong"})
        eq(s, 401, "错 token 返回 401")

        s, body = http_get(port, "/outbox",
                           headers={"X-Bot-Token": "testtoken123"})
        eq(s, 200, "对 token 返回 200")
        try:
            arr = json.loads(body).get("items")
            check(isinstance(arr, list), "/outbox 返回 items 列表")
            eq(len(arr), 0, "空队列返回空列表")
        except ValueError:
            check(False, "/outbox 不是 JSON")

        # 有消息时能取到
        outbox.put("acc1", "u1", "你好")
        outbox.put("acc1", "u2", "第二条")
        _s, body = http_get(port, "/outbox",
                            headers={"X-Bot-Token": "testtoken123"})
        arr = json.loads(body).get("items") or []
        eq(len(arr), 2, "两条消息都取到了")
        if arr:
            eq(arr[0].get("text"), "你好", "内容正确")

        # ?limit=1
        _s, body = http_get(port, "/outbox?limit=1",
                            headers={"X-Bot-Token": "testtoken123"})
        arr = json.loads(body).get("items") or []
        eq(len(arr), 1, "limit=1 只返回一条")

        # ---------- /outbox/ack ----------
        CUR[0] = "/outbox/ack"
        s, _b = http_post(port, "/outbox/ack", {"ids": ["i0"]})
        eq(s, 401, "没 token 的 ack 返回 401")

        s, _b = http_post(port, "/outbox/ack", {"ids": ["i0"]},
                          headers={"X-Bot-Token": "testtoken123"})
        check(s == 200, "带 token 的 ack 返回 %d" % s)
        left = outbox.items()
        check(len(left) == 1, "ack 后队列只剩一条（%d）" % len(left))
        if left:
            eq(left[0].get("text"), "第二条", "剩下的是第二条")

        # 空 ids 不该崩
        s, _b = http_post(port, "/outbox/ack", {"ids": []},
                          headers={"X-Bot-Token": "testtoken123"})
        check(s in (200, 400), "空 ids 返回 %d" % s)

        # ---------- /message ----------
        CUR[0] = "/message"
        s, _b = http_post(port, "/message",
                          {"session_key": "s1", "sender_id": "u1",
                           "text": "hi"})
        eq(s, 401, "没 token 的 /message 返回 401")

        s, body = http_post(
            port, "/message",
            # **必填三个字段**：session_key / sender_id / text
            {"session_key": "s1", "sender_id": "u1",
             "sender_name": "主人", "text": "帮我建个房子"},
            headers={"X-Bot-Token": "testtoken123"})
        check(s == 200, "/message 返回 200（得到 %d）" % s)
        try:
            rep = json.loads(body).get("reply")
            check(bool(rep), "/message 带回 reply（%r）" % str(rep)[:40])
        except ValueError:
            check(False, "/message 不是 JSON：%r" % body[:60])
        check(len(router.got) >= 1, "router.handle 被调到了")
        if router.got:
            eq(router.got[-1].get("text"), "帮我建个房子", "原话传对了")

        # 缺字段：应返回 400 并说明缺什么
        s, body = http_post(port, "/message", {"text": "只有文本"},
                            headers={"X-Bot-Token": "testtoken123"})
        check(s == 400, "缺字段返回 400（得到 %d）" % s)
        check("missing" in body, "报错里说明缺了什么（%r）" % body[:60])

        # 坏 JSON
        req = urllib.request.Request(
            "http://127.0.0.1:%d/message" % port,
            data=b"not json",
            headers={"Content-Type": "application/json",
                     "X-Bot-Token": "testtoken123"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        except Exception:  # noqa: BLE001
            code = 0
        check(code in (200, 400, 500), "坏 JSON 返回 %d" % code)

        # ---------- 404 ----------
        CUR[0] = "404"
        # **路径要用 ASCII。** 中文路径 urllib 拼 URL 时可能编码失败，
        # 拿到的 status 是 0（连接错误），看起来像"服务挂了"。
        s, _b = http_get(port, "/no_such_path_xyz")
        eq(s, 404, "未知路径返回 404")

    finally:
        try:
            t.stop()
        except Exception:  # noqa: BLE001
            pass

    print("\n" + "=" * 60)
    print(f"通过 {PASS[0]}，失败 {len(FAIL)}")
    if FAIL:
        print("\n失败明细：")
        for f in FAIL[:30]:
            print("  " + f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
