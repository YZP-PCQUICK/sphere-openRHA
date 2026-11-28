"""统一的参数取值：让模型写哪种叫法都能识别。

问题来源：
各工具手动写 `spec.get("path")`、`spec.get("name")`、`spec.get("keyword")`，
同一个意思有三四种叫法。模型写错一个就静默失败，排查很久才发现
（比如【发文件】只认 path，模型写 name 就找不到文件）。

这里按语义分组，每组给一堆别名。工具只需要说"我要一个文件路径"，
不用关心模型具体写的哪个词。
"""
import re

# 每组：语义 -> 可能的字段名（按优先级）
_ALIASES = {
    "path": ("path", "file", "filepath", "file_path", "src", "source",
             "target", "目标", "路径"),
    "name": ("name", "who", "title", "app", "软件", "名字", "名称"),
    "keyword": ("pattern", "keyword", "query", "q", "关键词", "关键字"),
    "text": ("text", "content", "message", "msg", "body", "内容", "消息"),
    "op": ("op", "action", "operation", "动作", "操作"),
    "url": ("url", "link", "href", "网址", "链接"),
    "amount": ("width", "height", "thickness", "radius", "size", "count",
               "limit", "seconds", "wait"),
}

# 要丢弃的控制字符（\t \n \r 另有还原规则，见 _clean）
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# 任何一种控制字符都要触发还原，包括 \t \n \r
_CTRL_ANY = re.compile(r"[\x00-\x1f]")


# 只有这些语义的字段做控制字符还原（路径里 \t \n 是 JSON 转义残留）
_CLEAN_SEMANTICS = ("path",)


def _clean(value):
    """路径里的控制字符还原（\\t \\n 被 JSON 吃掉的坑）。

    注意：JSON 解析后 "E:\\\\PCB\\\\tenman" 里的 \\t 会变成真制表符，
    所以这里要把 TAB 换回 "\\t" 两个字符。
    """
    if not isinstance(value, str):
        return value
    if not _CTRL_ANY.search(value):
        return value
    BACK = {"\t": "t", "\n": "n", "\r": "r", "\b": "b", "\f": "f"}
    out = []
    for ch in value:
        if ch in BACK:
            out.append("\\" + BACK[ch])
        elif _CTRL.match(ch):
            continue
        else:
            out.append(ch)
    return "".join(out)


def _norm_key(k):
    """filePath / file_path / FILEPATH 都归一成 filepath。"""
    return str(k or "").lower().replace("_", "").replace("-", "")


def get(spec, semantic, default=""):
    """按语义取参数。取不到返回 default。

    只有 path 类字段会做控制字符还原：正文里的换行是合法的，
    不能把 message 的 "\\n" 改成两个字面字符。
    """
    if not isinstance(spec, dict):
        return default

    def _take(v):
        return _clean(v) if semantic in _CLEAN_SEMANTICS else v

    for key in _ALIASES.get(semantic, (semantic,)):
        if key in spec and spec[key] not in (None, ""):
            return _take(spec[key])
    # 兜底：去下划线、大小写后比对（filePath / PATH / file_path）
    want = _norm_key(semantic)
    for k, v in spec.items():
        if v in (None, ""):
            continue
        if _norm_key(k) == want:
            return _take(v)
    # 再宽松一层：别名也做归一化比对
    aliases = {_norm_key(a) for a in _ALIASES.get(semantic, (semantic,))}
    for k, v in spec.items():
        if v in (None, ""):
            continue
        if _norm_key(k) in aliases:
            return _take(v)
    return default


def require(spec, *semantics):
    """一次取多个必需参数。返回 (值 dict, 缺失的语义名列表)。"""
    got, missing = {}, []
    for s in semantics:
        v = get(spec, s, "")
        if v in (None, ""):
            missing.append(s)
        else:
            got[s] = v
    return got, missing


# 给模型看的字段名说明：告诉他标准写法
FIELD_HINT = {
    "path": "path（文件或目录的完整路径）",
    "name": "name（人名、软件名或对象名）",
    "keyword": "pattern（搜索关键词，至少两个字）",
    "text": "text（消息内容或正文）",
    "url": "url（完整网址，http/https 开头）",
}

# 解析后补齐规范字段名用的同义词表。
#
# 和 _ALIASES 的区别：这张表会「写回」spec（新增 key，绝不覆盖已有的），
# 所以只收不会和其它工具撞车的同义词。
# 特意排除 target/width/limit 这类被别的工具当真字段用的词。
_CANON = {
    "path": ("file", "filepath", "file_path", "src", "source", "路径", "目标"),
    "name": ("who", "app", "软件", "名字", "名称"),
    "keyword": ("pattern", "query", "q", "关键词", "关键字"),
    "text": ("content", "message", "msg", "body", "内容", "消息"),
    "url": ("link", "href", "网址", "链接"),
}


def canon(spec):
    """给 spec 补上规范字段名，让 `spec.get("path")` 这类硬编码取值也能命中。

    只新增、不覆盖：标准名已经存在时原样保留。
    这样模型写 filePath / 文件路径 / file 都能被所有工具认出来。
    """
    if not isinstance(spec, dict):
        return spec
    for canonical, synonyms in _CANON.items():
        if spec.get(canonical) not in (None, ""):
            continue
        for syn in synonyms:
            v = spec.get(syn)
            if v not in (None, ""):
                spec[canonical] = v
                break
            # 大小写/下划线变体：filePath、File_Path
            norm = _norm_key(syn)
            for k, val in spec.items():
                if val in (None, "") or _norm_key(k) != norm:
                    continue
                spec[canonical] = val
                break
            if spec.get(canonical) not in (None, ""):
                break
    return spec
