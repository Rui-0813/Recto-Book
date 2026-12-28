"""把「从网页上复制下来的一段文字」切成一场对话。

为什么要单独一个模块
--------------------
``importer.py`` 处理的是**结构化**导出（json / zip），字段名是确定的；
这里处理的是**半结构化**的剪贴板文本，靠的是猜。两者的失败方式完全不同，
混在一起会让导入器越长越像一锅粥。

真实样本（豆包，2026-10-24 用户提供）暴露了两件事：

1. **没有「你 / 豆包」这样的说话人标签** —— 整页复制之后，AI 的回答和
   用户的追问首尾相接，中间只有一个空行。所以纯文本**无法可靠地**区分
   谁说的，只能切出段落，让人在预览里点一下。
2. **公式被打碎** —— 网页上的数学是 KaTeX 渲染出来的，复制成纯文本会
   变成 ``f(x)= \n⎩\n⎨\n⎧`` 这种碎片。

第 2 条在纯文本里救不回来；真正的解法是在前端读剪贴板的 ``text/html``，
从 ``<annotation encoding="application/x-tex">`` 里取回原始 LaTeX
（见 ``web/js/paste.js``）。这个模块只负责**已经拿到纯文本时的兜底**。

输出约定
--------
``{"messages": [{"role": "human"|"assistant", "text": str}], ...}``，
顺序即书里的顺序。``needs_roles`` 为真时，角色的默认值是猜的，
前端必须让用户确认或修改。
"""

from __future__ import annotations

import re

#: 页面上的杂项行：复制整页时一定会带上，但都不是对话内容。
#: 只删**整行完全相等**的，避免误伤正文。
_NOISE_LINES = {
    "ai 生成可能有误 请核实",
    "内容由 ai 生成，请仔细甄别",
    "复制",
    "点赞",
    "重新生成",
    "分享",
    "收起",
    "展开",
    "深度思考",
    "已深度思考",
    "停止生成",
    "继续生成",
    "编辑",
    "删除",
    "引用",
    "反馈",
}

#: 说话人标签 → 角色。键一律小写；比较前会把标签行去掉冒号、去空白。
_SPEAKERS = {
    # 中文界面
    "你": "human", "我": "human", "用户": "human",
    "你说": "human", "我说": "human", "提问": "human",
    "我：": "human",
    "豆包": "assistant", "kimi": "assistant", "通义": "assistant",
    "通义千问": "assistant", "文心一言": "assistant", "文心": "assistant",
    "元宝": "assistant", "腾讯元宝": "assistant", "deepseek": "assistant",
    "智谱": "assistant", "清言": "assistant", "回答": "assistant",
    "答": "assistant",
    # 英文界面
    "you": "human", "me": "human", "user": "human", "human": "human",
    "assistant": "assistant", "chatgpt": "assistant", "gpt": "assistant",
    "claude": "assistant", "ai": "assistant", "bot": "assistant",
}

#: 带冒号的标签行，「你：」也算。
_LABEL_RE = re.compile(r"^\s*([^\s:：]{1,12})\s*[:：]\s*$")
#: 「你：xxxx」这种一行里就带着内容的写法。
_INLINE_RE = re.compile(r"^\s*([^\s:：]{1,12})\s*[:：]\s*(\S.*)$")

#: 纯时间戳行：``2026-10-24 18:56`` / ``10月24日 18:56`` / ``18:56``。
_TS_RE = re.compile(
    r"^\s*(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s*)?"
    r"(\d{1,2}:\d{2}(:\d{2})?)?\s*$"
)


def _speaker_of(label: str) -> str:
    """标签 → 角色；不认识的返回空串。"""
    key = str(label or "").strip().strip(":：").strip().lower()
    return _SPEAKERS.get(key, "")


def _is_noise(line: str) -> bool:
    low = line.strip().lower()
    if not low:
        return False
    if low in _NOISE_LINES:
        return True
    # 只有时间、没有文字的行也是页面装饰
    return bool(_TS_RE.match(low)) and any(ch.isdigit() for ch in low)


def _clean(text: str) -> str:
    """行尾空白、零宽字符、多余空行 —— 都弄干净再进书。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace(" ", " ").replace("​", "")
    lines = [ln.rstrip() for ln in text.split("\n")]
    # 连续 3 个以上空行压成 2 个：复制整页会带出大量空白
    out: list[str] = []
    blanks = 0
    for ln in lines:
        if ln.strip():
            blanks = 0
            out.append(ln)
        else:
            blanks += 1
            if blanks <= 2:
                out.append("")
    return "\n".join(out).strip("\n")


def _by_markers(lines: list[str]) -> list[dict] | None:
    """有说话人标签时按标签切。标签少于 2 个就当作没有。"""
    messages: list[dict] = []
    role = ""
    buf: list[str] = []
    found = 0

    def flush():
        nonlocal buf
        if role and buf:
            text = "\n".join(buf).strip()
            if text:
                messages.append({"role": role, "text": text})
        buf = []

    for line in lines:
        stripped = line.strip()
        if _is_noise(stripped):
            continue
        # 1) 整行就是一个标签
        label = stripped
        m = _LABEL_RE.match(stripped)
        if m:
            label = m.group(1)
        role_hit = _speaker_of(label)
        if role_hit and (m or len(stripped) <= 12):
            flush()
            role = role_hit
            found += 1
            continue
        # 2) 「你：问题内容」这种一行带内容的
        m = _INLINE_RE.match(stripped)
        if m and _speaker_of(m.group(1)):
            flush()
            role = _speaker_of(m.group(1))
            found += 1
            buf = [m.group(2)]
            continue
        buf.append(line)

    flush()
    if found < 2 or not messages:
        return None
    return messages


#: AI 回答常见的开头（豆包会带 💡 / ✅，英文服务商带 Step / Answer）。
#: 命中就当回答 —— 比"长就是回答"更可靠，因为这些前缀是模型自己爱用的。
_AI_HEAD_RE = re.compile(
    r"^\s*(💡|✅|🔍|📌|📝|##|解答|解题|题目|答案|步骤|分析|结论|总结|"
    r"explanation|answer|solution|step\s*\d|summary)", re.IGNORECASE)


def _blocks(text: str) -> list[str]:
    """没有标签时按空行切段。"""
    raw = re.split(r"\n\s*\n", text)
    out = [b.strip() for b in raw if b.strip()]
    # 极短的碎片（页脚的一两个字符）并到上一段，别单独成一条消息
    merged: list[str] = []
    for b in out:
        if len(b) < 2 and merged:
            merged[-1] += "\n" + b
        else:
            merged.append(b)
    return _merge_headings(merged)


def _merge_headings(blocks: list[str]) -> list[str]:
    """把「💡解答」这种**单独成段的小标题**并回它下面的正文。

    豆包的复制结果是「💡解答」空一行、然后才是正文。按空行切会把标题
    和正文拆成两条消息 —— 一条只有 4 个字，读起来很别扭。
    只有命中 AI 常见标题的短段才并；「翻译题目」这种用户指令不该并。
    """
    out: list[str] = []
    i = 0
    while i < len(blocks):
        cur = blocks[i]
        nxt = blocks[i + 1] if i + 1 < len(blocks) else None
        if (nxt is not None and len(cur) <= 12
                and _AI_HEAD_RE.match(cur)):
            out.append(cur + "\n" + nxt)
            i += 2
        else:
            out.append(cur)
            i += 1
    return out


def _guess_role(block: str) -> str:
    """没有标签时的默认判断 —— 只是**初值**，前端必须让用户改。

    用户的发言通常很短（"翻译题目"、"继续"、"再算一遍"），或者带问号；
    AI 的回答通常长，且常以 💡 / 解答 / Step 之类开头。
    猜错的代价只是点一下，所以规则保持简单、可解释。
    """
    body = block.strip()
    if _AI_HEAD_RE.match(body):
        return "assistant"
    if len(body) <= 60 and ("?" in body or "？" in body):
        return "human"
    if len(body) <= 24:
        return "human"
    return "assistant"


def split_plain(text: str) -> dict:
    """纯文本 → ``{messages, needs_roles, chars, warnings}``。"""
    cleaned = _clean(text or "")
    if not cleaned.strip():
        return {"messages": [], "needs_roles": False, "chars": 0, "warnings": []}

    lines = cleaned.split("\n")
    messages = _by_markers(lines)
    needs_roles = False
    warnings: list[str] = []

    if messages is None:
        blocks = _blocks(cleaned)
        messages = [{"role": _guess_role(b), "text": b} for b in blocks]
        needs_roles = True
        warnings.append("no_speaker_markers")
        if len(blocks) == 1:
            warnings.append("single_block")

    chars = sum(len(m["text"]) for m in messages)
    return {
        "messages": messages,
        "needs_roles": needs_roles,
        "chars": chars,
        "warnings": warnings,
    }
