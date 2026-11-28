"""三种风格走**真实链路**再建一遍。

手写的 spec 只能证明"形状库做得到"，不能证明"主控写得出来"。
线上用户看到的是主控的输出，所以必须让 LLM 自己写这三句话，
再走 _validate → fix_face → separate → 渲染的完整链路。

    python boot/probe_ref_styles.py
    python boot/probe_ref_styles.py --repeat=2
"""
import json
import re
import sys
import time
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import load_config              # noqa: E402
from bot.controller import Controller           # noqa: E402
from bot.llm import LLM                         # noqa: E402
from bot.router import _scan_json_object        # noqa: E402
from bot.senses.blender import Blender          # noqa: E402
from bot.senses.blender_shapes import SHAPES, normalize_kind  # noqa: E402

DEVICES = [
    ("分层叶片植物",
     "用blender建一盆层叠的观叶植物：粗树干上长出一圈圈向外下垂的叶子，"
     "底下是深绿，越往上越浅，顶部开一圈紫色的小花。", 25),
    ("集装箱营地",
     "用blender建一个集装箱营地场景：几组彩色集装箱错落堆叠成平台，"
     "上面搭一间小屋，有楼梯、卫星天线、油桶和杂物，地面是圆形的土台。", 20),
    ("卡通小孩",
     "用blender建一个卡通小孩，圆脑袋、大眼睛戴圆眼镜、三撮刘海、"
     "短袖短裤、白袜子运动鞋，两只手张开站着。", 15),
]


def run_one(llm, cfg, bl, label, text, min_obj):
    c = Controller(cfg, llm)
    t0 = time.time()
    jid, line = c.plan_once(text)
    el = round(time.time() - t0, 1)
    info = {"label": label, "elapsed": el, "ok": False, "n": 0,
            "note": "", "job": None, "render": None, "kinds": {}}

    if not line:
        info["note"] = "主控输出为空"
        return info
    # **用线上的切法，不要自己写正则。**
    # 这里原来用 r"[【\[]\s*(建模|实体)\s*[】\]]"，比 controller 严格
    # 得多：主控会把标记写成 `建模]`、`建模：`、或整段裹进 ```json，
    # 线上 controller 的兜底能认（有可解析的 shapes 就补【建模】），
    # 这里认不出就误报"没有建模标记"，把能用的结果判成失败。
    m = re.search(r"[【\[]\s*(建模|实体)\s*[】\]]\s*", line)
    body = line[m.end():].strip() if m else line
    start = body.find("{")
    if start < 0:
        info["note"] = "整段里没有 JSON：" + line[:70]
        return info
    spec, _ = _scan_json_object(body, start)
    if not isinstance(spec, dict) or not spec.get("shapes"):
        info["note"] = "JSON 解析失败或无 shapes"
        return info

    shapes = spec["shapes"]
    info["n"] = len(shapes)
    info["kinds"] = {}
    for s in shapes:
        k = normalize_kind(s.get("type"))
        info["kinds"][k] = info["kinds"].get(k, 0) + 1
    bad = [k for k in info["kinds"] if k not in SHAPES]
    if bad:
        info["note"] = "未知形状 %s" % bad
        return info
    if info["n"] < min_obj:
        # 物体数不到门槛只记一笔，**照样建**。
        # 提示词明确要求"宁可少放几片、每片大一点"（密排靠每片盖住
        # 间距，不靠堆数量），植物 22 件可能就是对的。只卡数量会
        # 把正确结果误判成失败，也拿不到图。
        info["note"] = "物体数 %d < 参考 %d（仍照建）" % (info["n"], min_obj)

    job, note = bl.create(spec)
    if not job:
        info["note"] = "建不出来：" + str(note)[:120]
        return info
    for _ in range(400):
        time.sleep(1)
        j = bl.jobs.get(job) or {}
        if j.get("status") != "running":
            r = j.get("result") or {}
            if j.get("ok"):
                info["ok"] = True
                info["job"] = job
                info["render"] = r.get("render")
                info["note"] = "face_fixed=%s" % r.get("face_fixed")
            else:
                info["note"] = "渲染失败：" + (r.get("log") or "")[-260:]
            break
    return info


def main():
    repeat = 1
    for a in sys.argv[1:]:
        if a.startswith("--repeat="):
            repeat = max(1, int(a.split("=", 1)[1]))
    cfg = load_config()
    gw = cfg["gateway"]
    llm = LLM(gw["base_url"], gw["model"], gw.get("api_key", ""),
              gw.get("timeout", 120), gw.get("summary_model"))
    bl = Blender(cfg)

    out = []
    for label, text, min_obj in DEVICES:
        runs = []
        for i in range(repeat):
            r = run_one(llm, cfg, bl, label, text, min_obj)
            print("%-12s #%d  %5.1fs  n=%-3d %s"
                  % (label, i + 1, r["elapsed"], r["n"], r["note"]))
            if r["ok"]:
                print("    %s" % r["render"])
                print("    %s" % json.dumps(r["kinds"], ensure_ascii=False))
            runs.append(r)
        # **必须跑满**。第一次成功就 break 的话，拿到的是"最好那次"，
        # 波动完全看不见——实测同一句话三次产出质量差三档
        # （叶子密实的、叶子叠成柱子的、叶子飘散的）。
        best = next((r for r in runs if r["ok"]), runs[0])
        n_ok = sum(1 for r in runs if r["ok"])
        if repeat > 1:
            print("    -> %d/%d 成功，物体数 %s"
                  % (n_ok, repeat, [r["n"] for r in runs]))
        out.append(best)

    print("\n" + "=" * 62)
    for r in out:
        print("  %-12s %s  n=%d  %s" % (
            r["label"], "OK  " if r["ok"] else "FAIL", r["n"], r["note"][:60]))


if __name__ == "__main__":
    main()
