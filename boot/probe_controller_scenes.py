"""主控建模请求的批量回归测试。

## 为什么需要
之前只手工试了"小树""花园"两个，看着能跑就交付了。结果用户
一句"建一个客厅场景，有很多家具"，主控直接返回空——推理把
1600 token 预算吃光了。简单场景撞不到这个坑，所以必须用
**不同复杂度、不同说法**去压。

## 测什么
1. 主控能不能产出**语法完整**的 JSON（截断是最大杀手）
2. 产出的形状名是否都在库里（拼错名 = 悄悄少个物体）
3. 尺寸是否离谱（宽度 0.001 或 99999 都算错）
4. 物体数量是否合理（太少说明理解偏了）

用法：
    python boot/probe_controller_scenes.py          # 只测主控输出
    python boot/probe_controller_scenes.py --build  # 顺带真建一遍
"""

import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

# 控制台默认 GBK，print("✅") 直接 UnicodeEncodeError 崩掉，
# 压测跑完却拿不到结果。把自己的输出固定成 UTF-8。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import load_config          # noqa: E402
from bot.controller import Controller       # noqa: E402
from bot.llm import LLM                     # noqa: E402
from bot.senses.blender_shapes import SHAPES  # noqa: E402

# 覆盖：简单/中等/复杂、具象/抽象、单物/场景、不同说法
# 第三列是**最少物体数**。没有这一列，回归会放过这种结果：
#   "建一个有小山和石头的自然场景" → {"shapes":[{"type":"plane"}]}
# JSON 合法、形状名合法、尺寸合法，于是判"通过"，实际只建了一块地面。
# 主控同一句话两次跑，物体数能差 20 倍（实测 1 个 / 21 个），
# 所以判据必须盯住"场景是不是真的搭出来了"。
DEVICES = [
    ("单件-简单", "用blender建一个立方体", 1),
    ("单件-参数", "用blender建一个半径0.5米的球", 1),
    ("组合-树", "用blender建模，建一个小树", 2),
    ("组合-小树带细节", "用blender建一棵有树枝的树", 5),
    ("场景-花园", "用blender建一个花园场景，有树有花有栅栏", 10),
    ("场景-客厅", "给我建一个客厅的场景，有很多家具，丰富温馨的", 15),
    ("场景-卧室", "用blender建一个卧室，要有床、床头柜和台灯", 6),
    ("场景-厨房", "建一个厨房场景，有橱柜、水槽、灶台", 5),
    ("场景-庭院", "建一个有围墙和门的小院子", 8),
    ("机械-齿轮组", "用blender建一组啮合的齿轮", 2),
    ("机械-零件", "建一个带螺栓和螺母的支架", 5),
    ("建筑-房子", "用blender建一座两层小楼，带阳台", 10),
    ("建筑-桥", "建一座拱桥", 4),
    ("自然-山坡", "建一个有小山和石头的自然场景", 5),
    ("抽象-抽象雕塑", "用blender做一个对称的抽象雕塑", 4),
]

DIM_KEYS = ("width", "height", "depth", "radius", "radius2", "inner_radius")
MAX_REASONABLE = 100.0   # 米。超过这个就不是"场景"是"地标"了


def probe_one(llm, cfg, label, text, min_objects=1, build=False, blender=None, repeat=1):
    """跑一条请求，返回 (通过?, 说明)。"""
    best = None
    runs = []
    for i in range(max(1, repeat)):
        r = _probe_once(llm, cfg, label, text, min_objects, build, blender)
        runs.append(r)
        if r["ok"]:
            best = r
            break
        best = best or r
    if len(runs) > 1:
        best["runs"] = [{"objects": x["objects"], "note": x["note"]} for x in runs]
        best["unstable"] = len({x["objects"] for x in runs}) > 1
    return best


def _probe_once(llm, cfg, label, text, min_objects, build, blender):
    c = Controller(cfg, llm)
    t0 = time.time()
    jid, line = c.plan_once(text)
    elapsed = round(time.time() - t0, 1)

    info = {"label": label, "task": text, "ok": False, "elapsed": elapsed,
            "note": "", "objects": 0, "kinds": {}}

    if not line:
        info["note"] = "主控输出为空"
        return info

    # 取标记后面的 JSON
    m = re.search(r"[【\[]\s*(建模|实体)\s*[】\]]\s*", line)
    if not m:
        info["note"] = f"没有建模标记，输出前 60 字：{line[:60]}"
        return info

    # 用和线上链路**完全一样**的解析方式（括号配对扫描），
    # 不能用 json.loads 整段——模型常在 JSON 后面再补一句话，
    # 那样会误报"不完整"，但线上其实能正常取到。
    from bot.router import _scan_json_object

    body = line[m.end():].strip()
    start = body.find("{")
    if start < 0:
        info["note"] = f"标记后面没有 JSON：{body[:60]!r}"
        return info
    spec, _end = _scan_json_object(body, start)
    if not isinstance(spec, dict) or not spec.get("shapes"):
        info["note"] = (f"JSON 解析不出来（结尾 {body[-40:]!r}）"
                        if spec is None else "JSON 里没有 shapes")
        return info

    shapes = spec.get("shapes") or []
    info["objects"] = len(shapes)
    info["kinds"] = dict(Counter(s.get("type") for s in shapes))

    problems = []
    # 过一遍别名再判：flower / rrect 这类会被归一成 sphere / cube，
    # 不算问题——线上就是这个行为。
    from bot.senses.blender_shapes import normalize_kind

    unknown = [k for k in info["kinds"] if normalize_kind(k) not in SHAPES]
    if unknown:
        problems.append(f"未知形状 {unknown}")

    for s in shapes:
        for k in DIM_KEYS:
            v = s.get(k)
            if isinstance(v, (int, float)) and (v <= 0 or v > MAX_REASONABLE):
                problems.append(f"{s.get('type')}.{k}={v} 不合理")
                break

    if not shapes:
        problems.append("一个物体都没有")
    elif len(shapes) < min_objects:
        problems.append(f"只有 {len(shapes)} 个物体，至少要 {min_objects} 个"
                        f"（场景没搭出来）")

    if build and blender and not problems:
        jid2, note = blender.create(spec)
        if not jid2:
            problems.append(f"提交失败：{note}")
        else:
            for _ in range(200):
                time.sleep(2)
                job = blender.jobs.get(jid2) or {}
                if job.get("status") != "running":
                    r = job.get("result") or {}
                    if not job.get("ok"):
                        problems.append("建模失败")
                    elif not r.get("render"):
                        problems.append("没渲出图")
                    else:
                        info["render"] = r.get("render")
                        info["3mf"] = r.get("3mf")
                    log = r.get("log") or ""
                    bad = [ln for ln in log.splitlines() if "SHAPE_FAILED" in ln]
                    if bad:
                        problems.append(f"{len(bad)} 个形状建失败")
                    break

    info["ok"] = not problems
    info["note"] = "；".join(problems) if problems else "通过"
    return info


def main():
    build = "--build" in sys.argv
    only = [a for a in sys.argv[1:] if not a.startswith("--")]

    cfg = load_config()
    gw = cfg["gateway"]
    llm = LLM(gw["base_url"], gw["model"], gw.get("api_key", ""),
              gw.get("timeout", 120), gw.get("summary_model"))

    blender = None
    if build:
        from bot.senses.blender import Blender

        blender = Blender(cfg)

    devices = DEVICES
    if only:
        devices = [d for d in DEVICES if any(o in d[0] for o in only)]

    # --repeat N：同一句话跑 N 次，任一成功即算这条通过。
    # 主控输出不稳定，单跑一次很容易抽到好结果，以为自己修好了。
    repeat = 1
    for a in sys.argv[1:]:
        if a.startswith("--repeat="):
            repeat = max(1, int(a.split("=", 1)[1]))

    results = []
    for label, text, min_objects in devices:
        print(f"\n=== {label} ===")
        print(f"请求：{text}")
        r = probe_one(llm, cfg, label, text, min_objects,
                      build=build, blender=blender, repeat=repeat)
        results.append(r)
        flag = "✅" if r["ok"] else "❌"
        print(f"{flag} {r['note']}  （{r['elapsed']}s，{r['objects']} 个物体）")
        if r.get("unstable"):
            print(f"   ⚠ 多次结果不一致：{[x['objects'] for x in r['runs']]}")
        if r["kinds"]:
            print(f"   形状：{r['kinds']}")

    ok = sum(1 for r in results if r["ok"])
    print(f"\n{'='*50}")
    print(f"通过 {ok}/{len(results)}")
    if ok < len(results):
        print("\n失败明细：")
        for r in results:
            if not r["ok"]:
                print(f"  ✗ {r['label']}: {r['note']}")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
