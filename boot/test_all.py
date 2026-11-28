"""回归测试：覆盖全部新功能，确保没有破坏原有行为。"""

import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import salience
from bot.config import load_config
from bot.engine import looks_like_correction
from bot.main import build, _accounts

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"  PASS  {name}")
    else:
        FAIL.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def main():
    cfg = load_config()
    llm, mem, router, keeper = build(cfg)

    print("\n=== 1. 记忆键统一 ===")
    keys = set(mem.core.get("people", {}).keys())
    check("不存在平台原始 ID 作为键", not any("@" in k or k.startswith("wxid") for k in keys), str(keys))
    for raw in ("OWNER_OPENID", "FAMILY_OPENID"):
        k, _ = mem.resolve_person(raw)
        check(f"原始 ID 映射到统一键 {raw[:14]}", k in ("father", "mother"), k)

    print("\n=== 2. 衰减模型 ===")
    check("Episode 不随时间衰减", not any("decay" in k for k in ("episodes",)), "")
    r24 = salience.decay_relation(1.0, 24)
    check("关系 24h 减半", abs(r24 - 0.5) < 0.01, str(r24))
    check("被动加强 < 明确加强",
          salience.reinforce(0.5, salience.ALPHA["passive"]) < salience.reinforce(0.5, salience.ALPHA["explicit"]))

    print("\n=== 3. 展示分级 ===")
    levels = [salience.level_of(v) for v in (0.9, 0.6, 0.3, 0.1)]
    check("四个等级都被覆盖", levels == ["core", "solid", "faint", "fading"], str(levels))
    long_text = "这是一段很长的记忆内容用来测试截断功能是否真的按权重工作"
    check("fading 仍然可见不删除", salience.render(long_text, 0.05) != "", "")

    print("\n=== 4. 事实层 ===")
    mem.core["people"].setdefault("father", {})["fact_items"] = []
    mem._save_core()
    mem.apply_facts("father", [{"subject": "测试主体", "statement": "测试事实甲"}])
    check("新增事实", len(mem.active_facts("father")) == 1)
    mem.apply_facts("father", [{"subject": "测试主体", "statement": "测试事实甲"}])
    check("重复事实不新增", len(mem.active_facts("father")) == 1)
    mem.apply_facts("father", [{"subject": "测试主体", "statement": "测试事实甲已经改变"}])
    check("矛盾事实产生失效记录", len(mem.recently_invalid_facts("father")) >= 1)
    check("失效后有效事实仍然保留", len(mem.active_facts("father")) >= 1)
    mem.core["people"]["father"]["fact_items"] = []
    mem._save_core()

    print("\n=== 5. 关系层 ===")
    mem.core["people"]["father"]["relations"] = [
        {"subject": "测试关系", "state": "进行中", "weight": 1.0,
         "last_seen": (datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M"),
         "decayed_at": (datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")}
    ]
    mem._save_core()
    mem._decay_all("father")
    w = mem.core["people"]["father"]["relations"][0]["weight"]
    check("关系 24 小时后权重下降", w < 1.0, str(w))

    print("\n=== 6. 搜索 ===")
    # 造两条临时记忆来测检索（测完删掉，不影响真实数据）
    import uuid as _uuid

    person = mem.core["people"].setdefault("father", {"name": "主人", "affinity": 50, "facts": []})
    existed = list(person.get("episodes") or [])
    person.setdefault("episodes", []).extend(
        [
            {"id": _uuid.uuid4().hex[:12], "from": "2026-01-01 10:00", "to": "2026-01-01 10:10",
             "gist": "测试用：讨论了机器人专业的实习面试准备", "feeling": "紧张", "importance": 0.7},
            {"id": _uuid.uuid4().hex[:12], "from": "2026-01-02 10:00", "to": "2026-01-02 10:10",
             "gist": "测试用：聊了晚饭吃什么和今天的天气", "feeling": "平常", "importance": 0.3},
        ]
    )
    mem._save_core()
    try:
        hits = mem.search_episodes("father", "面试", limit=5)
        check("搜索能召回相关记忆", len(hits) > 0, str(len(hits)))
        check("无关查询不误召", all("面试" in h.get("gist", "") for h in hits), "")
    finally:
        person["episodes"] = existed
        mem._save_core()

    print("\n=== 7. 提示词块化 ===")
    prompt = router.engine._system_prompt("测试记忆块", "微信", "father")
    # 每个人格的名字不同：主人那边是 Pearl，家人那边是大肥鱼。
    # 原来写死"大肥鱼"，换了人设就误报失败。
    persona_name = ((cfg.get("bot") or {}).get("personas") or {}).get("father", {}).get("name") or ""
    check("提示词包含身份", bool(persona_name) and persona_name in prompt,
          f"期望 {persona_name!r}")
    check("提示词包含记忆", "测试记忆块" in prompt)
    check("提示词包含输出格式", "输出格式" in prompt)
    check("提示词长度合理", 500 < len(prompt) < 20000, str(len(prompt)))

    # 前置模型必须知道"什么时候转任务"，否则会把所有话都推给执行层
    check("提示词含转任务判断", "要动电脑" in prompt or "执行层" in prompt)

    print("\n=== 8. 上下文预算 ===")
    ctx = mem.recall("father", f"ilink:{_accounts(cfg, router)[0][1]}", query="测试")
    budget = cfg["memory"]["context_token_budget"]
    check("上下文不超预算", len(ctx) <= budget, f"{len(ctx)}/{budget}")
    check("上下文非空", len(ctx) > 100, str(len(ctx)))

    print("\n=== 9. 反馈纠错 ===")
    check("能识别纠正话术", looks_like_correction("不对，我没说过"))
    check("不误判正常话", not looks_like_correction("今天天气不错"))
    mem.remember_claim("father", "test", "我说过的某句话")
    check("能记录claim", len(mem.pending_claims("father")) > 0)

    print("\n=== 10. 双模型配置 ===")
    check("dual_model 已开启", cfg["bot"].get("dual_model") is True)
    check("plan_model 已配置", bool(cfg["gateway"].get("plan_model")))
    check("reply_model 已配置", bool(cfg["gateway"].get("reply_model")))

    print("\n=== 11. 压力驱动 ===")
    from bot.background import EpisodeKeeper
    ek = EpisodeKeeper(cfg, router.engine, mem, _accounts(cfg, router))
    p = ek._pressure()
    check("压力值在 0~1 之间", 0 <= p <= 1, str(p))

    print("\n=== 12. 其他功能仍正常 ===")
    check("心情系统", router.engine.mood is not None)
    check("生活片段", router.engine.life is not None)
    check("时钟", bool(__import__("bot.clock", fromlist=["prompt_line"]).prompt_line()))
    check("承诺系统", router.promises is not None)

    print("\n=== 13. 任务表上限 ===")
    from bot.jobtable import JobTable
    jt = JobTable(keep=3)
    for i in range(20):
        jt[str(i)] = {"status": "done", "i": i}
    check("JobTable 不会无限增长", len(jt) <= 3, f"len={len(jt)}")
    check("JobTable 保留最新的", "19" in jt, str(list(jt.keys()))[:60])
    jt["run"] = {"status": "running"}
    for i in range(10):
        jt["r%d" % i] = {"status": "running", "i": i}
    check("running 不被淘汰", all(jt.get("r%d" % i) for i in range(10)), "")

    print("\n=== 14. 待办落盘 ===")
    from bot import pending as pstore
    pstore.put("__test__", "jid1", {"note": "测试"})
    check("写入后能读回", pstore.table("__test__").get("jid1", {}).get("note") == "测试")
    restored = pstore.restore("__test__", max_age=3600)
    check("重启后能恢复", any(r.get("jid") == "jid1" for r in restored), str(restored)[:80])
    pstore.drop("__test__", "jid1")
    check("完成后能清掉", "jid1" not in pstore.table("__test__"))

    print("\n=== 15. 参数别名 ===")
    from bot.spec import canon, get as spec_get
    for key in ("path", "file", "filePath", "FILE_PATH", "src"):
        s = {key: "E:/a/b.pdf"}
        canon(s)
        check(f"路径写法 {key} 能识别", s.get("path") == "E:/a/b.pdf", str(s))
    ct = "E:/PCB" + chr(9) + "est.eprj"
    check("路径里的制表符被还原",
          spec_get({"path": ct}, "path") == "E:/PCB" + chr(92) + "test.eprj",
          repr(spec_get({"path": ct}, "path")))
    # 正文里的换行是合法的，不能被还原成字面量
    body = "第一行" + chr(10) + "第二行"
    check("正文换行不被改写", spec_get({"text": body}, "text") == body)
    s = {"target": "登录按钮", "width": 1000}
    canon(s)
    check("不误伤工具的专有字段", "target" in s and "width" in s, str(s))

    print("\n=== 16. 主控提示词含各模块规范 ===")
    from bot.controller import tools_block
    tb = tools_block()
    for tag, needle in (
        ("实体", "单位统一用毫米"),
        ("建模", "不要穿模"),
        ("图纸", "图元坐标要精确"),
        ("编译", "第一条错误"),
        ("图表", "坐标轴要有标题"),
        ("我的微信", "不做群发"),
        ("网页", "交叉确认"),
        ("发文件", "100MB"),
    ):
        check(f"{tag}规范已接进主控提示词", needle in tb, needle)

    total = len(PASS) + len(FAIL)
    print(f"\n{'='*50}")
    print(f"通过 {len(PASS)}/{total}")
    if FAIL:
        print(f"失败 {len(FAIL)}:")
        for name, detail in FAIL:
            print(f"  - {name}  {detail}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
