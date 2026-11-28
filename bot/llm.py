import json
import re
import urllib.error
import urllib.request

_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)

# 模型把自己的分析过程当正文输出的迹象。hy4-preview 尤其爱这样：
# "1. **分析请求**：* 目标：..." 整段推理全吐出来，真正的转录在后面。
_SELF_TALK = re.compile(
    r"^\s*(?:"
    r"\d+[.、)]\s*\**\s*(?:分析请求|扫描图像|提取文字|自我修正|检查|整理|推理)\b"
    r"|\**\s*(?:分析请求|自我修正|推理过程|思考过程|让我|我来|首先|步骤)\s*\**\s*[:：]"
    r")",
    re.M,
)


def _strip_model_self_talk(text):
    """把「我先分析一下……」这类自言自语切掉，只留真正的内容。

    做法：找第一个像"内容"而不是"思路"的行，从那里开始。
    找不到明显的思路段就原样返回，宁可留着也不误删正文。
    """
    if not text:
        return text

    lines = text.split("\n")
    # 前 40 行里找"思路段结束"的位置
    last_plan_line = -1
    for i, line in enumerate(lines[:40]):
        if _SELF_TALK.search(line):
            last_plan_line = i

    if last_plan_line < 0:
        return text.strip()

    # 思路段之后，第一条非空且不是思路续行的，视为正文起点
    for i in range(last_plan_line + 1, len(lines)):
        s = lines[i].strip()
        if not s:
            continue
        if _SELF_TALK.search(s):
            continue
        # 缩进的 * / - 多半还是思路里的子项，跳过
        if lines[i].startswith(("    ", "\t")) and s.startswith(("*", "-", "·")):
            continue
        return "\n".join(lines[i:]).strip()
    return text.strip()


# 各模型支持的推理强度（从 /v1/models 读到的，实测不可乱传）
# 固定档位的模型传了会 400，所以只对可调的下发
REASONING = {
    "deepseek-v4-pro":    "xhigh",
    "deepseek-v4.1-flash":"max",
    "glm-5.2":            "xhigh",
    "glm-5.3":            "max",
    "glm-5.3-flash":      "max",
    "kimi-k3-1":          "xhigh",
    "kimi-k2.8-preview":  "max",
    "kimi-k3.1-pro":      "max",
    "step-5-preview":     "high",
    "minimax-m3.1-flash": "max",
    "space-bunny":        "max",
    "hy3":                "high",
    "hy4-preview":        "high",
    # 固定档位，不能传：glm-5.1 / glm-5v-turbo / minimax-m3 /
    #                  kimi-k2.6 / kimi-k2.7 / mimo-v2.6-pro
}


class LLMError(RuntimeError):
    pass


class LLM:
    def __init__(self, base_url, model, api_key="", timeout=120,
                 summary_model=None, vision_model=None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.summary_model = summary_model or model
        self.vision_model = vision_model or ""
        self.api_key = api_key
        self.timeout = timeout

    def chat(self, messages, model=None, temperature=0.8, max_tokens=2048,
             json_mode=False, effort=None):
        payload = {
            "model": model or self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        # 默认按模型能力用最强推理；调用方可以显式指定（评测/低延迟场景）
        use = effort or REASONING.get(payload["model"])
        if use:
            payload["reasoning_effort"] = use
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=body, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise LLMError(f"HTTP {exc.code}: {detail}") from exc
        except Exception as exc:  # noqa: BLE001 - surface any transport failure
            raise LLMError(f"请求失败: {exc}") from exc

        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError) as exc:
            raise LLMError(f"响应格式异常: {str(data)[:300]}") from exc
        return {
            "text": (message.get("content") or "").strip(),
            "reasoning": (message.get("reasoning_content") or "").strip(),
            "usage": data.get("usage") or {},
        }

    def chat_json(self, messages, model=None, max_tokens=2048, temperature=0.3,
                  effort=None):
        result = self.chat(
            messages, model=model, temperature=temperature, max_tokens=max_tokens,
            json_mode=True, effort=effort,
        )
        return parse_json(result["text"])

    # 按图片类型选描述提示词
    _DESC_CHAT = (
        "把这张图里的信息原样提取出来，给另一个模型用，它看不到图。\n"
        "要求：\n"
        "1. 图里有文字就逐字抄下来，不要概括、不要省略、不要改成自己的话。\n"
        "2. 保留原来的分段、编号、标题。长内容照抄，宁可长也别漏。\n"
        "3. 如果图里嵌套了截图、卡片、缩略图（比如聊天记录里的作业页面），"
        "要单独把那些小图里的文字读出来，标成「嵌入图1」「嵌入图2」。"
        "不要只写一句「[图片]」就跳过——那正是最关键的内容。\n"
        "4. 看不清的字写「看不清」，不要猜，也不要编造图里没有的内容。\n"
        "5. 直接输出内容，不要说「这张图片」「图中显示」这类开场白。\n"
        "6. 不要写分析过程、不要列你的步骤。第一行就必须是图里的内容。"
    )

    # 工程图：要求精确到能据此重建
    _DESC_ENGINEERING = """这是一张工程图/三维模型截图。请精确描述，用以下格式，每项一行：

图形：列出所有几何形状及数量（矩形/圆/直线/圆弧/多边形），圆形要说明是否相交、同心、相切
尺寸：逐字抄下图上所有的数字（包括单位），不要省略、不要近似
文字：逐字抄下图上所有的文字（中文和英文都要），一个字都不能改
结构：如果是三维模型，说明它是什么零件、有哪些特征（孔/槽/折边/倒角/凸台）
颜色：主体和背景的颜色

要求：
- 数字和文字必须原样，不要换算、不要猜测
- 看不清的地方写"看不清"，不要编造
- 不要评价、不要给建议，只描述看到的
- **直接给结果，不要复述这些要求，不要说明你在做什么**"""

    # 判断是不是工程图：看文件名和上下文
    _ENG_HINTS = ("solidworks", "cad", "图纸", "模型", "零件", "preview",
                  "view", "render", "dxf", "stl", "sldprt")

    def describe_image(self, b64_data, mime="image/jpeg", model=None,
                       max_tokens=2000, hint="", engineering=None):
        """看清图片内容。

        hint 可以是文件名或用户的话，用来判断是不是工程图——
        工程图用更严格的提示词（要求逐字抄尺寸和文字）。
        engineering=True/False 可强制指定。
        """
        h = (str(hint) + " " + str(mime)).lower()
        if engineering is None:
            engineering = any(k in h for k in self._ENG_HINTS)

        prompt = self._DESC_ENGINEERING if engineering else self._DESC_CHAT
        # 不做字数截断：作业题目、聊天记录、报错日志有多长都要完整抄下来，
        # 截断等于把关键信息砍掉，下游模型只能瞎猜。

        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": f"data:{mime};base64,{b64_data}"}},
                ],
            }
        ]
        # 视觉模型单独可配：没配就跟着 summary_model
        use = model or self.vision_model or self.summary_model
        result = self.chat(
            messages, model=use,
            temperature=0.1, max_tokens=max_tokens,
        )
        text = (result["text"] or result["reasoning"] or "").strip()
        return _strip_model_self_talk(text)


def parse_json(text):
    if not text:
        raise LLMError("模型返回为空")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    match = _JSON_BLOCK.search(text)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass
    raise LLMError(f"无法解析 JSON: {text[:300]}")
