"""One-off: read every sticker and record what it is, so she only sends fitting ones."""

import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import load_config
from bot.llm import LLM
from bot.stickers import STICKER_DIR

PROMPT = """这是一张微信表情包。请判断它的内容，输出严格 JSON：

{
  "desc": "一句话说清画面里是什么、表情/动作是什么、有没有文字，30字内",
  "mood": ["开心"],
  "scene": ["日常"],
  "has_text": true,
  "intensity": 2
}

mood 从这些里选 1~3 个：开心 委屈 生气 累了 撒娇 无语 震惊 疑惑 鼓励 晚安 亲昵
scene 从这些里选 1~2 个：日常 吃饭 学习 工作 吐槽 安慰 道别 打招呼 夸奖
has_text：画面里有明显中文文字就是 true
intensity：情绪强度 1~3，1 是平淡，3 是很夸张

只输出 JSON。"""


def tag_one(llm, f, model):
    data = f.read_bytes()
    if len(data) > 6 * 1024 * 1024:
        return f.name, None
    b64 = base64.b64encode(data).decode()
    try:
        result = llm.chat_json(
            [
                {"role": "system", "content": "只输出 JSON，不要解释。"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": PROMPT},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                },
            ],
            model=model,
            max_tokens=900,
        )
        return f.name, {
            "desc": str(result.get("desc", ""))[:60],
            "mood": [m for m in (result.get("mood") or []) if m][:3],
            "scene": [s for s in (result.get("scene") or []) if s][:2],
            "has_text": bool(result.get("has_text")),
            "intensity": int(result.get("intensity") or 2),
        }
    except Exception as exc:  # noqa: BLE001
        return f.name, {"error": str(exc)[:80]}


def main():
    from concurrent.futures import ThreadPoolExecutor, as_completed

    cfg = load_config()
    gw = cfg["gateway"]
    model = gw.get("summary_model") or gw["model"]
    plain = LLM(gw["base_url"], gw["model"], gw.get("api_key", ""), 90, model)

    files = sorted(p for p in STICKER_DIR.iterdir() if p.suffix.lower() in (".jpg", ".png"))
    tags = {}
    done = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(tag_one, plain, f, model): f for f in files}
        for fut in as_completed(futures):
            name, meta = fut.result()
            done += 1
            if meta and "error" not in meta:
                tags[name] = meta
                print(f"[{done}/{len(files)}] {name} -> {meta['desc']} | {meta['mood']}", flush=True)
            else:
                print(f"[{done}/{len(files)}] {name} 失败 {(meta or {}).get('error','')}", flush=True)

    out = STICKER_DIR / "tags.json"
    out.write_text(json.dumps(tags, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n完成 {len(tags)}/{len(files)}，写入 {out}")


if __name__ == "__main__":
    main()
