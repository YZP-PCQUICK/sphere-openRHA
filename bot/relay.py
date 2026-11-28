"""任务结果转述：把工具的技术产出，变成她自己的话。

为什么需要这层：
工具适配器完成任务后，原来直接发「弄好了，底板.SLDPRT：100×60×20 毫米，
SLDPRT 存好了（65 KB）。文件在 E:\\...\\底板.SLDPRT」——这是工程日志，
不是中学生说话。这一层让前置模型用自己的语气转述一遍。

关键约束（防止润色变味）：
1. **不能编造**。给模型的只有「事实清单」，没写进去的它不能说。
2. **不能加戏**。不加感叹、不加承诺、不说"我下次..."。
3. **失败了就说失败**，不许把失败说得像成功。
4. **保留关键信息**：文件名、尺寸、错误原因，但可以用更自然的方式说。
5. **模型调用失败就退回原文**。润色是锦上添花，不能因为它挂掉就不回消息。
"""

import random

# 转述提示词：只给它事实，不许发挥
RELAY_PROMPT = """{persona}

你刚帮对方做完一件事，现在要告诉他。用你平时的说话方式，1~2 句。

【你刚做完的事】
{fact}

【硬性要求】
- 只能用上面写的事实，不许补充、不许猜测、不许编造细节
- 不要提"任务""执行""处理""完成"这类词
- 不要列清单、不要用 Markdown、不要加 emoji
- 成功就说成功，失败就说失败，别粉饰
- 路径和数字必须保留，但可以说得更口语
- 最多两句，别啰嗦

【说话风格】
{style_hint}

直接输出你要说的话。"""


_STYLE_STUDENT = """- 你是中学生，跟家里人说话，别用"已转成""保存在"这种书面语
- 口语点：「弄好啦」「存到 xxx 了」「没搞成」
- 别每次都用同一个开头。可以试试这些（也可以自己想）：
  「弄好啦」「搞定了」「好了」「建完了」「哎，弄好了」
  或者直接说结果不打招呼：「120x80x15 的零件建好了，在 xxx」"""

_STYLE_ASSISTANT = """- 你是在汇报工作，平实、准确、不寒暄
- 直接说结果，例如：「已放到 E:\\...\\PCB」「查到 5 个目录：...」「没查成，路径不在允许范围」
- 不要用「啦」「呀」「哦」，不要卖萌，不要感叹
- 不要加"我帮你""已经为您"这类客套
- 路径和数字必须一字不差地保留"""


class Relay:
    """把工具结果转述成人话。"""

    def __init__(self, cfg, llm, model=None):
        self.cfg = cfg.get("relay") or {}
        self.llm = llm
        # 润色单独可配：默认跟回复模型，也可以用更便宜/更快的
        self.model = (model or (cfg.get("senses") or {}).get("relay_model")
                      or cfg["gateway"].get("reply_model"))
        self.enabled = bool(self.cfg.get("enabled", True))
        self.full_cfg = cfg
        b = cfg.get("bot") or {}
        self.persona = (
            f"你是「{b.get('name') or '大肥鱼'}」，{b.get('profile') or '一个读中学的女孩子'}。"
            + (b.get("persona") or "").split(chr(10))[0]
        )

    def persona_for(self, person_key=""):
        """按人取口吻。助手不该用中学生的「啦」「呀」。"""
        b = (self.full_cfg.get("bot") or {})
        p = (b.get("personas") or {}).get(person_key) or {}
        if p.get("style_variant") == "assistant":
            return (
                f"你是「{p.get('name') or 'Pearl'}」，{p.get('profile') or '一个助手'}。"
                "说话简洁专业，直接给结论，不用语气词，不卖萌。"
            )
        return self.persona

    def _is_assistant(self, person_key):
        """这个人用的是不是助手人设。"""
        b = (self.full_cfg.get("bot") or {})
        p = (b.get("personas") or {}).get(person_key) or {}
        return p.get("style_variant") == "assistant"

    def _guess_key(self, blob):
        """从文本里猜这是谁。认不出就返回空（用默认人格）。"""
        b = (self.full_cfg.get("bot") or {})
        for key, ent in (b.get("identities") or {}).items():
            wx = str(ent.get("wechat") or "")
            if wx and wx in blob:
                return key
        # 只有一个人配了助手人设时，默认就是他
        personas = b.get("personas") or {}
        for key, p in personas.items():
            if p.get("style_variant") == "assistant":
                return key
        return ""

    def status(self):
        if not self.enabled:
            return "结果转述已关闭（直接发原文）"
        return f"结果转述已开启（{self.model}）"

    def humanize(self, fact, fallback, person_key=""):
        """把事实清单转成人话。失败就返回 fallback（原文）。"""
        if not self.enabled or not fact:
            return fallback

        # person_key 没给就尽量猜：传进来的可能是微信号或 father/mother
        if not person_key:
            person_key = self._guess_key(str(fact) + str(fallback))

        assistant = self._is_assistant(person_key)
        msg = [{"role": "user",
                "content": RELAY_PROMPT.format(
                    persona=self.persona_for(person_key),
                    style_hint=_STYLE_ASSISTANT if assistant else _STYLE_STUDENT,
                    fact=str(fact)[:600])}]
        text = ""
        # 最多试两次：思考型模型偶尔把预算吃光导致正文为空
        for attempt in range(2):
            try:
                res = self.llm.chat(
                    msg, model=self.model, max_tokens=300,
                    temperature=0.7 + attempt * 0.2,
                )
                text = (res.get("text") or "").strip()
                if text:
                    break
            except Exception:  # noqa: BLE001
                continue
        if not text:
            return fallback
        try:
            _ = res
            # 清理：去掉可能的前缀和引号
            for bad in ("思考：", "回复：", "输出："):
                if text.startswith(bad):
                    text = text[len(bad):].strip()
            text = text.strip('"“”\'')
            # 太短或者像是模型的话（含"作为"），就当失败
            if len(text) < 2 or "作为" in text[:10]:
                return fallback
            return text[:400]
        except Exception:  # noqa: BLE001 - 润色失败不能挡住消息
            return fallback


def build_fact(kind, **kw):
    """拼一份「事实清单」给转述层。

    只放确凿的信息，宁可少写也不能编。
    """
    if kind == "sldprt_create":
        dims = kw.get("dims") or []
        bits = []
        if dims:
            bits.append(f"尺寸 {dims[0]:g}×{dims[1]:g}×{dims[2]:g} 毫米")
        bits.append(f"文件已保存：{kw.get('path')}")
        if kw.get("stl"):
            bits.append("另外导出了一份 STL，可以直接 3D 打印")
        return "在 SolidWorks 里建好了一个零件。" + "；".join(bits)

    if kind == "export":
        return (
            f"把 {kw.get('name')} 转成了 {kw.get('fmt')} 格式，"
            f"文件 {kw.get('kb', 0):.0f} KB，保存在 {kw.get('path')}"
        )

    if kind == "cad_draw":
        return (
            f"画好了一张 CAD 图纸，{kw.get('n', 0)} 个图元，"
            f"保存为 {kw.get('path')}"
        )

    if kind == "origin_plot":
        return f"用 Origin 画好了一张图，{kw.get('n', 0)} 个数据点"

    if kind == "keil_build":
        return f"编译完成了。{kw.get('summary')}"

    if kind == "keil_download":
        return f"固件烧录到板子上了。{kw.get('summary')}"

    if kind == "blender":
        return f"用 Blender 建好了 3D 模型，{kw.get('n', 0)} 个物体"

    if kind == "image":
        return f"图片处理好了，{kw.get('op')} 完成，存成了 {kw.get('path')}"

    if kind == "gui":
        return f"在「{kw.get('window')}」里操作了 {kw.get('n', 0)} 步"

    if kind == "launch":
        return kw.get("note") or "软件打开了"

    if kind == "openclaw":
        return f"外面的帮手做完了，结果是：{kw.get('text', '')[:300]}"

    if kind == "delegate":
        return f"改完代码了，动的是 {kw.get('files', '')}"

    if kind == "fail":
        return f"这件事没做成。原因是：{kw.get('error', '未知错误')[:200]}"

    return str(kw.get("text") or "")
