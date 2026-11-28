"""发一封带内嵌二维码的 HTML 邮件。

由 rescue.mjs 调用：参数通过环境变量 MAIL_PAYLOAD 传 JSON，
避免命令行转义中文和引号的麻烦。

为什么用 CID 内联图片而不是附件：
附件要点开才能看到，手机上还经常被折叠。做成 HTML 里内嵌的 <img>，
打开邮件直接就是二维码，拿手机对着屏幕就能扫。

注意：很多邮箱客户端默认**不加载远程图片**，所以不能用
<img src="http://...">。CID（Content-ID）引用的是邮件自身的
MIME 部件，算本地资源，不会被拦。
"""
import json
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import formataddr

# 二维码在邮件正文里显示多大（像素）。太大手机上要缩放，太小扫不出来。
_QR_DISPLAY_PX = 320


def _html_body(payload, has_image):
    """生成 HTML 正文。没有图就退回纯文本排版。"""
    title = payload.get("subject") or "机器人通知"
    body = (payload.get("body") or "").strip()
    link = (payload.get("link") or "").strip()

    # 正文里的换行转成 <br>，但要先转义 HTML 特殊字符
    safe_body = (
        body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    ).replace("\n", "<br>")

    parts = [
        '<div style="font-family:-apple-system,BlinkMacSystemFont,'
        "'Segoe UI','Microsoft YaHei',sans-serif;"
        'max-width:520px;margin:0 auto;padding:24px;color:#222;">',
        f'<h2 style="font-size:18px;margin:0 0 16px;color:#111;">{title}</h2>',
        f'<p style="font-size:14px;line-height:1.7;margin:0 0 20px;color:#444;">{safe_body}</p>',
    ]

    if has_image:
        parts.append(
            '<div style="text-align:center;margin:24px 0;">'
            f'<img src="cid:qrcode" width="{_QR_DISPLAY_PX}" '
            'style="width:100%;max-width:320px;height:auto;'
            'border:1px solid #e5e5e5;border-radius:8px;padding:8px;'
            'background:#fff;" alt="登录二维码">'
            "</div>"
        )
        parts.append(
            '<p style="font-size:13px;color:#666;text-align:center;margin:0 0 20px;">'
            "用手机微信扫描上方二维码，然后点确认</p>"
        )

    if link:
        safe_link = link.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        parts.append(
            '<p style="font-size:12px;color:#888;line-height:1.6;'
            'margin:20px 0 0;padding-top:16px;border-top:1px solid #eee;">'
            "二维码扫不开的话，复制这个链接在微信里打开：<br>"
            f'<span style="word-break:break-all;color:#576b95;">{safe_link}</span></p>'
        )

    parts.append(
        '<p style="font-size:12px;color:#aaa;margin:16px 0 0;">'
        "— openRHA 自动通知</p></div>"
    )
    return "".join(parts)


def send(payload):
    msg = EmailMessage()
    subject = payload.get("subject") or "机器人通知"
    msg["Subject"] = subject
    msg["From"] = formataddr(("openRHA", payload["user"]))
    msg["To"] = payload["to"]

    image = payload.get("image") or ""
    has_image = bool(image and os.path.isfile(image))

    text = payload.get("body") or ""
    link = payload.get("link") or ""
    if link:
        text = f"{text}\n\n二维码链接：\n{link}"

    # 纯文本版本：给不认 HTML 的客户端兜底
    msg.set_content(text)
    # HTML 版本：主要展示形态
    msg.add_alternative(_html_body(payload, has_image), subtype="html")

    if has_image:
        try:
            with open(image, "rb") as fh:
                data = fh.read()
            # CID 内联：邮件客户端会把它当作正文的一部分加载，
            # 不依赖网络，也不会触发"是否显示图片"的拦截。
            msg.get_payload()[1].add_related(
                data,
                maintype="image",
                subtype="png",
                cid="qrcode",
                filename="qrcode.png",
            )
        except OSError:
            pass

    host = payload["host"]
    port = int(payload.get("port") or 465)
    user = payload["user"]
    password = payload.get("password") or ""

    if payload.get("ssl", True):
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=25) as s:
            if password:
                s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=25) as s:
            s.ehlo()
            try:
                s.starttls(context=ssl.create_default_context())
                s.ehlo()
            except smtplib.SMTPException:
                pass
            if password:
                s.login(user, password)
            s.send_message(msg)


def main():
    raw = os.environ.get("MAIL_PAYLOAD") or ""
    if not raw:
        print("缺少 MAIL_PAYLOAD", file=sys.stderr)
        return 1
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        print(f"MAIL_PAYLOAD 不是合法 JSON：{exc}", file=sys.stderr)
        return 1

    missing = [k for k in ("host", "user", "to") if not payload.get(k)]
    if missing:
        print(f"缺少字段：{missing}", file=sys.stderr)
        return 1

    try:
        send(payload)
        return 0
    except Exception as exc:  # noqa: BLE001 - 调用方只看退出码
        print(f"发送失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
