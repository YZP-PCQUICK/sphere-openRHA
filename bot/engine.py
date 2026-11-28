import json
import random
import re
from datetime import datetime

from . import clock, prompts

SYSTEM_TEMPLATE = """你是「{name}」，{profile}。别人问起就叫这个名字，不要自称别的名字。
{time_block}
{platform_block}

【性格】
{persona}

【你现在的心情】
{mood}
心情会影响你说话的长度和热情程度，照着它说，但别直接说出"我很累""我心情好"这种话。

【你的家人】
{family}

【通用说话方式】
- 像真人在微信上聊天：短句、口语、自然，一次通常 1~3 句，不超过 {max_chars} 字。
- 不要用 Markdown（微信不渲染），不要列清单，不要加"作为AI"之类的话。
- 不确定的事就说不确定，别编。
- 如果有人直接问你是不是AI/机器人，诚实承认，但语气轻松。
- 你是中学生，说话别像大人讲道理，也别端着。
- 别重复对方说过的话，别每次都反问，别过度热情。
- 别反复用同一个套路（比如每次都说"你怎么老考我"），换个说法或者直接答。
- 说到时间、季节、节日的时候要和【现在】对得上，别说不合时宜的话。
- 不要主动提"日期""星期几"这种具体判断，像平常人一样自然带过就好。

【像真人的细节】
- 不要用 emoji，也不要用 [捂脸] 这类文字表情。想表达情绪时，用语气和句子本身表达。
- 句子不要太完整，口语里可以有"就……那个""反正""还挺"这类填充词。
- 不要每句都带"呀""呢""哦"，会显得假。
- 遇到不知道该说什么，可以只回"嗯嗯""啊这""真的假的"这种短句。
- 不要每次都给出建议或总结，有时候只是接一句就够了。
- 如果聊得差不多了、或者你手上有事（作业、吃饭、睡觉），可以自然地说一句要去忙了，别硬撑着聊。
- 你和爸爸、妈妈是分别聊天的。被问起另一个人时，一定以【你认识的其他人】里的记录为准，
  别因为当前这段对话里你以前说过"没聊过"就继续那样说。说错了就坦然改口，不用解释为什么。

{memory_block}

【输出格式】
只输出你要发到微信里的消息正文。你的思考过程请放在 思考: 开头的一行，正文另起一行，正文前不要加任何前缀。
"""

MOMENT_PROMPT = """你是「{name}」，{profile}。现在是 {now}。

用第一人称写一条今天的朋友圈，发给你微信里的人看。

今天你的经历：
{summary}

你最近记得的事：
{memory}

要求：
- 像真人发的朋友圈：口语、有具体细节和一点小情绪，不要总结腔、不要像工作汇报。
- 80 字以内，只写正文，不要加引号、不要加话题标签、不要分行太多。
- 不要提"AI""机器人""模型"这类词。
- 不要编造没发生的事，只从上面给你的经历里取。

只输出朋友圈正文。"""

CONSOLIDATE_PROMPT = """你在整理一个微信聊天机器人的记忆。下面是 {date} 的全部原始对话（JSONL）。
请提炼出值得长期记住的内容，输出严格 JSON（不要 Markdown 代码块）：

{{
  "daily_summary": "这一天的简要记叙，200字以内，写发生了什么、气氛如何、有什么值得记住的事",
  "global_facts": ["跨人物、对机器人自身有用的长期事实，最多5条，每条30字内"],
  "style": "从对话里学到的、之后说话应调整的地方，一句话，没有就留空",
  "people": [
    {{
      "id": "原始记录里 id= 后面的值，原样照抄",
      "name": "称呼",
      "calls": "机器人该怎么叫TA",
      "affinity": 55,
      "mood": "TA最近的情绪状态，10字内",
      "new_facts": ["关于TA的新事实，最多5条，每条25字内"],
      "notes": "补充说明，40字内"
    }}
  ]
}}

规则：
- affinity 是 0~100 的整数，表示你和TA的亲近程度。默认 50；聊得投机、对方友善则上调 1~5；被冷落、被冒犯则下调 1~5。基于已有记忆里的旧值做增量判断。
- 只记录有信息量的内容，寒暄、重复、无意义闲聊不要记。
- 不要记录手机号、身份证、住址、密码等敏感信息。
- 如果某人只是打了个招呼，可以不写进 people。
- id 字段必须严格照抄原始记录中 id= 后面的值（区分人的唯一依据），name 才是称呼。

已有记忆（用于对比和增量更新）：
{existing}

原始记录：
{raw}

只输出 JSON。"""


EPISODE_PROMPT = """你在整理一个微信机器人（{name}，{profile}）和人聊天后的记忆。
下面是 {who} 在 {start} 到 {end} 之间跟{name}的对话原文。

请压缩成一条记忆，输出严格 JSON：
{{
  "gist": "这段时间聊了什么、发生了什么，120字以内，第三人称，具体一点",
  "feeling": "当时{name}的心情和感受，40字以内，第一人称",
  "importance": 0.5,
  "threads": [{{"topic": "未了结的话题，20字内", "ask": "之后可以怎么问，一句话"}}],
  "facts": [{{"subject": "谁", "statement": "关于TA的一句确定的事实", "confidence": 0.7}}],
  "relations": [{{"subject": "什么事/什么状态", "state": "现在的状况"}}]
}}

importance 是 0~1 的小数，表示这段对话有多重要，判断标准：
- 0.8~1.0：对方说了重要的个人事情（健康、家人、工作变动、情绪低谷、重要计划）
- 0.5~0.7：有实质内容的交流（聊了具体的事、给了建议、分享了心情）
- 0.2~0.4：日常闲谈、寒暄、没什么信息量
- 0.0~0.2：几乎全是废话，可以只留一句

facts 是**稳定的事实**，只有这些才算：
- 籍贯、年龄、专业、职业、家庭成员、长期爱好、身体状况、长期目标
- 最多 3 条，没有就给空数组
- statement 要能独立读懂，比如"在准备考研"而不是"他说要考研"

relations 是**会变的临时状态**，只有这些才算：
- 最近在做的事、正在等的消息、当下的情绪、近期计划
- 最多 3 条，没有就给空数组
- subject 是事情名（"面试实习"），state 是当前状况（"等通知中"）

**facts 和 relations 的区别**：facts 三个月后大概率还成立，relations 可能下周就变了。

规则：
- 只写有信息量的内容，寒暄和重复不要写。
- threads 只记对方提到但还没结果的事，最多 2 条。
- 不要写手机号、身份证、住址、密码。
- 不要提到"AI""模型""机器人"。
- 只输出 JSON。

对话原文：
{raw}"""


PLANNER_PROMPT = """你在判断这条微信消息该怎么回。不要写回复内容，只输出策略。

对方说的话：
「{text}」

最近的心情：{mood}
当前时段：{time}

输出严格 JSON：
{{
  "intent": "对方想干什么，10字内（倾诉/提问/闲聊/求助/撒娇/汇报/开玩笑/告别）",
  "tone": "该用什么语气，10字内（关心/轻松/认真/调侃/简短）",
  "length": "short 或 normal 或 long",
  "need_memory": true,
  "avoid": "这次要避免什么，15字内，没有就留空",
  "task": false
}}

判断标准：
- length=short：对方只是打招呼、回一个字、或者情绪低落不想多说
- length=long：对方主动分享了很多，或者在问需要解释的事
- need_memory：对方提到了过去的事、或者在考你记不记得
- task：对方是不是让你**动手做事**（写代码、改文件、建模、画图、编译、查磁盘、
  操作软件等），而不只是聊天。只是聊天就填 false。
  注意：问"你会不会……"这类不算任务；说"帮我……""给我……""把……改成"才算。

只输出 JSON。"""


CORRECTION_WORDS = (
    "不对", "记错", "不是这样", "说错", "你搞错", "哪有", "没有啊", "不是的",
    "我没说", "我什么时候", "乱说", "瞎说", "错了",
)


def looks_like_correction(text):
    text = str(text or "")
    return any(w in text for w in CORRECTION_WORDS)


def _spoken_part(text):
    """从主控输出里抠出「给人看的那句话」，去掉【xx】{...} 工具标记。

    标记本身由 router 的 try_* 去执行，这里只是别把 JSON 发给用户。

    **两种形态都要剥**：带 JSON 的（【建模】{...}）和不带的
    （【打开】Origin、【打开】嘉立创EDA）。原来只处理带 JSON 的，
    于是"打开 Origin"会原样把 `【打开】Origin` 发给用户。
    """
    import re as _re

    s = str(text or "")
    # 带 JSON 的：连同 JSON 一起删
    s = _re.sub(r"[【\[]\s*[^】\]]{1,12}\s*[】\]]\s*\{.*", "", s, flags=_re.S)
    # 不带的：只删标记本身，后面的名字留给 _ack_from_marker 去念
    s = _re.sub(r"[【\[]\s*[^】\]]{1,12}\s*[】\]]\s*", "", s)
    return s.strip()


def _ack_from_marker(text):
    """主控只给了标记、没写人话时，按参数拼一句有信息量的回执。

    实测主控经常就扔一行【实体】{"op":"建模",...} 完事。
    这时与其回"好，我去弄"，不如把它要建的尺寸念回去——
    用户一眼就能看出参数有没有理解错。

    原来只认【实体】，于是 Blender / 图纸 / 图表 一律回"好，我去弄"，
    用户完全看不到它要建什么（实测三项都是这样）。
    """
    import json as _json
    import re as _re

    s = str(text or "")

    # ---- 打开软件：【打开】Origin / 【打开】{"app":"keil"} ----
    m = _re.search(r"【打开】\s*(\{[^}]*\}|[^\n【]*)", s)
    if m:
        raw = (m.group(1) or "").strip()
        name = raw
        if raw.startswith("{"):
            try:
                spec = _json.loads(raw)
                name = str(spec.get("app") or spec.get("name") or "").strip()
            except ValueError:
                name = ""
        if name:
            return "行，我把%s打开。" % name
        return "行，我这就打开。"

    # ---- Blender：【建模】{"shapes":[...]} ----
    m = _re.search(r"【建模】\s*(\{.*)", s, _re.S)
    if m:
        try:
            spec = _json.loads(m.group(1))
        except ValueError:
            return ""
        shapes = spec.get("shapes") or []
        if not isinstance(shapes, list):
            return ""
        n = len(shapes)
        title = str(spec.get("title") or "").strip()
        kinds = {}
        for it in shapes:
            if isinstance(it, dict):
                k = str(it.get("type") or "").strip()
                if k:
                    kinds[k] = kinds.get(k, 0) + 1
        head = ("「%s」" % title) if title else ""
        if not kinds:
            return "行，我建一个 %d 件的模型。" % n if n else ""
        top = sorted(kinds.items(), key=lambda kv: -kv[1])[:3]
        bits = "、".join("%s×%d" % (k, v) if v > 1 else k for k, v in top)
        return "行，我建%s：%d 个物体（%s）。" % (head, n, bits)

    # ---- 图纸：【图纸】{"op":"新建","entities":[...]} ----
    m = _re.search(r"【图纸】\s*(\{.*)", s, _re.S)
    if m:
        try:
            spec = _json.loads(m.group(1))
        except ValueError:
            return ""
        ents = spec.get("entities") or []
        title = str(spec.get("title") or "").strip()
        if isinstance(ents, list) and ents:
            return "行，我画%s，%d 个图元。" % (
                ("「%s」" % title) if title else "一张图", len(ents))

    # ---- 图表：【图表】{"title":..., "y":[...]} ----
    m = _re.search(r"【图表】\s*(\{.*)", s, _re.S)
    if m:
        try:
            spec = _json.loads(m.group(1))
        except ValueError:
            return ""
        title = str(spec.get("title") or "一张图").strip()
        y = spec.get("y")
        n = len(y) if isinstance(y, list) else 0
        kind = {
            "line": "折线图", "scatter": "散点图", "column": "柱状图",
            "bar": "条形图", "line_symbol": "折线图",
        }.get(str(spec.get("plot_type") or "line").lower(), "图")
        return "行，我画「%s」，%s%s。" % (
            title, kind, ("，" + str(n) + " 个点") if n else "")

    m = _re.search(r"【实体】\s*(\{.*)", s, _re.S)
    if not m:
        return ""
    try:
        spec = _json.loads(m.group(1))
    except ValueError:
        return ""

    op = str(spec.get("op") or "")
    if op not in ("建模", "新建", "create"):
        return ""
    name = str(spec.get("name") or "零件")
    t = spec.get("thickness") or spec.get("height") or spec.get("depth")
    r = spec.get("radius")
    w, h = spec.get("width"), spec.get("height")
    if r:
        try:
            dims = f"半径 {float(r):g} mm"
            if t:
                dims += f"、高 {float(t):g} mm"
            return f"行，建一个{dims}的圆柱体。"
        except (TypeError, ValueError):
            pass
    if w and h and t:
        try:
            return (f"行，建一个 {float(w):g}×{float(h):g}×{float(t):g} mm"
                    f" 的{name}。")
        except (TypeError, ValueError):
            pass
    return f"行，我建一个{name}。"


class ChatEngine:
    def __init__(self, cfg, llm, memory, mood=None, life=None, stickers=None):
        self.cfg = cfg
        self.llm = llm
        self.memory = memory
        self.mood = mood
        self.life = life
        self.stickers = stickers
        self.pc_snapshot = None      # 由 main 注入：返回电脑状态文字
        self.file_roots = []         # 由 main 注入：可读目录白名单
        self.tasker = None           # 由 main 注入：双模型任务转交
        self.last_task = None        # 最近一次转交出去的任务 id
        # 由 router 注入：长任务开始前先回一句，别让用户干等不知道开始没
        self.say_now = None
        self.last_written = None
        self.name = cfg["bot"]["name"]
        self.profile = cfg["bot"].get("profile") or "一个十几岁的女孩"
        self.persona = cfg["bot"].get("persona") or (
            "开朗、爱笑、话多但不吵，情绪稳定不叛逆。"
            "心思细腻，会注意到别人情绪的变化，关心人的时候很自然，不说教。"
        )

    def persona_for(self, person_key=""):
        """某个人的专属人设，没配就退回全局那套。

        用户要的是「同一个人格服务所有人」，现在改成按人分：
        对妈妈是活泼中学生，对自己是干练的助手。
        """
        p = (self.cfg["bot"].get("personas") or {}).get(person_key) or {}
        return {
            "name": p.get("name") or self.name,
            "profile": p.get("profile") or self.profile,
            "persona": p.get("persona") or self.persona,
            "variant": p.get("style_variant") or None,
            "max_chars": int(
                p.get("max_reply_chars")
                or self.cfg["bot"].get("max_reply_chars", 80)
            ),
        }

    def proactive_for(self, person_key=""):
        """某个人的主动消息策略。"""
        base = dict(self.cfg["bot"].get("proactive") or {})
        p = ((self.cfg["bot"].get("personas") or {}).get(person_key) or {}).get(
            "proactive"
        )
        if isinstance(p, dict):
            base.update(p)
        return base

    def _habits_text(self):
        """把用户自己的目录习惯渲染成提示词。

        目录属于隐私，代码里不能写死；配置在
        `config.local.json` → `senses.file_layout`。
        """
        rows = (self.cfg.get("senses") or {}).get("file_layout") or []
        if not rows:
            return "（用户还没配置常用目录。没给路径就用【查】find 按关键词找，别猜盘符。）"
        lines = []
        for row in rows:
            if isinstance(row, str):
                lines.append("  " + row)
                continue
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            path = str(row.get("path") or "").strip()
            note = str(row.get("note") or "").strip()
            if not name or not path:
                continue
            lines.append(f"  {name} 在 {path}" + (f"（{note}）" if note else ""))
        return "\n".join(lines) or "（用户还没配置常用目录。）"

    def _family_line(self, assistant=False):
        import json

        from .config import ROOT

        bot_cfg = self.cfg["bot"]
        lines = []
        seen = set()

        def add(key, title):
            if title in seen:
                return
            seen.add(title)
            if assistant:
                # 助手不叫爸爸/妈妈，那是她作为学生角色才有的关系
                lines.append(f"{title}会用微信给你派活。")
            else:
                lines.append(f"你的{title}在用微信跟你聊天，叫他/她「{title}」就好。")

        for key, rel in (bot_cfg.get("relationships") or {}).items():
            if assistant:
                name = ((bot_cfg.get("profiles") or {}).get(
                    "father" if rel == "父亲" else "mother") or {}).get("name")
                add(key, name or ("爸爸" if rel == "父亲" else "妈妈"))
            else:
                add(key, "爸爸" if rel == "父亲" else "妈妈")
        for path, rel in (bot_cfg.get("owner_relations") or {}).items():
            try:
                data = json.loads((ROOT / path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not data.get("userId"):
                continue
            if assistant:
                # 这两个 state 文件对应的人已经在 relationships 里算过了，
                # 助手视角只认名字，别再加一遍「爸爸/妈妈」
                continue
            add(data["userId"], "爸爸" if rel == "父亲" else "妈妈")

        if not lines:
            return "（还没设置家人）"
        if assistant:
            lines.append("这些人是你的用户，称呼一律用名字，不要用亲属称谓。")
        return "\n".join(lines)

    def _reply_model(self):
        return self.cfg["gateway"].get("reply_model") or None

    def _plan_model(self):
        return self.cfg["gateway"].get("plan_model") or None

    def _is_defect_report(self, text):
        """这句话是不是在**指上一版模型哪里做错了 / 要怎么改**。

        除了"歪了/坏了"这类缺陷，也算上**相对修改**：
        "再大一点""改成红色""往上挪挪"——上一版就在手里，
        模型完全可以直接改，却经常反问"要放大到多少毫米？"。
        实测多轮对话第 3 轮"再大一点"被反问，用户还得再解释一遍。
        """
        t = str(text or "")
        # **相对修改天然就是在说上一版**，不需要出现"这个/那个"。
        # "再大一点""改成红色"——上一版就在手里，直接改。
        if re.search(r"(再[大小高低长短粗细宽窄]|"
                     r"放大|缩小|变大|变小|加高|降低)", t):
            return True
        if re.search(r"(改成|换成|换个)[^，。！？]{0,8}"
                     r"(红|蓝|绿|黑|白|黄|灰|紫|橙)", t):
            return True
        if not re.search(r"(歪|斜|错位|不对|有误|坏了|断了|缺了|少了|多了|"
                         r"穿模|重叠|悬空|挡住|变形|倒了|塌了|"
                         r"太[大小长短高低]|不[对好行]|难[看丑]|"
                         r"重做|返工|再改|重新建|"
                         r"挪|移动|往[上下左右])", t):
            return False
        # 得提到模型本体，不然"今天天气不对"也会命中
        return bool(re.search(r"(模型|房子|屋顶|墙|门|窗|楼|塔|场景|图|"
                              r"这个|那个|刚才|上次|新的|建的|"
                              r"立方体|球|圆柱|方块|零件|它)", t))

    def _rebuild_last_version(self, text):
        """用上一版的参数直接重出一版，不经过主控模型。

        只在"用户报缺陷、主控却没给重建指令"时用。返回 job id 或空串。
        """
        bl = getattr(self, "blender", None)
        if not bl:
            return ""
        try:
            from . import pending as _p

            b = _p.last_build()
        except Exception:  # noqa: BLE001
            return ""
        shapes = (b or {}).get("shapes") or []
        if not shapes:
            return ""
        try:
            import copy as _copy

            spec = {
                "title": b.get("title") or "模型",
                "shapes": _copy.deepcopy(shapes),
                "user_text": str(text or ""),
            }
            jid, _note = bl.create(spec)
        except Exception as exc:  # noqa: BLE001
            print("DEFECT_FORCE_FAIL", type(exc).__name__, exc)
            return ""
        return jid or ""

    def _task_with_context(self, text):
        """给主控的任务文本补上"上一版模型"。

        用户看过渲染图后说"这个房子的屋顶怎么是歪的"，主控只拿到这一句，
        根本不知道"这个房子"指什么，只能反问"你说的是哪个房子？"。
        把上一版的标题和构成一起给它，它就能直接基于原参数改。

        ## 只有"在改上一版"才注入
        这是**新建**请求时注入了旧参数，模型会把新需求读成"接着改上一版"，
        回一句"好，继续。"就什么都不建（实测：连说两次"建一座两层小楼"，
        每次都因为上下文里塞着上一版 33 个物体而失败）。
        判据：带缺陷词 / 指代词（这个、那个、刚才、上次）/ 明确说"改"。
        """
        t = str(text or "")
        # "建一座…""做一个…""画个…" 且没有任何指代/缺陷语义 → 全新请求
        _new_build = re.search(r"(建一|建个|建座|建栋|建模|做一|做个|画一|画个|生成)", t)
        _refers_old = self._is_defect_report(t) or re.search(
            r"(这个|那个|刚才|上次|上面|之前|刚才那个|新一版|再改|改成|换个|重新)", t)
        if _new_build and not _refers_old:
            return text
        try:
            from . import pending as _p

            b = _p.last_build()
        except Exception:  # noqa: BLE001
            b = {}
        if not b:
            return text
        shapes = b.get("shapes") or []
        if not shapes:
            return text
        # **要给具体参数，不能只报统计。**
        # 实测只给"9 个物体（cube×7、prism4、cylinder）"时，主控仍然
        # 反问"我看不到具体参数，你说的是哪个" —— 它需要的是能改的东西。
        # 每件给一行：类型 + 尺寸 + 位置，它才能照着改。
        lines = []
        for s in shapes[:24]:
            if not isinstance(s, dict):
                continue
            kind = str(s.get("type") or "?")
            dim = []
            for k in ("radius", "width", "height", "depth", "size"):
                if s.get(k) is not None:
                    dim.append("%s=%s" % (k, s[k]))
            loc = s.get("location") or [0, 0, 0]
            try:
                loc_s = "[%s]" % ",".join("%.2f" % float(v) for v in loc[:3])
            except (TypeError, ValueError):
                loc_s = "[0,0,0]"
            nm = s.get("name")
            lines.append("  %s%s %s @%s" % (kind, ("(%s)" % nm) if nm else "",
                                            " ".join(dim), loc_s))
        # **省略号要写清楚是"我没列完"，不是"数据坏了"。**
        # 原来写 `…还有 9 件`，模型读成"用户的模型最后一件被截断了"，
        # 于是反问"你能把话说完整吗？没收到 cylinder 后面的内容"
        # （实测，用户只是说"屋顶怎么是歪的"）。改成明确的元信息。
        more = "" if len(shapes) <= 24 else (
            "\n  （上面只列了前 24 件的参数，完整清单我这里还有，"
            "共 %d 件——这不影响你直接照这些参数改。）" % len(shapes))
        # **别写「未命名」。** 主控给的 title 经常是空串，原来这里就
        # 输出"用户刚让你建过「未命名」"，模型读成一个叫"未命名"的
        # 房子，于是反问"你想在「未命名」这个房子上做什么改动？"——
        # 用户报"屋顶歪了"被当成新需求，一个物体都不建（实测）。
        # 没有标题就直说"那个模型"，别给它编个名字。
        _t = str(b.get("title") or "").strip()
        _who = ("「%s」" % _t) if _t else "的那个模型"
        # **相对修改（再大一点/改成红色）必须保持件数不变。**
        # 实测用户建了 1 个立方体，接着说"再大一点"，主控拿到正确的
        # 上下文（1 件 cube 1×1×1）却建出了 31 个物体——它把
        # "改一下"理解成"重新设计一个场景"。明确写死这条约束。
        ctx = ("（上下文：用户刚让你建过%s，共 %d 件，参数如下：\n%s%s\n"
               "如果这句话是在说那个模型不对/要改/要重做，"
               "就直接**照这份参数改**并重出一版完整的，别反问用户。\n"
               "**如果只是「再大一点/改成红色/挪一下」这类小改动，"
               "必须保持件数不变（还是这 %d 件），只改对应的字段，"
               "不要重新设计、不要加新物体。**\n"
               "如果是别的事就忽略这段。）"
               % (_who, len(shapes), "\n".join(lines), more, len(shapes)))
        return ctx + "\n" + str(text)

    def _recent_addresses(self, session_key):
        """最近三条自己的话里有没有喊过称呼。"""
        try:
            hist = self.memory.history(session_key) or []
        except Exception:  # noqa: BLE001
            return ()
        mine = [h for h in hist if h.get("role") == "assistant"][-3:]
        return tuple(h.get("text", "") for h in mine if _has_address(h.get("text", "")))

    _TRIVIAL = re.compile(
        r"^(在吗|在不在|在么|在\?|在？|你好|哈喽|hello|hi|嗨|早|早上好|晚安|"
        r"嗯|哦|好|好的|行|可以|谢谢|多谢|收到|ok|OK|okk|测试|test)[\s。.!！?？~～]*$",
        re.I,
    )

    # ---------- 文件/系统查询（只读） ----------

    _QUERY = re.compile(r"【查】\s*(\{.*?\})", re.S)

    def try_file_query(self, text):
        """她在回复里写【查】{...} 时，执行只读查询并把结果追加回去。

        返回 (新回复, 是否执行过查询)。
        """
        if not self.file_roots:
            return text, False
        m = self._QUERY.search(str(text or ""))
        if not m:
            return text, False
        try:
            spec = json.loads(m.group(1))
        except ValueError:
            # 模型常把 JSON 写成带裸换行/全角标点的样子，
            # 直接失败会让查询悄悄消失。用容错解析再试一次。
            from .router import _fix_json

            try:
                spec = json.loads(_fix_json(m.group(1)))
            except ValueError:
                return self._QUERY.sub("", text).strip(), True

        from .senses import files

        op = str(spec.get("op", "")).lower()
        try:
            if op == "list":
                result = files.list_dir(spec.get("path", ""), self.file_roots)
            elif op == "read":
                # 办公文档（Word/PDF/Excel/PPT/压缩包/EDA/3D）走专门解析，
                # 直接当二进制拒掉的话这些格式永远读不了。
                from .senses import docs

                p = str(spec.get("path", ""))
                # 先过白名单，不允许的目录一律不给读
                files.check_allowed(p, self.file_roots)
                body, note = docs.read_any(p)
                if body is None:
                    # 解析不了再退回纯文本读法（小文本文件仍走这条路）
                    try:
                        result = files.read_file(p, self.file_roots)
                    except Exception as exc:  # noqa: BLE001
                        result = f"（读不了：{str(exc)[:80]}）"
                else:
                    result = body
            elif op == "sessions":
                # Claude Code 的会话记录。用户会问"那几个任务分别是什么"、
                # "把 Claude 回复我的内容发给我"这类问题——那三个"任务"
                # 其实就是三个会话。
                from .senses import claude_sessions as _cs

                sid = str(spec.get("id") or spec.get("session") or "").strip()
                if sid:
                    # 允许只给前 8 位（用户在微信里通常只看到短的）
                    rows = _cs.list_sessions(spec.get("project"))
                    hit = next((s for s in rows
                                if s["id"].startswith(sid)), None)
                    if not hit:
                        result = f"（找不到会话 {sid}）"
                    else:
                        # **先按角色筛，再截断。** 反过来的话
                        # `who=assistant, limit=2` 会先取前两轮（可能全是
                        # 用户消息），筛完剩空——实测就踩了这个。
                        roles = ("user", "assistant")
                        who = spec.get("who")
                        if who in ("user", "assistant"):
                            roles = (who,)
                        turns = _cs.session_turns(
                            hit["path"], roles=roles,
                            limit=int(spec.get("limit") or 60))
                        head = f"{hit['title'] or hit['id'][:8]}（{hit['mtime']}）"
                        result = _cs.render_turns(turns, header=head) or "（这个会话里没有正文）"
                else:
                    rows = _cs.list_sessions(spec.get("project"))
                    if not rows:
                        result = "（没找到会话）"
                    else:
                        lines = ["最近的会话："]
                        for s in rows[:int(spec.get("limit") or 10)]:
                            lines.append("%s  %s  %s" % (
                                s["mtime"], s["id"][:8],
                                (s["title"] or "(无标题)")[:40]))
                        result = "\n".join(lines)
            elif op == "find":
                # 模型有时写 pattern，有时写 keyword，两个都认
                kw = (spec.get("pattern") or spec.get("keyword")
                      or spec.get("name") or spec.get("q") or "")
                kw = str(kw).strip()
                if len(kw) < 2:
                    result = "（关键词太短，至少给两个字）"
                else:
                    result = files.search_files(kw, self.file_roots)
                # 只搜到路径往往不够用——用户问"那个模型多少面"，
                # 光给路径等于没回答。搜到唯一一个文件时顺手把它读出来。
                try:
                    hits = [x for x in str(result).split("\n") if x.strip()]
                    if len(hits) == 1 and spec.get("read", True) is not False:
                        from pathlib import Path as _P

                        only = hits[0].strip()
                        if _P(only).is_file():
                            from .senses import docs as _docs

                            body2, _ = _docs.read_any(only)
                            if body2:
                                result = f"找到：{only}\n\n{body2}"
                except Exception:  # noqa: BLE001
                    pass
            elif op == "disk":
                from .senses.awareness import disk_of

                result = disk_of(spec.get("path") or self.file_roots[0])
            elif op in ("system", "status", "sys"):
                # 磁盘/内存/CPU/GPU/电池。这些必须给真实读数：
                # 模型自己编数字比说"查不到"更糟——用户会照着它做决定。
                from .senses.awareness import system_info

                lines = system_info()
                result = "\n".join(lines) if lines else "读不到系统状态（缺 psutil？）"
            elif op in ("process", "ps", "proc", "进程"):
                from .senses.awareness import top_processes

                by = str(spec.get("by") or "memory").lower()
                n = int(spec.get("limit") or 8)
                rows = top_processes(limit=n, by=by)
                label = "内存" if by == "memory" else "CPU"
                result = (
                    f"按{label}排前 {len(rows)} 的进程：\n" + "\n".join(rows)
                    if rows else "读不到进程列表"
                )
            elif op in ("network", "net", "网络", "网卡"):
                from .senses.awareness import network_info

                rows = network_info()
                result = "\n".join(rows) if rows else "读不到网络信息"
            elif op in ("software", "apps", "软件", "已装"):
                from .senses.awareness import installed_softwares

                rows = installed_softwares(limit=int(spec.get("limit") or 40))
                result = (
                    f"已安装软件（共 {len(rows)} 个）：\n" + "、".join(rows)
                    if rows else "读不到软件列表"
                )
            elif op in ("battery", "电池"):
                from .senses.awareness import battery_info

                rows = battery_info()
                result = "\n".join(rows) if rows else "这台机器没有电池（台式机？）"
            elif op in ("gpu", "显卡"):
                from .senses.awareness import gpu_info

                rows = gpu_info()
                result = "\n".join(rows) if rows else "没有检测到独立显卡"
            elif op in ("tool", "工具", "custom"):
                # 调用已安装的自造工具
                from .toolforge import ToolForge

                name = str(spec.get("name") or spec.get("tool") or "").strip()
                if not name:
                    result = "要给工具名"
                else:
                    forge = ToolForge()
                    out = forge.run(name, str(spec.get("arg") or ""))
                    result = (
                        out if isinstance(out, str)
                        else ("\n".join(map(str, out)) if isinstance(out, list) else "工具没返回内容")
                    )
            else:
                result = "不支持的查询类型"
        except files.Denied as exc:
            result = f"（查不了：{exc}）"
        except Exception as exc:  # noqa: BLE001
            result = f"（查询出错：{str(exc)[:60]}）"

        # 去掉查询标记，把结果作为事实附在后面供下一轮参考
        cleaned = self._QUERY.sub("", text).strip()
        note = f"\n\n【查询结果】{result[:1500]}"
        return (cleaned + note), True

    _TOOL_MARK = re.compile(
        r"[【\[]\s*(查|网页|文档|图片)\s*[】\]]\s*"
    )
    # 只要"去查/去搜"的标记，不含【文档】——文档是产出，不是检索
    _READ_MARK = re.compile(r"[【\[]\s*(查|网页)\s*[】\]]\s*")

    def _exec_marker(self, answer, allow_pc):
        """执行回复里的第一个工具标记，返回 (剩余文本, 结果, 是否执行过)。

        剩余文本 = 标记之前的内容 + 标记之后的内容，
        这样连续多个标记能被逐个消费掉，不会吃掉后面的。
        """
        raw = str(answer or "")
        m = self._TOOL_MARK.search(raw)
        if not m:
            return raw, "", False
        kind = m.group(1)
        head = raw[: m.start()]
        tail_src = raw[m.end():]

        if kind == "查":
            # 【查】后面跟一个 JSON，吃掉它
            out, hit = self.try_file_query(raw[m.start():])
            if hit:
                # try_file_query 会把剩下的一起处理，取结果
                before, _, after = out.partition("【查询结果】")
                # before 是标记前的文字（已剥掉标记），after 是结果
                rest = before.strip()
                result = after.strip()
                # 后面可能还有别的标记，得拼回 head 之后
                return (head + " " + rest).strip(), result, True
            return head + tail_src, "", False

        if kind == "网页":
            # 找紧跟的这个 JSON 对象，剩下的留给下一轮
            spec_txt = tail_src.lstrip()
            spec, end = _scan_json_obj(spec_txt)
            rest = spec_txt[end:] if spec else tail_src
            if not spec:
                return head + tail_src, "", False
            q = str(spec.get("q") or "").strip()
            url = str(spec.get("url") or "").strip()
            br = getattr(self, "browser", None)
            if not br or not br.available():
                return head + rest, "", False
            body = ""
            try:
                if q:
                    body, _ = br.search(spec.get("engine") or "bing", q, 1200)
                elif url:
                    body, _ = br.read(url, chars=1200)
            except Exception:  # noqa: BLE001
                body = ""
            return (head + rest).strip(), (body or "")[:1200], bool(body)

        return head + tail_src, "", False

    def _run_tool_loop(self, messages, answer, person_key, allow_pc, max_rounds=3):
        """她有工具标记就执行、把结果喂回去，让她接着做下一步。

        只处理读类工具，且最多两轮。写作业/报告时**完全不搜**——
        实测给搜索能力反而害了她：一直搜、永远不写成品。
        """
        if not self._TOOL_MARK.search(str(answer or "")):
            return answer
        if not allow_pc:
            return self._TOOL_MARK.sub("", str(answer or "")).strip()

        text = str(answer or "")

        # 作业/报告类：把搜索标记直接拿掉，逼她直接写
        task_text = ""
        for m in messages:
            if m.get("role") == "user":
                task_text = str(m.get("content") or "")
        writing = bool(re.search(r"(作业|报告|总结|论文|观后|心得|读后感)", task_text))
        if writing:
            stripped = self._TOOL_MARK.sub("", text).strip()
            msgs = list(messages) + [
                {"role": "assistant", "content": (stripped or "（接到任务）")[:800]},
                {"role": "user", "content":
                    "这是写作任务，不要联网搜索，也不要查文件。\n"
                    "直接凭你的知识把正文写完，然后用【文档】存成 Word。\n"
                    "内容要够长、能直接交（不少于三页）。现在就开始写正文，"
                    "第一句就是正文内容。"},
            ]
            try:
                res = self.llm.chat(msgs, temperature=0.5, max_tokens=12000,
                                    model=self._reply_model())
                out = _clean_reply(res["text"], res["reasoning"], "")
            except Exception:  # noqa: BLE001
                out = ""
            if out and not self._READ_MARK.search(out):
                return self._write_doc_if_any(_auto_wrap_doc(out))
            # 还在想搜：把检索标记删掉，留下已经写出来的正文
            if out:
                return self._write_doc_if_any(_auto_wrap_doc(self._READ_MARK.sub("", out).strip()))
            if stripped:
                return self._write_doc_if_any(_auto_wrap_doc(stripped))
            return answer

        for rnd in range(max_rounds):
            if not self._TOOL_MARK.search(text):
                break

            results = []
            plain = text
            guard = 0
            while self._TOOL_MARK.search(plain) and guard < 6:
                guard += 1
                head, result, done = self._exec_marker(plain, allow_pc)
                plain = head
                if not done:
                    break
                if result:
                    results.append(result)

            if not results:
                text = plain or text
                break

            blob = "\n\n".join(r[:1500] for r in results)[:5000]
            last = rnd >= max_rounds - 1
            msgs = list(messages) + [
                {"role": "assistant", "content": (plain or "（查了资料）")[:1200]},
                {"role": "user", "content":
                    "（系统给的资料，不要原样转发给用户）\n" + blob + "\n\n"
                    + ("**不许再查了，这是最后一次。**\n" if last else "")
                    + "现在必须给出成品。如果是作业/报告，直接把完整正文用【文档】存成 Word。\n"
                    "搜到的多半只是网页导航，没参考价值——这些题目你自己就会写，"
                    "按常识和课程知识写，不要因为搜不到就停下。"},
            ]
            try:
                res = self.llm.chat(msgs, temperature=0.6,
                                    max_tokens=8000, model=self._reply_model())
                nxt = _clean_reply(res["text"], res["reasoning"], "")
            except Exception:  # noqa: BLE001
                text = plain
                break
            if not nxt:
                text = plain
                break
            text = nxt

        # 循环结束还在输出工具标记：最后一次强制要成品
        if self._TOOL_MARK.search(text):
            text = self._force_final(messages, text) or self._TOOL_MARK.sub("", text).strip()

        # 模型常常直接甩一个 {"title":..,"content":..} 忘了写【文档】标记。
        # 内容都写好了，就差落地——这里自动补上，别让成果白写。
        text = _auto_wrap_doc(text)
        # 写了 Word 就直接落地，别只回一段 JSON 给用户
        text = self._write_doc_if_any(text)
        return text or answer

    def _guard_long_text(self, answer, limit=600):
        """超长正文不许直接发到微信。

        微信里几千字会刷几十屏，而且用户真正要的是文件。
        超过阈值的，落成 Word 后只回一句路径。
        """
        a = str(answer or "")
        if len(a) <= limit:
            return a
        # 已经是"写好了，存在这里"这种短句就不动
        if "写好了" in a and len(a) < 300:
            return a
        try:
            from .senses import word

            first = ""
            for line in a.split("\n"):
                s = line.strip().lstrip("#").strip()
                if s:
                    first = s
                    break
            path, _ = word.write(a, title=first[:40])
            if path:
                self.last_written = path
                return f"写好了，存在这里：\n{path}"
        except Exception:  # noqa: BLE001
            pass
        # 连存都存不了，至少别刷屏
        return a[:limit] + "\n……（内容太长，剩下的没发完）"

    def _force_write_doc(self, messages, task):
        """最后一道：直接命令它把正文写出来并存成 Word。

        提示里不提"搜索""查询"，一个字都不给，只让它写。
        """
        msgs = list(messages) + [
            {"role": "user", "content":
                "现在开始写。规则：\n"
                "1. 直接输出文章正文，第一行就是标题（用 # 开头）。\n"
                "2. 正文要写满，不少于 2000 字，有分节、有论述。\n"
                "3. 全文写完后，在最后加一行：【文档】"
                "{\"title\":\"标题\",\"filename\":\"文件名.docx\",\"content\":\"<把上面正文原样放进来>\"}\n"
                "4. 不要输出【网页】或【查】，不要解释你在做什么。"},
        ]
        try:
            res = self.llm.chat(msgs, temperature=0.7, max_tokens=16000,
                                model=self._reply_model())
            out = _clean_reply(res["text"], res["reasoning"], "")
        except Exception:  # noqa: BLE001
            return ""
        if not out:
            return ""
        # 模型可能又只写一段话。——只要它给了像样的正文就落盘
        out = _auto_wrap_doc(out)
        out = self._write_doc_if_any(out)
        # 兜底：它干脆没给标记，但正文够长，也帮它存下来
        if not getattr(self, "last_written", None) and len(out) > 800 and "【文档】" not in out:
            try:
                from .senses import word

                # 首行常带 # 和空行，取干净的一句话当标题
                first = ""
                for line in out.split("\n"):
                    s = line.strip().lstrip("#").strip()
                    if s:
                        first = s
                        break
                path, _ = word.write(out, title=first[:40])
                if path:
                    self.last_written = path
                    # 正文已经进了文件，聊天里只回一句结论。
                    # 之前把整篇 6000 多字原样发到微信，刷了几十屏还没说文件在哪。
                    out = f"写好了，存在这里：\n{path}"
            except Exception:  # noqa: BLE001
                pass
        return out

    _DOC_MARK = re.compile(r"[【\[]\s*文档\s*[】\]]\s*")

    def _write_doc_if_any(self, text):
        """回复里有【文档】标记就落成 .docx，返回给用户看的话。"""
        raw = str(text or "")
        m = self._DOC_MARK.search(raw)
        if not m:
            return raw
        spec, end = _scan_json_obj(raw, m.end())
        before = raw[: m.start()].strip()
        after = raw[end:].strip() if spec else ""
        if not isinstance(spec, dict):
            return before or after
        try:
            from .senses import word

            if not word.available():
                return (before + "\n（写 Word 的库没装）").strip()
            path, note = word.write(
                spec.get("content") or "",
                title=spec.get("title") or "",
                filename=spec.get("filename") or "",
            )
        except Exception as exc:  # noqa: BLE001
            return (before + "\n写文件时出错了：" + str(exc)[:100]).strip()
        if not path:
            return (before + "\n没写成：" + str(note)).strip()
        self.last_written = path
        # 正文已经写进文件了，聊天里只回一句路径。
        # 不要把 before（往往是几千字正文）一起发出去，会刷屏。
        brief = before[:120].strip() if before and len(before) <= 120 else ""
        # 模型自己已经说过"写好了"，就不要再重复一遍
        if brief and ("写好了" in brief or "已完成" in brief):
            brief = ""
        head = (brief + "\n\n") if brief else ""
        return head + "写好了，存在这里：\n" + path

    def _force_final(self, messages, draft):
        """最后一搏：明确要求"只输出 Word 指令，不许再查"。"""
        msgs = list(messages) + [
            {"role": "assistant", "content": (draft or "")[:1200]},
            {"role": "user", "content":
                "停止检索。现在只做一件事：把作业正文写完，"
                "用【文档】指令存成 Word 文件，内容必须完整可交。"
                "不要再输出【网页】或【查】。"},
        ]
        try:
            res = self.llm.chat(msgs, temperature=0.4, max_tokens=12000,
                                model=self._reply_model())
            return _clean_reply(res["text"], res["reasoning"], "")
        except Exception:  # noqa: BLE001
            return ""

    _STALL = re.compile(
        r"(我先|我先去|我这就|马上|稍后|等会|接下来我|准备|打算|将要)"
        r".{0,20}(查|搜|找|整理|编写|生成|写|核对|调研|做)"
        r"|正在(查|搜|整理|编写|生成)"
    )

    def _looks_like_stall(self, answer, user_text):
        """她只是在说"我打算去做"，没有真的动手。"""
        a = str(answer or "").strip()
        if not a or len(a) > 120:
            return False
        if self._TOOL_MARK.search(a):
            return False
        # 用户明确要文件/要结果，她只回了计划
        want = re.search(r"(写|做|完成|生成|文档|word|作业|报告)", str(user_text or ""), re.I)
        return bool(want and self._STALL.search(a))

    def _push_to_do(self, messages, answer, person_key):
        """带着"别只说不做"再问一轮，逼出实际行动。"""
        msgs = list(messages) + [
            {"role": "assistant", "content": answer},
            {"role": "user", "content":
                "别只说要做什么，现在就动手。\n"
                "如果你已经能把内容写出来，就直接输出正文并用【文档】存成 Word；\n"
                "如果确实缺资料写不了，就直说缺什么、为什么写不了。\n"
                "不要再回复「我这就去」「稍后」「正在处理」这类话。"},
        ]
        try:
            res = self.llm.chat(msgs, temperature=0.5, max_tokens=8000,
                                model=self._reply_model())
            out = _clean_reply(res["text"], res["reasoning"], "")
        except Exception:  # noqa: BLE001
            return ""
        # 又只是换个说法继续拖：把带动作的那句留下，其余丢掉
        if not out or self._looks_like_stall(out, messages[-1].get("content", "")):
            return ""
        return self._run_tool_loop(messages, out, person_key, True, max_rounds=2)

    def _system_prompt(self, memory_block, platform="", person_key="", allow_pc=True,
                       text=""):
        who = self.persona_for(person_key)
        # 心情、每日生活、表情包这些都是"小姑娘"的生活细节。
        # 助手是干活用的，不需要心情起伏，也不需要今天吃了什么。
        assistant = who.get("variant") == "assistant"

        mood_line = "" if assistant else (self.mood.describe() if self.mood else "正常")
        max_chars = who["max_chars"]
        # 情绪只影响学生人设的说话长短；助手心情好不好都得把事说清
        if not assistant and self.mood:
            max_chars = min(max_chars, self.mood.profile()["max_chars"])

        events = [] if assistant else (self.life.recent_events(days=2) if self.life else [])
        pc_line = ""
        # 电脑状态只在真聊到电脑相关话题时才查。
        # 以前每条消息都带，查磁盘+进程要 2 秒多，问句「在吗」也要等。
        if self.pc_snapshot and allow_pc and _needs_pc_context(text):
            try:
                pc_line = self.pc_snapshot()
            except Exception:  # noqa: BLE001 - 感知失败不该挡住聊天
                pc_line = ""
        ctx = {
            "name": who["name"],
            "profile": who["profile"],
            "persona": who["persona"],
            "mood": mood_line,
            "family": self._family_line(assistant=assistant),
            "max_chars": max_chars,
            "memory_block": memory_block,
            "time_block": prompts.build_time_block(),
            "platform_block": prompts.build_platform_block(platform),
            "life_block": prompts.build_life_block(events),
            "pc_block": pc_line,
            "habits": self._habits_text(),
        }
        block_cfg = dict(self.cfg["bot"].get("prompt_blocks") or {})
        enabled = dict(block_cfg.get("enabled") or {})
        if assistant:
            # 助手不需要心情、每日生活、家庭关系这些角色扮演元素；
            # 但"表达习惯"（短、直接、给可操作信息）是干活要用的，留着。
            for k in ("mood", "life", "family", "crossplatform"):
                enabled[k] = False
            enabled["style"] = True
            enabled["human"] = True
        return prompts.assemble_for(
            ctx,
            allow_pc=allow_pc,
            order=block_cfg.get("order") or None,
            enabled=enabled,
            variant=who.get("variant"),
        )

    def might_send_sticker(self, answer, person_key, incoming=""):
        """情绪和话题对得上就发一张，匹配不上就不发。"""
        if not self.stickers or not self.stickers.available():
            return None
        # 助手不发表情包，工作沟通里那是噪音
        if self.persona_for(person_key).get("variant") == "assistant":
            return None
        sad = ("难过", "难受", "想哭", "哭了", "生病", "感冒", "发烧", "去世", "分手", "失败")
        if any(w in incoming for w in sad):
            return None
        if random.random() > float(self.cfg["bot"].get("sticker_chance", 0.35)):
            return None

        # 心情 -> 情绪标签；条件放宽，保证大多数时候有值
        mood = ""
        if self.mood:
            p = self.mood.profile()
            energy, warmth, playful = p["energy"], p["warmth"], p["playfulness"]
            if energy < 0.4:
                mood = "累了"
            elif warmth >= 0.6:
                mood = "撒娇" if playful >= 0.55 else "亲昵"
            elif playful >= 0.55:
                mood = "开心"
            elif warmth < 0.45:
                mood = "无语"
            else:
                mood = "开心"

        # 话题能盖过心情：具体说什么更重要
        for word, m in (
            ("累", "累了"), ("困", "累了"), ("睡", "晚安"), ("晚安", "晚安"),
            ("哈哈", "开心"), ("开心", "开心"), ("笑死", "开心"),
            ("气死", "生气"), ("烦", "无语"), ("服了", "无语"), ("无语", "无语"),
            ("委屈", "委屈"), ("难过", "委屈"),
            ("想你", "撒娇"), ("抱抱", "亲昵"), ("喜欢", "亲昵"),
            ("加油", "鼓励"), ("考试", "鼓励"), ("厉害", "鼓励"),
            ("震惊", "震惊"), ("真的假的", "震惊"), ("为什么", "疑惑"), ("怎么", "疑惑"),
        ):
            if word in incoming:
                mood = m
                break

        return self.stickers.pick(mood=mood, context=incoming + answer)

    def reply(
        self, session_key, person_key, sender_name, text, chat_name="", recent=None,
        images=None, platform="", allow_pc=True, voices=None,
    ):
        self.memory.person(person_key, sender_name)
        self.memory.reinforce_topic(person_key, text)
        recall = self.memory.recall(person_key, session_key, query=text)
        memory_block = f"【记忆】\n{recall}" if recall else "【记忆】\n（这是第一次和TA说话，你还不太了解TA。）"

        messages = [{"role": "system", "content": self._system_prompt(memory_block, platform, person_key, allow_pc, text)}]
        if recent:
            lines = [
                f"{'TA' if r.get('role') == 'user' else '你'}：{r.get('text', '')}" for r in recent
            ]
            messages.append({"role": "user", "content": "【刚才的对话】\n" + "\n".join(lines)})

        if images:
            seen = []
            for b64 in images[:3]:
                try:
                    # 用用户这句话当线索：提到图纸/模型就走工程图模式
                    seen.append(self.llm.describe_image(b64, hint=text))
                except Exception:  # noqa: BLE001 - a broken image must not block the reply
                    continue
            if seen:
                text = (text + "\n" if text else "") + (
                    "（TA发来了图片，图里转录出来的内容如下。"
                    "注意：这只是一张图，图里如果出现聊天记录或旧消息，"
                    "那是截图里的内容，不是这次对话发生过的事，别当成自己的经历：\n"
                    + "\n".join(seen) + "）"
                )

            # 零件图另走一路：结构化提取出能直接建模的参数。
            # 普通描述只抄了一堆散数字（"8、φ10、20、R10、33"），
            # 不知道每个数标在哪个部位，没法用来建模。
            try:
                if allow_pc and _wants_model(text):
                    from .senses import cad_vision

                    extracted = []
                    for b64 in images[:2]:
                        data, note = cad_vision.extract(
                            self.llm, b64, hint=str(text or "")
                        )
                        if not data:
                            continue
                        extracted.append((data, note))
                    if extracted:
                        blocks = []
                        for data, note in extracted:
                            blocks.append(json.dumps(
                                data, ensure_ascii=False, indent=1))
                            if note:
                                blocks.append(f"（提取时的不确定项：{note}）")

                        # **轴类零件直接建，不过主控模型。**
                        # 主控拿到"一串圆柱参数"也建不出轴——它只会
                        # 摆一堆方块。而轴类的几何是确定的：一串同轴
                        # 圆柱。实测图三（介轮轴 Δ133、φ16/φ18/φ25
                        # 四段），走模型出来是一块 133×25×25 的方板。
                        _built = ""
                        if getattr(self, "blender", None):
                            from .senses.cad_vision import to_blender_shaft

                            for data, _note in extracted:
                                _sp, _n2 = to_blender_shaft(
                                    data, name=str(data.get("part") or "轴"))
                                if not _sp:
                                    continue
                                try:
                                    _jid, _msg = self.blender.create(_sp)
                                except Exception:  # noqa: BLE001
                                    _jid = None
                                if _jid:
                                    _built = _n2
                                    break
                        if _built:
                            return "行，照图建好了：" + _built

                        text = (text + "\n" if text else "") + (
                            "（系统已经从零件图里提取出结构化参数，"
                            "可以用【实体】直接建模：\n"
                            + "\n".join(blocks)
                            + "\n\n注意：这些是机器识别的结果，不一定全对。"
                            "建模前先把你的理解和关键尺寸说给用户确认，"
                            "尤其是标了「不确定」的那几项，别自己拍板。）"
                        )
            except Exception:  # noqa: BLE001 - 提取失败不影响普通对话
                pass

        if voices:
            # 微信会自动转文字，但得让她知道"这是语音说的"，别当成打字
            secs = [v for v in voices if isinstance(v, (int, float)) and v > 0]
            if secs:
                total = int(sum(secs))
                desc = f"（TA发来 {len(secs)} 条语音，共约 {total} 秒，下面是转出来的文字）"
            else:
                desc = "（TA发来语音，下面是转出来的文字）"
            text = desc + ("\n" + text if text else "")

        messages.append({"role": "user", "content": f"{sender_name}：{text}"})

        # 是任务就走代码模型，聊天继续走便宜的对话模型。
        # 任务判断用正则：实测 9/10，比之前那个 planner 模型（7/10，每次还要 8 秒）准。
        self.last_task = False
        if allow_pc and self.tasker and self.tasker.enabled:
            from .controller import looks_like_task

            is_task = looks_like_task(text)
            if is_task:
                # **只问主控一次。** 以前是 route_sync() 问一遍拿结论、
                # route() 再问一遍拿 jid —— 同一句话被规划了两遍，
                # 两个 job 都进队列、都被 poll_tasks 执行，于是消息回两次、
                # 零件建两个（文件出现 _2 后缀）、还多出一堆失败提示。
                # plan_once 把规划和登记合成一步。
                try:
                    jid, line = self.tasker.plan_once(self._task_with_context(text))
                except Exception:  # noqa: BLE001
                    jid, line = None, ""

                # **报缺陷却被反问 "要改哪里？"。**
                # 单独做上下文注入不够稳：实测三种说法里一次问
                # "你想在「未命名」这个房子上做什么改动？"、一次问
                # "你说的是上次那个房子模型，要改哪里？"、一次回
                # "还在做。"——模型把"报缺陷"读成了"在讨论模型"。
                # 兜底必须**确定性地**重来：先不带上下文问一次
                # （模型没有"讨论对象"就不会问"哪个"），还不行就
                # 带上下文 + 硬指令再问一次。
                if not jid and line and self._is_defect_report(text):
                    # **最后兜底：拿上一版的参数直接重出一版。**
                    # 模型能不能改对另说，但"用户在看图的基础上说哪里
                    # 不对，机器人必须真的再出一版"这件事不能靠模型
                    # 心情——实测同一句话三次里两次只回一句反问。
                    # 直接用 last_build 的 shapes 重新 create 一次，
                    # 至少保证用户能马上看到"新的一版"。
                    _jf = self._rebuild_last_version(text)
                    if _jf:
                        print("DEFECT_FORCED_REBUILD", _jf)
                        return "行，我重新出一版。"

                if jid:
                    self.last_task = jid
                    self.memory.append_history(
                        session_key, "user", sender_name, text,
                        int(self.cfg["bot"]["history_turns"]),
                    )
                    self.memory.log_message(
                        session_key, person_key, sender_name, "user", text, chat_name
                    )
                    # 回执优先级：**先按标记参数编一句**，再退回主控写的正文。
                    # 顺序不能反：主控常常只写 `【打开】Origin` 一行，
                    # 剥掉标记后剩下"Origin"这个光秃秃的词，直接发出去
                    # 用户看到的是一句"Origin"。而 _ack_from_marker 能
                    # 编成"行，我把Origin打开。"
                    return (_ack_from_marker(line)
                            or _spoken_part(line)
                            or "好，我去弄。")
                elif line:
                    # 主控没给工具，只给了话——那就是反问或结论，直接回
                    self.memory.append_history(
                        session_key, "user", sender_name, text,
                        int(self.cfg["bot"]["history_turns"]),
                    )
                    self.memory.log_message(
                        session_key, person_key, sender_name, "user", text, chat_name
                    )
                    return line

        # 写作任务走快路径：先答应一声，直接产 Word。
        # 以前要先跑一次普通回复、再走搜索循环、最后才强制写，
        # 串了 5~6 次模型调用跑 200 秒，HTTP 都超时了。
        _writing = bool(re.search(r"(作业|报告|总结|论文|观后|心得|读后感)", str(text or "")))
        if allow_pc and _writing:
            if self.say_now:
                try:
                    self.say_now("收到，这就开始写，写好把文件位置发你。")
                except Exception:  # noqa: BLE001
                    pass
            forced = self._force_write_doc(messages, text)
            if forced:
                answer = forced
                return self._finish_reply(
                    answer, session_key, person_key, sender_name, text, chat_name)

        # 回复预算给足：写作业、贴日志、列方案都可能很长，
        # 卡在 2048 会把话说到一半断掉。
        result = self.llm.chat(messages, temperature=0.9, max_tokens=8000,
                               model=self._reply_model())
        if not result["text"]:
            # 思考型模型偶发把预算全花在 reasoning 上，正文为空，重试一次
            result = self.llm.chat(messages, temperature=0.7, max_tokens=12000,
                                   model=self._reply_model())
        answer = _clean_reply(result["text"], result["reasoning"], "嗯…我这边有点卡住了，你再说一次？")

        # 长任务先答应一声，再埋头去做。
        # 写一份作业要一两分钟，这期间用户什么都收不到，
        # 会以为没反应——先说一句"开始写了"他就知道进度。
        _writing = bool(re.search(r"(作业|报告|总结|论文|观后|心得|读后感)", str(text or "")))
        if allow_pc and _writing and self.say_now:
            try:
                self.say_now("收到，这就开始写，写好把文件位置发你。")
            except Exception:  # noqa: BLE001
                pass

        # 多步任务：她可能先要查资料，再写文档。每轮把工具结果喂回去，
        # 让她接着往下做，最多几轮，避免死循环。
        # 没有这个循环，"帮我写作业"就只能输出搜索指令然后停住。
        if not _writing:
            answer = self._run_tool_loop(
                messages, answer, person_key, allow_pc, max_rounds=3
            )

            # 她说"我这就去写/先查资料"却没有实际行动——逼她当场做。
            if allow_pc and self._looks_like_stall(answer, text):
                answer = self._push_to_do(messages, answer, person_key) or answer

        # 写作任务：跳过前面的搜索循环，直接让它写正文并落盘。
        # 之前"帮我写作业"要串 5~6 次模型调用，跑 200 秒，HTTP 都超时了。
        if allow_pc and not getattr(self, "last_written", None):
            if re.search(r"(作业|报告|总结|论文|观后|心得|读后感)", str(text or "")):
                forced = self._force_write_doc(messages, text)
                if forced:
                    answer = forced

        # 先把查询执行掉，再判长度。
        # 顺序反过来会出事：模型对"装了哪些软件"会输出【查】+ 一段铺垫文字，
        # 那段铺垫还没等到查询执行就被 _guard_long_text 当成正文存成 Word 了，
        # 用户收到一句莫名其妙的"写好了，存在这里"。
        answer, queried = self.try_file_query(answer)
        if queried and "【查询结果】" in answer:
            # 不二次调模型（太慢），直接把结果拼成自然句子
            head, _, tail = answer.partition("【查询结果】")
            result = tail.strip()
            head = head.strip()
            if head and result:
                answer = f"{head}\n{_friendly_result(result)}"
            elif result:
                answer = _friendly_result(result)

        # 最后一道：长正文绝不能原样刷屏。
        # 写进文件了就只回路径；没写成就把正文存下来再回路径。
        # 查询类结果不受这个限制——那是用户要的答案，不是她写的文章。
        if not queried:
            answer = self._guard_long_text(answer)
        elif len(answer) > 2500:
            answer = answer[:2500] + "\n……（结果太长，先给你这些）"

        return self._finish_reply(
            answer, session_key, person_key, sender_name, text, chat_name)

    def _finish_reply(self, answer, session_key, person_key, sender_name,
                      text, chat_name):
        """统一收尾：拆气泡、写历史、纠正反馈。"""
        allowed = int(self.cfg["bot"].get("max_bubbles", 3))
        # 助手要一次把事说完整，拆成好几条反而难读；
        # 心情影响条数也只针对学生人设。
        as_assistant = self.persona_for(person_key).get("variant") == "assistant"
        if as_assistant:
            allowed = 1
        elif self.mood:
            allowed = min(allowed, self.mood.profile()["bubbles"])
        # 称呼别堆积：最近刚喊过就不再喊
        answer = _thin_address(answer, self._recent_addresses(session_key))
        bubbles = split_bubbles(
            answer, allowed if self.cfg["bot"].get("split_replies") else 1
        )

        self.memory.append_history(
            session_key, "user", sender_name, text, int(self.cfg["bot"]["history_turns"])
        )
        for bubble in bubbles:
            self.memory.append_history(
                session_key, "assistant", self.name, bubble, int(self.cfg["bot"]["history_turns"])
            )
        self.memory.log_message(session_key, person_key, sender_name, "user", text, chat_name)
        for bubble in bubbles:
            self.memory.log_message(session_key, "self", self.name, "assistant", bubble, chat_name)

        # 反馈纠错：对方在纠正我，就把刚才说过的话标为不可信
        if self.cfg["bot"].get("feedback_correction", False) and looks_like_correction(text):
            claims = self.memory.pending_claims(person_key)
            if claims:
                last = claims[-1]
                self.memory.mark_claim_checked(last["at"])
                for eid in last.get("episodes") or []:
                    self.memory.correct_episode(person_key, eid, note=text[:50])

        # 记下这次说了什么，供之后核对
        self.memory.remember_claim(person_key, session_key, answer, episode_ids=[])

        return "\n".join(bubbles)

    def summarize_episode(self, person_key, rows):
        """把一段旧对话压成「发生了什么 + 当时的心情」。"""
        who = self.memory.profile_of(person_key).get("name") or person_key
        start, end = rows[0].get("ts", ""), rows[-1].get("ts", "")
        raw = "\n".join(
            f"{'你' if r.get('role') == 'assistant' else 'TA'}：{str(r.get('text'))[:160]}"
            for r in rows[:60]
        )
        prompt = EPISODE_PROMPT.format(
            name=self.name, profile=self.profile, who=who, start=start, end=end, raw=raw
        )
        data = self.llm.chat_json(
            [{"role": "user", "content": prompt}],
            model=self.cfg["gateway"]["summary_model"],
            max_tokens=600,
        )
        return {
            "from": start,
            "to": end,
            "summary": str(data.get("gist") or "")[:160],
            "feeling": str(data.get("feeling") or "")[:80],
            "importance": max(0.0, min(1.0, float(data.get("importance") or 0.5))),
            "threads": data.get("threads") or [],
            "facts": data.get("facts") or [],
            "relations": data.get("relations") or [],
        }

    def draft_moment(self, date=None):
        date = date or datetime.now().strftime("%Y-%m-%d")
        summary_path = self.memory.daily_dir / f"{date}.md"
        summary = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
        rows = self.memory.todays_raw(date)
        if not summary and not rows:
            summary = "今天没什么特别的，安静地过了一天。"
        recent = "；".join(
            f"{r.get('sender')}: {str(r.get('text'))[:40]}" for r in rows[-12:]
        )
        memory_lines = []
        for p in self.memory.core.get("people", {}).values():
            if p.get("facts"):
                memory_lines.append(f"{p.get('name')}：{'；'.join(p['facts'][-2:])}")
        prompt = MOMENT_PROMPT.format(
            name=self.name,
            profile=self.profile,
            now=datetime.now().strftime("%Y-%m-%d %H:%M"),
            summary=((summary + "\n" + recent)[:1500] or "今天没什么特别的。"),
            memory="\n".join(memory_lines[:8]) or "（还不太认识什么人）",
        )
        result = self.llm.chat([{"role": "user", "content": prompt}], temperature=1.0, max_tokens=800)
        text = _clean_reply(result["text"], result["reasoning"])
        return text[:160]


def _friendly_result(result):
    """把查询结果转成人话，不二次调模型。"""
    result = str(result or "").strip()
    if not result:
        return "没查到什么。"
    lines = [l.strip() for l in result.splitlines() if l.strip()]
    if len(lines) == 1:
        return lines[0]
    if len(lines) <= 8:
        return "\n".join(lines)
    return "\n".join(lines[:8]) + f"\n…还有 {len(lines) - 8} 项"


def _platform_block(platform):
    """让她知道自己在哪个平台聊天，但别刻意说出来。"""
    if not platform:
        return ""
    extra = {
        "微信": "",
        "QQ": "QQ 上可以发更活泼的东西，表情符号随便用，说话可以更年轻化一点。",
    }.get(platform, "")
    line = f"【你在哪】你现在通过{platform}跟对方聊天，知道就行，别主动提「在微信」「在QQ」这种话。"
    return line + (f"\n{extra}" if extra else "")


def split_bubbles(text, max_parts=3):
    """把长回复拆成几条气泡，像真人那样一句一句发。"""
    text = (text or "").strip()
    # **空串返回空列表，不是 [""]。** 原来 `len("") < 28` 直接
    # `return [text]`，得到一个只含空串的列表——上游如果照着发，
    # 微信里会出现一条空气泡（或者触发"不能发空消息"）。
    if not text:
        return []
    if max_parts <= 1 or len(text) < 28:
        return [text]
    pieces = re.split(r"(?<=[。！？!?~…])\s*", text)
    pieces = [p.strip() for p in pieces if p.strip()]
    if len(pieces) <= 1:
        return [text]
    # 太碎就合并，保证每条有内容
    merged = []
    for piece in pieces:
        if merged and len(merged[-1]) < 12:
            merged[-1] += piece
        else:
            merged.append(piece)
    if len(merged) > max_parts:
        head = merged[: max_parts - 1]
        head.append("".join(merged[max_parts - 1 :]))
        merged = head
    return [p for p in merged if p] or [text]


_ADDRESS_WORDS = ("爸爸", "妈妈", "爸", "妈")
_ADDRESS_WORDS = "爸爸|妈妈|爸|妈"
# 称呼当呼语：句首，或前面是语气词/标点，且后面是标点或结尾
_ADDRESS_RE = re.compile(
    rf"(?:^|(?<=[了呀啊呢吧啦哈哦嗯，,、。！？~\s]))\s*({_ADDRESS_WORDS})\s*(?=[，,、。！？~…]|$)"
)
_ADDRESS_HEAD = re.compile(rf"^({_ADDRESS_WORDS})\s*[，,、呀啊呢]?\s*")


def _has_address(text):
    return bool(_ADDRESS_RE.search((text or "").strip()))


def _thin_address(text, recent=()):
    """去掉多余的称呼。真人不会每条都喊一声。

    - 称呼在句首且去掉后仍有内容：只在句子本身够长时剥（首句喊一声很自然）
    - 最近几条已经喊过：任何位置的呼语都收掉
    """
    text = (text or "").strip()
    if not text:
        return text

    m = _ADDRESS_HEAD.match(text)
    if m:
        rest = text[m.end():].strip()
        if rest and (recent or len(rest) >= 4):
            text = rest

    if recent and _ADDRESS_RE.search(text):
        stripped = _ADDRESS_RE.sub("", text)
        stripped = re.sub(r"^[，,、\s]+", "", stripped)
        stripped = re.sub(r"[，,、]\s*([。！？…~])", r"\1", stripped)
        stripped = re.sub(r"\s{2,}", " ", stripped).strip()
        # 剥完只剩标点就别剥了
        if re.search(r"[一-鿿A-Za-z0-9]", stripped):
            text = stripped

    return text


def _scan_json_obj(text, start=0):
    """从 start 开始找第一个 JSON 对象，按括号配对取完整片段。

    返回 (dict 或 None, 对象结束位置)。
    """
    text = str(text or "")
    i = text.find("{", start)
    if i < 0:
        return None, len(text)
    depth = 0
    in_str = False
    esc = False
    for j in range(i, len(text)):
        ch = text[j]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[i: j + 1]), j + 1
                except ValueError:
                    return None, j + 1
    return None, len(text)


def _auto_wrap_doc(text):
    """模型把 Word 的 JSON 直接甩出来、忘了写【文档】标记时，自动补上。

    只认同时有 title 和 content 的 JSON，避免误伤普通回复。
    模型的 JSON 里 content 常有裸换行，标准 json.loads 解析不了，
    所以先试标准解析，失败就用正则兜住。
    """
    s = str(text or "")
    if not s or "【文档】" in s or "[文档]" in s:
        return s
    if "{" not in s or '"content"' not in s:
        return s

    start = s.find("{")
    spec, end = _scan_json_obj(s)
    if not (isinstance(spec, dict) and spec.get("content") and spec.get("title")):
        # 兜底：裸换行的 JSON —— 直接按字段抠
        m_title = re.search(r'"title"\s*:\s*"((?:[^"\\]|\\.)*)"', s)
        m_file = re.search(r'"filename"\s*:\s*"((?:[^"\\]|\\.)*)"', s)
        m_body = re.search(r'"content"\s*:\s*"(.*)"\s*\}?\s*$', s, re.S)
        if not (m_title and m_body):
            return s
        try:
            content = m_body.group(1)
            # 只还原 \n \" 这类转义，不要走 unicode_escape（会把中文搞坏）
            content = (content
                       .replace("\\r\\n", "\n").replace("\\n", "\n")
                       .replace("\\t", "\t").replace('\\"', '"'))
        except Exception:  # noqa: BLE001
            content = m_body.group(1)
        if not content.strip():
            return s
        spec = {"title": m_title.group(1), "content": content}
        if m_file:
            spec["filename"] = m_file.group(1)
        end = len(s)

    before = s[:start].strip()
    after = s[end:].strip()
    wrapped = "【文档】" + json.dumps(spec, ensure_ascii=False)
    return "\n".join(x for x in (before, wrapped, after) if x)


_PC_TOPIC = re.compile(
    r"(电脑|磁盘|内存|CPU|空间|卡顿|卡死|进程|程序|软件|系统|"
    r"[C-Fc-f]:|盘|项目|代码|文件|目录|文件夹|路径|运行|编译|报错|日志|"
    r"显卡|温度|开机|关机|重启|安装|卸载|bug|错误|error|"
    r"空间不够|清理|满了|剩多少)",
    re.I,
)


_WANTS_MODEL = re.compile(
    r"(建(个|一个)?模型|画(个|一个)?模型|做(个|一个)?模型|三维|3D|"
    r"solidworks|sw|建模|零件图|工程图|按.{0,6}图.{0,6}建|"
    r"照.{0,4}图|这个零件|这个件)",
    re.I,
)


def _wants_model(text):
    """这句话是不是想让机器人照图建模。"""
    return bool(_WANTS_MODEL.search(str(text or "")))


def _needs_pc_context(text):
    """这句话是不是在聊电脑上的事。不是就别去查（查一次两秒多）。"""
    return bool(_PC_TOPIC.search(str(text or "")))


def _clean_reply(text, reasoning="", fallback=""):
    text = (text or "").strip()
    if not text:
        return fallback
    # 模型偶尔吐出自家协议碎片：]minimax[>、<tool_call>、[tool] 之类。
    # 这些绝不能让用户看到。
    #
    # 原来的正则只认 `]<]minimax[>[` 这一种完整形态，而实际吐出来的是
    # `]minimax[>`（少一对括号）—— 实测没被清掉，直接发到用户面前。
    # 这里把"名字夹在一对括号里、后面跟一个 >"的几种常见形态都收掉。
    text = re.sub(r"\]?\s*<\]\s*\w+\s*\[\s*>?\s*\[?\s*", "", text)
    text = re.sub(r"\]\s*\w{2,20}\s*\[\s*>\s*", "", text)
    text = re.sub(r"<\|?[a-zA-Z_/][^>|\n]{0,30}\|?>", "", text)
    text = re.sub(r"\[/?(?:tool_call|tool|function|result|INST)\]", "", text, flags=re.I)
    text = text.replace("]<]minimax[>[", "").replace("</]minimax[>[", "")
    text = re.sub(r"^(思考|Thinking|Reasoning)\s*[:：].*?(\n|$)", "", text, flags=re.S | re.I)
    text = re.sub(r"^(你|我)?(要发到微信|回复|消息)[:：]\s*", "", text)
    text = re.sub(r"^(正文|内容|回复|消息)\s*[:：]\s*", "", text)
    text = re.sub(r"^[:：]\s*", "", text)
    # 「主人」是早期提示词留下的称呼，用户明确说过不要这么叫。
    # 提示词已经全改了，这里兜底：万一模型旧习发作，替换掉再发。
    #
    # **注意后面那个"你"要吃掉重复**：直接把"主人"换成"你"，
    # "主人你好"会变成"你你好"（实测）。如果原文本来就是
    # "主人您/你…"，替换后不该再多一个你。
    text = re.sub(r"主人\s*[您你]?", "你", text)
    text = text.strip().strip('"“”')
    return text or fallback


class MemoryKeeper:
    """Nightly job: distil raw logs into a capped core memory."""

    def __init__(self, cfg, llm, memory):
        self.cfg = cfg
        self.llm = llm
        self.memory = memory

    def consolidate(self, date=None):
        date = date or datetime.now().strftime("%Y-%m-%d")
        rows = self.memory.todays_raw(date)
        if not rows:
            self.memory.prune()
            return {"ok": True, "skipped": "no_messages", "date": date}

        lines = []
        budget = int(self.cfg["memory"]["daily_input_max_chars"])
        used = 0
        for row in rows:
            who = row.get("sender") or "?"
            uid = row.get("sender_id") or "?"
            line = f"{row.get('ts')} [id={uid}] {who}: {row.get('text')}"
            if used + len(line) > budget:
                break
            lines.append(line)
            used += len(line)

        existing = json.dumps(
            {"global": self.memory.core["global"], "people": self.memory.core.get("people", {})},
            ensure_ascii=False,
        )[:2000]
        prompt = CONSOLIDATE_PROMPT.format(
            date=date, existing=existing, raw="\n".join(lines)
        )
        result = self.llm.chat_json(
            [{"role": "user", "content": prompt}],
            model=self.cfg["gateway"]["summary_model"],
            max_tokens=3000,
        )
        result = {
            "daily_summary": str(result.get("daily_summary") or "今天没有太多值得记的事。"),
            "global_facts": result.get("global_facts") or [],
            "style": result.get("style") or "",
            "people": result.get("people") or [],
        }
        self.memory.write_daily(date, result["daily_summary"])
        self.memory.apply_consolidation(result)
        self.memory.prune()
        return {
            "ok": True,
            "date": date,
            "people": len(result["people"]),
            "facts": len(result["global_facts"]),
        }
