"""读 Claude Code 的会话记录，取出对话正文。

## 为什么单独做

Claude Code 把每次会话存成
`~/.claude/projects/<项目名>/<sessionId>.jsonl`，一行一个事件。
文件很大（实测有单文件 81MB），而且大部分行是
`file-history-snapshot` / `attachment` / `queue-operation`
这类与对话无关的东西——直接 `read_file` 要么超体积上限，
要么把一坨原始 JSON 端给用户。

实测事故：用户问"那三个任务分别是什么"，机器人执行了一条
`Get-ChildItem | Select-Object FullName,Length,LastWriteTime`，
把 PowerShell 的格式化 JSON 原样发进了微信。

## 格式（实测 2026-11）

```
{"type":"user","message":{"role":"user","content":[
    {"type":"text","text":"..."}, {"type":"image",...}]}, "timestamp":...}
{"type":"assistant","message":{"role":"assistant","content":[
    {"type":"thinking","thinking":"..."}, {"type":"text","text":"..."},
    {"type":"tool_use","name":"Bash",...}]}, "timestamp":...}
```

正文只取 `text` 块。`thinking` 是模型的内心独白，不发给用户；
`tool_use` 是工具调用，也不是对话内容。
"""

import json
from datetime import datetime
from pathlib import Path

CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"

# 一条消息最多留这么多字，避免整段代码把微信刷屏
MAX_MSG_CHARS = 1200


def _blocks_text(msg):
    """从 message.content 里取纯文本，跳过 thinking / tool_use。"""
    content = (msg or {}).get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = []
    for blk in content:
        if not isinstance(blk, dict):
            continue
        if blk.get("type") != "text":
            continue
        t = str(blk.get("text") or "").strip()
        if t:
            parts.append(t)
    return "\n".join(parts).strip()


def _ts(row):
    raw = str(row.get("timestamp") or "")
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).strftime("%m-%d %H:%M")
    except ValueError:
        return raw[:16]


def session_turns(path, roles=("user", "assistant"), limit=None):
    """按顺序取出一个会话里的对话。返回 [{role, at, text}]。"""
    rows = []
    p = Path(str(path or "")).expanduser()
    if not p.is_file():
        return rows
    with p.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            t = d.get("type")
            if t not in roles:
                continue
            text = _blocks_text(d.get("message"))
            if not text:
                continue
            # 工具结果也标成 user，但它们是 <tool_result> 之类的回灌内容，
            # 不是用户真说的话。用 origin / promptSource 认不出来，
            # 这里按"有没有 toolUseResult 字段"排除。
            if t == "user" and d.get("toolUseResult") is not None:
                continue
            rows.append({
                "role": t,
                "at": _ts(d),
                "text": text[:MAX_MSG_CHARS],
                "sidechain": bool(d.get("isSidechain")),
            })
            if limit and len(rows) >= limit:
                break
    return rows


def list_sessions(project=None, with_title=True):
    """列出会话。返回 [{id, title, path, mtime, size, turns}]，按时间倒序。

    `project` 不给时扫**所有项目子目录**——用户不会记得项目目录叫什么，
    只会说"那几个任务"。
    """
    root = CLAUDE_PROJECTS
    if project:
        root = root / str(project)
    out = []
    if not root.is_dir():
        return out
    pattern = root.glob("*.jsonl") if project else root.glob("*/*.jsonl")
    for f in pattern:
        if f.name.endswith(".desktop-released.json"):
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        item = {
            "id": f.stem,
            "path": str(f),
            "project": f.parent.name,
            "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M"),
            "_mtime": st.st_mtime,
            "size": st.st_size,
            "title": "",
        }
        if with_title:
            item["title"] = _read_title(f)
        out.append(item)
    out.sort(key=lambda x: x["_mtime"], reverse=True)
    return out


def _read_title(path):
    """会话标题藏在第一行的 customTitle / 最早的 user 消息里。"""
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as fh:
            for _ in range(40):
                line = fh.readline()
                if not line:
                    break
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") == "custom-title":
                    t = str(d.get("customTitle") or "").strip()
                    if t:
                        return t
                if d.get("type") == "user":
                    t = _blocks_text(d.get("message"))
                    if t:
                        return t.replace("\n", " ")[:60]
    except OSError:
        pass
    return ""


def render_turns(rows, header=""):
    """把对话渲染成给微信看的纯文本。"""
    if not rows:
        return ""
    lines = []
    if header:
        lines.append(header)
    for r in rows:
        who = "我" if r["role"] == "user" else "Claude"
        at = f"[{r['at']}] " if r.get("at") else ""
        body = r["text"].strip()
        if len(body) > 300:
            body = body[:300] + "……"
        lines.append(f"{at}{who}：{body}")
    return "\n".join(lines)
