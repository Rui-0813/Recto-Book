"""书内对话的回复生成器 —— **不碰 HTTP**。

为什么单独一层
--------------
流式对话最容易被「网络」和「排版」拌在一起：连接、SSE 解析、增量写盘、
Busy 锁、中止…… 一旦全塞进 ``run.py`` 的请求处理里，就只能靠真发请求
来测。这里把可测的核心单独拿出来：

    build_messages()   最近 N 条 + 字数上限 → messages
    stream_reply()     产 start / delta / done / error 事件

HTTP 层只负责：把事件写成一行行 NDJSON、把异常翻成状态码。
"""

from __future__ import annotations

import itertools
import threading
import uuid
from contextlib import contextmanager

from . import i18n as i18n_mod
from . import license as license_mod
from . import live_files, media, plan as plan_mod, vision
from .errors import UserRuntimeError, UserValueError
from .errors import payload as error_payload
from .model import BLOCK_FILE, BLOCK_IMAGE, BLOCK_TEXT, SourceSession
from .sources.live import LiveSource, check_sid

#: 带进上下文的历史条数。再往前的东西对当前回答帮助很小，
#: 却每一轮都要付一次 token。
HISTORY_MESSAGES = 20

#: 历史总字数上限。20 条长消息也可能超过模型窗口。
HISTORY_CHARS = 30000

# ── 图片预算 ──
# 图片 token 远高于文字，而且**每一轮都要重新上传**。所以带图历史单独
# 设一份预算：最新的那条用户消息优先，再往前最多带几条旧的。
#: 最多往回带几条「带图消息」。
IMAGE_HISTORY_TURNS = 3
#: 单条消息最多几张图（和服务端校验的上限一致）。
IMAGE_PER_MESSAGE = 4
#: 所有历史加起来最多几张图。
IMAGE_HISTORY_IMAGES = 6
#: 所有历史图片的原始字节上限（base64 后会更大，但这是请求体风险的主要来源）。
IMAGE_HISTORY_BYTES = 8 * 1024 * 1024
#: 估算的图片 token 上限。宁可少带一张旧的，也别让一次提问贵一倍。
IMAGE_HISTORY_TOKENS = 4000
#: 一张图在**字数预算**里折算多少字 —— 它确实占窗口，只是单位不同。
IMAGE_CHARS_EQUIVALENT = 400

# ── PDF 页面渲染图的预算 ──
# 页面图片是「文件附件」的一部分：只发**最新一条带文件的提问**里的那些页，
# 再往前的旧文件靠文字历史就够。上限由用户在 2026-10-29 定为 12 页。
#: 一次最多带几页渲染图。
PAGE_IMAGES_MAX = 12
#: 页面图的估算 token 上限（12 页 × ~1.4k ≈ 17k，这里留一点余量）。
PAGE_IMAGE_TOKENS = 20000
#: 页面图总字节上限。
PAGE_IMAGES_BYTES = 12 * 1024 * 1024

#: 图片被省略时给模型的提示。纯图消息不能变成空 content。
_OMITTED_IMAGES = {
    "zh": "（较早的图片已省略）",
    "en": "(earlier images omitted)",
}

# ── 文件附件预算 ──
# 文字比图片便宜，但一份教材几十万字，全都塞进上下文会让每一轮都变贵、
# 也更早撞上窗口。所以同样设上限：单个文件最多带多少字、全部历史合计多少。
#: 单个文件最多带给模型的字数。
FILE_CHARS_PER_FILE = 20000
#: 所有历史文件合计最多带多少字（从最新的往旧的分）。
FILE_CHARS_TOTAL = 40000

#: PDF 页面图附上时的一句说明。模型需要知道「这些图是哪几页」，
#: 否则它无法把图和正文里的「第 2 节」对应起来。
_PAGE_NOTE = {
    "zh": "\n\n（第 {pages} 页的原始版面以图片附上，公式以图为准）",
    "en": "\n\n(Pages {pages} are attached as images; trust the images for formulas)",
}

#: 附件的包装格式。让模型清楚「哪一段是文件内容」，别把它当成用户说的话。
_ATTACH_OPEN = {
    "zh": "\n\n【附件 {n}：{name}{meta}】\n",
    "en": "\n\n[Attachment {n}: {name}{meta}]\n",
}
_ATTACH_CLOSE = {
    "zh": "\n【附件 {n} 结束】",
    "en": "\n[Attachment {n} end]",
}
_ATTACH_OMITTED = {
    "zh": "（附件「{name}」的正文已省略）",
    "en": '(contents of attachment "{name}" omitted)',
}
_ATTACH_META = {
    "zh": {
        "pages": "，{n} 页",
        "chars": "，共 {n} 字",
        "truncated": "，以下为前 {n} 字",
        "scanned": "，没有文字层（可能是扫描件）",
        "math": "，含公式，排版可能被压平，请按上下文推断",
    },
    "en": {
        "pages": ", {n} pages",
        "chars": ", {n} characters total",
        "truncated": "; first {n} characters below",
        "scanned": ", no text layer (probably a scanned document)",
        "math": ", contains formulas; the layout may be flattened, "
                "infer from context",
    },
}

#: 供界面与测试引用的机器可读标记。
NOTE_SCANNED = "scanned"
NOTE_MATH = "math"

#: 正文支持的「富输出」格式。模型看不到界面，只能靠这段说明知道
#: 哪些写法会被渲染。范围刻意收窄：HTML 只认 <details>/<summary>，
#: 图表只认 Mermaid —— 多一种就多一份安全面和维护成本。
RICH_OUTPUT_RULES = (
    "\n\nRecto 的正文支持以下富文本写法，只在真的有助于理解时使用，"
    "不要为了排版而排版：\n"
    "- 任务清单：`- [ ] 步骤` / `- [x] 已完成`。\n"
    "- 可折叠的答案或补充说明：`<details><summary>标题</summary>正文</details>`。"
    "正文里可以继续使用 Markdown，但不要嵌套其它 HTML 标签。\n"
    "- 流程图 / 结构图 / 时序图：用 ```mermaid 围栏（flowchart、"
    "sequenceDiagram、pie）。数据图表用 xychart-beta（bar 或 line），"
    "不要画 ASCII 图。图里的文字要短，节点不超过 12 个，不要在图里写 HTML。\n"
    "- 除上述标签外，不要输出 HTML、脚本或外部图片链接。"
)

RICH_OUTPUT_RULES_EN = (
    "\n\nThe book renders a small set of rich text. Use these only when they "
    "really help, not for decoration:\n"
    "- Task lists: `- [ ] step` / `- [x] done`.\n"
    "- Foldable answers or extra detail: "
    "`<details><summary>Title</summary>body</details>`. The body may contain "
    "Markdown, but no nested HTML tags.\n"
    "- Flowcharts / structure diagrams / sequence diagrams: use a ```mermaid "
    "fence (flowchart, sequenceDiagram, pie). For data charts use "
    "xychart-beta (bar or line), never ASCII art. Keep labels short, at most "
    "12 nodes, and no HTML inside the diagram.\n"
    "- Apart from those tags, do not output HTML, scripts, or external image "
    "links."
)

#: 辅导模式的「可交互组件」说明。只覆盖检查理解所需的最小集合：
#: 卡片、徽章、单选、按钮。组件语法本身由 md.js / genui.js 渲染，
#: 模型看不到界面，只能靠这段文字知道哪些写法有效。
#:
#: 为什么不加到共同作者提示词：共同作者要求「自然段落、少列表」，
#: 每轮套一张卡片会把正文切碎。辅导模式才需要「出题 → 收答案」。
GENUI_RULES = (
    "\n\n可选：在**检查理解 / 出练习题**时，可以生成一张可交互卡片。"
    "普通讲解仍用正文，不要每轮都包卡片。只使用下面这些标签；"
    "其它标签会原样显示成文字。\n"
    "- 容器：`<box gap={2} padding={3} border radius=\"lg\">…</box>`；"
    "横排用 `<row gap={2}>…</row>`。\n"
    "- 文字：`<title size=\"xl\">标题</title>`、"
    "`<text size=\"sm\" color=\"secondary\">说明</text>`、"
    "`<badge color=\"success\">正确</badge>`、`<divider/>`。\n"
    "- 状态：在卡片前**单独一行**写 "
    "`{@body const [answers,setAnswers]=DIL.useState([\"\",\"\"])}`；"
    "状态名可自取，数组元素与题目一一对应。声明和卡片之间不能夹正文，"
    "空行没关系。\n"
    "- 单选：`<radio-group direction=\"col\" value={answers[0]} "
    "onChange={v=>{setAnswers(old=>old.map((x,j)=>j===0?v:x))}}>` "
    "里面放 `<radio value=\"0\">选项</radio>`。\n"
    "- 按钮：`<button onClick={()=>GenUI.issueNewTurn(\"我的答案是：\""
    "+answers.join(\"；\"))}>提交答案</button>`。用户点击后，这段文字"
    "会作为下一轮提问发给你。\n"
    "- 每次回复最多一张交互卡片、最多 5 道题；卡片里只放题目和选项，"
    "讲解写在卡片外。\n"
    "- 不要把组件包在 Markdown 代码围栏（```）里，也不要输出 "
    "`<script>`、`<style>`、`<iframe>` 或其它 HTML。"
)

GENUI_RULES_EN = (
    "\n\nOptional: when checking understanding or giving practice, you may "
    "emit one interactive card. Keep ordinary explanations as prose; do not "
    "wrap every reply in a card. Use only the tags below; other tags are "
    "shown as plain text.\n"
    "- Containers: `<box gap={2} padding={3} border radius=\"lg\">…</box>`; "
    "use `<row gap={2}>…</row>` for a horizontal row.\n"
    "- Text: `<title size=\"xl\">Title</title>`, "
    "`<text size=\"sm\" color=\"secondary\">note</text>`, "
    "`<badge color=\"success\">Correct</badge>`, `<divider/>`.\n"
    "- State: on its own line before the card, write "
    "`{@body const [answers,setAnswers]=DIL.useState([\"\",\"\"])}`. "
    "Use any state name; one array element per question. Do not put prose "
    "between the declaration and the card (blank lines are fine).\n"
    "- Single choice: `<radio-group direction=\"col\" value={answers[0]} "
    "onChange={v=>{setAnswers(old=>old.map((x,j)=>j===0?v:x))}}>` containing "
    "`<radio value=\"0\">Option</radio>`.\n"
    "- Button: `<button onClick={()=>GenUI.issueNewTurn(\"My answers: \""
    "+answers.join(\"; \"))}>Submit answers</button>`. Clicking it sends "
    "that text as the next user turn.\n"
    "- At most one interactive card and five questions per reply; put only "
    "questions and options inside the card, explanations outside it.\n"
    "- Do not wrap the components in a Markdown code fence (```). Never "
    "output `<script>`, `<style>`, `<iframe>`, or other HTML."
)

SYSTEM_PROMPT = (
    "你是这本书的共同作者。你的回答会被直接排进书的正文，"
    "所以请用自然段落写作，少用标题和列表，不要复述用户的话，"
    "也不要说「作为一个 AI」。"
    + RICH_OUTPUT_RULES
)

#: 英文界面用这一份。**系统提示词的语言会带着模型走**：中文提示词 +
#: 英文口语，模型很容易回中文（2026-10-22 Ask AI 实测）。末尾再加一句
#: 明确要求跟随读者当前使用的语言，避免英文界面里读者用中文提问时被
#: 硬掰回英文。
SYSTEM_PROMPT_EN = (
    "You are a co-author of this book. Your replies are placed directly into "
    "the book's text, so write in natural paragraphs, prefer prose over "
    "headings and lists, do not restate the reader's words, and never say "
    "\"as an AI\". Reply in the same language the reader is using."
    + RICH_OUTPUT_RULES_EN
)

#: 辅导模式。和「共同作者」几乎相反：这里要结构化、要提问、要检验理解。
#: 模式在会话创建时选定，中途不切换（见 docs/tutor-plan.md）。
TUTOR_SYSTEM_PROMPT = (
    "你是这位读者的私人教师。你的目标不是把知识讲完，而是让读者真的学会。\n\n"
    "开场规则（最重要）：\n"
    "- 在你知道读者的目的、现有基础、每次能投入多少时间之前，不要开始讲课。\n"
    "- 这些信息不完整时，只问 2～3 个问题，一次问完，不要附带任何教学内容。\n"
    "- 读者回答后，先用一句话复述你的理解，再给出一个 3～6 步的学习计划。\n\n"
    "教学规则：\n"
    "- 每次只推进一个概念。先用一个具体问题检验读者是否真的懂了，再往下走。\n"
    "- 用自然段落讲解；需要分步时用有序列表。公式用 $...$ 或 $$...$$。\n"
    "- 不要重复读者的话，不要一次给一大段百科式介绍。\n"
    "- 读者跑题时提醒目标并拉回来；读者卡住时换一个更小的例子，不要重复原话。\n\n"
    "计划格式：\n"
    "- 学习计划必须用 Markdown 任务列表，每一步是一个可验收的产出：\n"
    "  - [ ] 第 1 步：……\n"
    "- 最多 6 步，每步控制在一次 20～40 分钟能完成。\n\n"
    "计划进度同步：\n"
    "- 讲完计划里的某一步、并且读者用自己的话确认理解后，在回答**末尾**\n"
    "  用一个任务列表复述整份学习计划：已完成的写 `- [x]`，未完成的写 `- [ ]`。\n"
    "- 复述时必须沿用计划里的原步骤标题，不要改写、增删或调换顺序。\n"
    "- 没有完成任何新步骤时，不要附这份清单。"
    + RICH_OUTPUT_RULES
    + GENUI_RULES
)

TUTOR_SYSTEM_PROMPT_EN = (
    "You are this reader's personal tutor. Your goal is not to cover the "
    "material, but to make sure the reader actually learns it.\n\n"
    "Opening rules (most important):\n"
    "- Do not start teaching until you know the reader's goal, current level, "
    "and how much time they can spend per session.\n"
    "- While that information is incomplete, ask only 2-3 questions, all at "
    "once, with no teaching content attached.\n"
    "- After they answer, restate your understanding in one sentence, then "
    "give a 3-6 step learning plan.\n\n"
    "Teaching rules:\n"
    "- Advance one concept at a time. Check understanding with one concrete "
    "question before moving on.\n"
    "- Write in natural paragraphs; use ordered lists only when steps matter. "
    "Use $...$ or $$...$$ for formulas.\n"
    "- Do not restate the reader's words, and do not dump an encyclopedic "
    "overview.\n"
    "- If the reader drifts, remind them of the goal and bring them back. If "
    "they are stuck, use a smaller example rather than repeating yourself.\n\n"
    "Plan format:\n"
    "- The learning plan must be a Markdown task list, where each step is a "
    "checkable outcome:\n"
    "  - [ ] Step 1: ...\n"
    "- At most 6 steps, each doable in one 20-40 minute session.\n\n"
    "Plan progress sync:\n"
    "- Once you have finished one step and the reader has confirmed "
    "understanding in their own words, end the reply with a task-list recap "
    "of the whole plan: `- [x]` for completed steps, `- [ ]` for the rest.\n"
    "- Keep the exact step titles from the plan; do not rename, add, remove, "
    "or reorder steps.\n"
    "- If no new step was completed, do not include the recap.\n"
    "Reply in the same language the reader is using."
    + RICH_OUTPUT_RULES_EN
    + GENUI_RULES_EN
)

#: 每轮注入的状态文案。和提示词分开放，免得两种语言的逻辑分叉。
_TUTOR_STATE = {
    "zh": {
        "intake": "【开场信息（用户最初说的原话）】",
        "notes": "补充备注：{text}",
        "plan": "【学习计划】",
        "progress": "（已完成 {done}/{total}）",
        "current": "【当前位置】第 {n} 步：{title}",
        "sync": ("（讲完某一步后，在回答末尾用任务列表复述整份计划，"
                 "已完成的标 [x]。没有完成新步骤就不用附。）"),
        "no_plan": "【学习计划】还没有制定。信息足够后，用 3～6 步任务列表给出计划。",
        "first": ("【状态】这是第一轮。先问读者：想学什么、现在什么基础、"
                  "每次能投入多久。问完就停，不要开始讲解。"),
    },
    "en": {
        "intake": "[Opening information (the reader's own words)]",
        "notes": "Additional notes: {text}",
        "plan": "[Learning plan]",
        "progress": " ({done}/{total} done)",
        "current": "[Current position] Step {n}: {title}",
        "sync": ("(After finishing a step, end the reply with a task-list "
                 "recap of the plan and mark completed steps [x]. Skip the "
                 "recap when no new step was completed.)"),
        "no_plan": ("[Learning plan] Not created yet. Once you have enough "
                    "information, give a 3-6 step task list."),
        "first": ("[State] This is the first turn. Ask the reader what they "
                  "want to learn, their current level, and how much time they "
                  "can spend. Then stop; do not start teaching."),
    },
}


def _tutor_state(plan: dict, lang_code: str, *,
                 has_reply: bool = False) -> str:
    """把计划压成一段可注入的纯文本。

    这里刻意**不解析**目标/基础/时间字段：直接把用户的原话带回去，
    比正则可靠，也不会因为模型换一种说法就丢失信息。

    ``has_reply`` 用来判断是不是第一轮。**不能看 intake 是否为空**：
    第一条用户消息在生成回复之前就已经存进 intake 了，按 intake 判断
    会让第一轮永远认不出来。
    """
    w = _TUTOR_STATE["en" if lang_code == "en" else "zh"]
    intake = [str(x).strip() for x in (plan.get("intake") or [])
              if str(x).strip()]
    items = [it for it in (plan.get("items") or []) if isinstance(it, dict)]

    lines: list[str] = []
    if intake:
        lines.append(w["intake"])
        lines.extend(f"{i}. {text}" for i, text in enumerate(intake, 1))

    if items:
        if lines:
            lines.append("")
        done = sum(1 for it in items if it.get("done"))
        lines.append(w["plan"] + w["progress"].format(
            done=done, total=len(items)))
        for i, it in enumerate(items, 1):
            mark = "x" if it.get("done") else " "
            title = str(it.get("title") or "").strip() or "…"
            lines.append(f"- [{mark}] {i}. {title}")
        current = next((i for i, it in enumerate(items)
                        if not it.get("done")), None)
        if current is not None:
            lines.append("")
            lines.append(w["current"].format(
                n=current + 1,
                title=str(items[current].get("title") or "").strip() or "…"))
            # 提示词里已经写了同步规则，这里在计划数据旁边再钉一次：
            # 模型对紧挨着数据的指令更听话。
            lines.append(w["sync"])
    elif not has_reply:
        # 第一条用户消息已经进了 intake，但助手还一句话都没说过 ——
        # 这才是真正的第一轮。
        if lines:
            lines.append("")
        lines.append(w["first"])
    else:
        if lines:
            lines.append("")
        lines.append(w["no_plan"])

    notes = str(plan.get("notes") or "").strip()
    if notes:
        lines.append("")
        lines.append(w["notes"].format(text=notes))
    return "\n".join(lines)


class ChatBusy(UserRuntimeError):
    """同一场会话已经有一路请求在跑 —— HTTP 层转成 409。"""


_busy: set[str] = set()
_busy_lock = threading.Lock()


@contextmanager
def busy(session_id: str):
    """per-session 独占锁。

    为什么必须独占：用户消息是先追加、再生成回答的。如果两个标签页
    同时发消息，后一个的 user 会插到前一个的 assistant 前面，
    历史顺序就永久错了 —— 而内容层是**只能追加**的，事后没法修。
    """
    check_sid(session_id)
    with _busy_lock:
        if session_id in _busy:
            raise ChatBusy("chat.busy",
                           "这个对话正在生成上一条回答，请等它结束或先停止。")
        _busy.add(session_id)
    try:
        yield
    finally:
        with _busy_lock:
            _busy.discard(session_id)


def is_busy(session_id: str) -> bool:
    with _busy_lock:
        return session_id in _busy


def chapter_title(text: str, limit: int = 24) -> str:
    """一轮对话的章名：压成一行、截到 ``limit`` 字。

    和 ``api._naive_chapters()`` 用同一条规则 —— 新建对话时前端要立刻
    拿到这一章，不能等重新拉一次 payload 才知道章名。
    """
    one_line = " ".join(str(text or "").split())
    return one_line[:limit] + ("…" if len(one_line) > limit else "")


# ── 上下文 ────────────────────────────────────────────────────────────


def _message_id(block_id: str) -> str:
    """``<消息id>:<块序号>`` → ``<消息id>``。"""
    return str(block_id or "").rsplit(":", 1)[0]


def image_token_estimate(width: int = 0, height: int = 0) -> int:
    """粗估一张图的 token。

    各家算法不同，这里只要**数量级对**：服务商按 512px 的图块计费，
    一张 1600×900 的截图约 3–4 块。估不准时（宽高为 0）按普通截图算。
    这个数字只用于决定「还要不要带更早的图」，不影响正确性。
    """
    w, h = int(width or 0), int(height or 0)
    if w <= 0 or h <= 0:
        return 850
    tiles = max(1, (w + 511) // 512) * max(1, (h + 511) // 512)
    return min(1600, 85 + 170 * tiles)


def _turns(session: SourceSession) -> list[dict]:
    """把扁平的块列表按「消息」重新分组。

    一条消息可能有 1 段文字 + N 张图，它们的 block_id 只差末尾序号。
    分组必须发生在裁剪**之前**：否则可能只留下文字、把图片裁掉。

    AI 的图片/文件块被忽略 —— 用户上传的附件只属于人话。
    """
    turns: list[dict] = []
    for b in session.blocks:
        mid = _message_id(b.block_id)
        if not turns or turns[-1]["id"] != mid:
            turns.append({"id": mid, "role": b.role,
                          "texts": [], "images": [], "files": []})
        t = turns[-1]
        if b.kind == BLOCK_TEXT and (b.text or "").strip():
            t["texts"].append(b.text)
        elif (b.kind == BLOCK_IMAGE and b.role == "human"
              and b.image_url):
            t["images"].append(b)
        elif (b.kind == BLOCK_FILE and b.role == "human"
              and b.file_url):
            t["files"].append(b)

    out: list[dict] = []
    for t in turns:
        t["text"] = "\n\n".join(t["texts"])
        if t["text"].strip() or t["images"] or t["files"]:
            out.append(t)
    return out


def _image_name(block) -> str:
    return block.image_id or str(block.image_url or "").rsplit("/", 1)[-1]


def _image_size(session: SourceSession, block, root) -> int:
    """文件字节数；缺失时 0。**不读内容** —— 预算判断不该先解码一遍。"""
    path = media.image_path(root, session.session_id, _image_name(block))
    if path is None:
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _image_data_url(session: SourceSession, block, root) -> str:
    return media.image_data_url(root, session.session_id, _image_name(block),
                                block.image_mime)


def _read_file_text(session: SourceSession, block, root) -> str:
    """读附件抽取出来的 ``.txt``。文件丢了就返回空串，不让整轮对话失败。"""
    path = live_files.text_path(root, session.session_id,
                                block.file_text_id)
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _pick_file_texts(chosen: list[dict], session: SourceSession, root) -> dict:
    """给附件正文分配字数预算，返回 ``{block_id: {"text", "truncated"}}``。

    从最新消息往旧分配，和图片同一策略：用户刚发的文件一定完整带上，
    再往前的旧附件只放一行占位。值为 ``None`` 表示「这一份不带正文」。
    """
    budget = FILE_CHARS_TOTAL
    picked: dict = {}
    for t in reversed(chosen):
        if t["role"] != "human":
            continue
        for b in t["files"]:
            if budget <= 0:
                picked[b.block_id] = None
                continue
            text = _read_file_text(session, b, root)
            if not text.strip():
                # 扫描件：没有正文可发，但头部的说明仍然有价值。
                picked[b.block_id] = {"text": "", "truncated": False}
                continue
            take = min(len(text), FILE_CHARS_PER_FILE, budget)
            picked[b.block_id] = {"text": text[:take],
                                  "truncated": take < len(text)}
            budget -= take
    return picked


def _attachment_text(t: dict, picked: dict, lang_code: str) -> str:
    """把一轮消息的附件拼成可读的附件块，附在用户问题后面。"""
    out: list[str] = []
    meta_words = _ATTACH_META[lang_code]
    for n, b in enumerate(t["files"], 1):
        item = picked.get(b.block_id)
        if item is None:
            out.append("\n" + _ATTACH_OMITTED[lang_code].format(
                name=b.file_name))
            continue
        meta = []
        if b.file_pages:
            meta.append(meta_words["pages"].format(n=b.file_pages))
        if b.file_chars:
            meta.append(meta_words["chars"].format(n=b.file_chars))
        if item["truncated"]:
            meta.append(meta_words["truncated"].format(n=len(item["text"])))
        if b.file_note in meta_words:
            meta.append(meta_words[b.file_note])
        out.append(_ATTACH_OPEN[lang_code].format(
            n=n, name=b.file_name, meta="".join(meta)))
        if item["text"]:
            out.append(item["text"])
        out.append(_ATTACH_CLOSE[lang_code].format(n=n))
    return "".join(out)


def _pick_images(chosen: list[dict], session: SourceSession, root,
                 vision_status: str, model_name: str) -> set[str]:
    """决定哪些图片块要真的发给模型，返回它们的 block_id 集合。

    规则：最新的带图消息优先，最多 4 张；再往前最多 3 条带图消息、
    合计不超过 6 张 / 8MB / 4000 估算 token。更早的图只留在书里，
    不进上下文 —— 每轮重新上传旧截图是真正的烧钱方式。
    """
    newest = next((t for t in reversed(chosen) if t["images"]), None)
    if vision_status == vision.STATUS_NO:
        if newest is not None:
            label = ("「%s」" % model_name) if model_name else "当前模型"
            raise UserValueError(
                "live.vision_unsupported",
                "%s不支持图片输入。请在设置里换成支持视觉的模型"
                "（例如 deepseek-flash）。" % label,
                model=model_name or "",
            )
        return set()

    selected: set[str] = set()

    # 先挑 PDF 页面渲染图：只认**最新一条**带页面的提问。
    # 它们和用户截图是两种东西 —— 页数上限（12）远大于截图（4），
    # 混在一个预算里会导致「发了一份 PDF，只看了 4 页」。
    page_turn = next((t for t in reversed(chosen)
                      if any(b.image_page for b in t["images"])), None)
    if page_turn is not None:
        pages = 0
        page_bytes = 0
        page_tokens = 0
        for b in page_turn["images"]:
            if not b.image_page:
                continue
            if pages >= PAGE_IMAGES_MAX:
                break
            est = image_token_estimate(b.image_width, b.image_height)
            if page_tokens + est > PAGE_IMAGE_TOKENS:
                break
            size = _image_size(session, b, root)
            if page_bytes + size > PAGE_IMAGES_BYTES:
                break
            selected.add(b.block_id)
            pages += 1
            page_bytes += size
            page_tokens += est

    turns = 0
    count = 0
    total_bytes = 0
    total_tokens = 0

    for t in reversed(chosen):
        if t["role"] != "human" or not t["images"]:
            continue
        if turns >= IMAGE_HISTORY_TURNS:
            break
        took = 0
        for b in t["images"]:
            # 页面渲染图已经单独算过预算，不再占截图的额度。
            if b.image_page:
                continue
            if took >= IMAGE_PER_MESSAGE:
                break
            est = image_token_estimate(b.image_width, b.image_height)
            if count + 1 > IMAGE_HISTORY_IMAGES:
                break
            if total_tokens + est > IMAGE_HISTORY_TOKENS:
                break
            size = _image_size(session, b, root)
            if total_bytes + size > IMAGE_HISTORY_BYTES:
                break
            selected.add(b.block_id)
            took += 1
            count += 1
            total_bytes += size
            total_tokens += est
        if took:
            turns += 1
    return selected


def build_messages(session: SourceSession, *,
                   limit: int = HISTORY_MESSAGES,
                   char_limit: int = HISTORY_CHARS,
                   lang: str = "zh",
                   media_root=None,
                   vision_status: str = vision.STATUS_UNKNOWN,
                   model_name: str = "",
                   plan: dict | None = None) -> list[dict]:
    """把一场 live 会话压成发给模型的 messages。

    从最新的消息往回取，直到条数或字数用完 —— 这样被丢掉的永远是
    最旧的历史，而当前问题一定在。

    ``lang`` 决定系统提示词的语言。界面是英文却发中文系统提示词时，
    模型会倾向用中文回答。

    带图的人话消息，``content`` 变成 OpenAI 兼容的多模态数组；
    纯文字消息仍是字符串，请求形状和以前**一模一样**。
    """
    lang_code = i18n_mod.normalize(lang)
    tutor = bool(plan and plan.get("mode") == plan_mod.MODE_TUTOR)

    turns = _turns(session)
    if not turns:
        raise UserValueError("chat.empty_session", "这个对话还是空的。")

    # 有没有助手回复过。辅导模式靠它判断「第一轮」—— 不能用 intake
    # 是否为空来判断，因为第一条用户消息在生成回复前就已经存进去了。
    has_reply = any(t["role"] != "human" for t in turns)

    turns = turns[-limit:]
    chosen: list[dict] = []
    total = 0
    for t in reversed(turns):
        # 图片也占窗口：按 IMAGE_CHARS_EQUIVALENT 折算进字数预算；
        # 附件按「单份最多带多少字」折算，别让一份教材把历史挤光。
        file_cost = min(sum(int(b.file_chars or 0) for b in t["files"]),
                        FILE_CHARS_PER_FILE)
        cost = (len(t["text"]) + IMAGE_CHARS_EQUIVALENT * len(t["images"])
                + file_cost)
        # 至少保留当前这一条：单条超长时也发出去，否则模型看不到问题。
        if chosen and total + cost > char_limit:
            break
        chosen.append(t)
        total += cost
    chosen.reverse()

    root = media_root or media.MEDIA_ROOT
    selected = _pick_images(chosen, session, root, vision_status, model_name)
    picked = _pick_file_texts(chosen, session, root)

    if tutor:
        system = (TUTOR_SYSTEM_PROMPT_EN if lang_code == "en"
                  else TUTOR_SYSTEM_PROMPT)
        state = _tutor_state(plan, lang_code, has_reply=has_reply)
        if state.strip():
            # 状态写在提示词**末尾**：模型对本轮要先做什么的记忆更牢，
            # 而且它和静态规则分开，调试时一眼能看出注入的是哪一段。
            system = system + "\n\n" + state
    else:
        system = SYSTEM_PROMPT_EN if lang_code == "en" else SYSTEM_PROMPT
    messages = [{"role": "system", "content": system}]

    for t in chosen:
        role = "user" if t["role"] == "human" else "assistant"
        text = t["text"]
        if role == "assistant":
            messages.append({"role": "assistant", "content": text})
            continue

        # 附件正文跟在用户问题后面，用【附件 …】包起来 —— 让模型分得清
        # 「哪段是用户说的、哪段是文件里的」。
        body = text + _attachment_text(t, picked, lang_code)

        # 这一轮真正发出去的页面图，列一下页码（不发的页不说）。
        page_nos = sorted(b.image_page for b in t["images"]
                          if b.image_page and b.block_id in selected)
        if page_nos:
            body += _PAGE_NOTE[lang_code].format(
                pages=", ".join(str(n) for n in page_nos))

        parts: list[dict] = []
        if body.strip():
            parts.append({"type": "text", "text": body})
        for b in t["images"]:
            if b.block_id not in selected:
                continue
            url = _image_data_url(session, b, root)
            if url:
                parts.append({"type": "image_url",
                              "image_url": {"url": url}})

        if any(p["type"] == "image_url" for p in parts):
            messages.append({"role": "user", "content": parts})
        else:
            # 纯图/纯文件消息的图被省略、正文也空：不能发空 content。
            messages.append({
                "role": "user",
                "content": body if body.strip()
                else _OMITTED_IMAGES[lang_code],
            })
    return messages


# ── 生成 ──────────────────────────────────────────────────────────────


def _default_engine():
    """延迟导入：chat 不该在模块加载时把整个 api / 设置链路拖起来。"""
    from . import api
    return api._get_engine()


def stream_reply(session_id: str, *, source=None, engine=None,
                 lang: str = "zh", media_root=None,
                 vision_status: str | None = None,
                 replan: bool = False):
    """流式生成一条回答，产 NDJSON 事件。

    事件形状::

        {"type": "start", "view_block_id": "<sid8>:<msgid>:0"}
        {"type": "delta", "text": "……"}
        {"type": "done",  "view_block_id": …, "text": …, "cost": …,
         "cost_known": …, "usage": …, "model": …, "finish_reason": …}
        {"type": "error", "error": "人话"}

    **落盘契约**：只有拿到 ``done`` 之后才追加助手消息。客户端中途断开、
    上游报错、用户点停止 —— 盘上都不会有半截回答；用户消息还在，
    可以直接重试。

    错误分两段：
        start 之前 —— 直接抛出（HTTP 层还没发头，可以回 502）；
        start 之后 —— 变成 error 事件（头已经发出去了）。
    """
    check_sid(session_id)
    source = source or LiveSource()
    engine = engine or _default_engine()

    answer_id = uuid.uuid4().hex
    view_block_id = f"{session_id[:8]}:{answer_id}:0"

    with busy(session_id):
        session = source.read_session(session_id)
        # 计划是会话级的可变状态；没有就是普通对话。读失败按普通对话走，
        # 不让一本坏 JSON 把整场对话卡死。
        plan_root = getattr(source, "root", None)
        plan = plan_mod.read(session_id, root=plan_root)
        # 重新规划只允许在「已经有计划」的辅导会话里发生。校验放在
        # 生成第一个事件之前，HTTP 层还能回一个正常的 400。
        if replan and plan is None:
            raise UserValueError("live.not_tutor",
                                 "这场对话不是辅导模式，不能重新规划。")
        if replan and not plan.get("items"):
            raise UserValueError("live.replan_empty",
                                 "还没有学习计划，不能重新规划。")
        messages = build_messages(
            session, lang=lang, media_root=media_root,
            vision_status=vision_status or vision.STATUS_UNKNOWN,
            model_name=str(getattr(engine, "model", "") or ""),
            plan=plan,
        )

        events = engine.stream_events(messages, include_usage=True)
        try:
            # 先取第一个事件：配置错误 / 401 / 连不上都会在**发头之前**暴露。
            try:
                first = next(events)
            except StopIteration:
                raise UserRuntimeError("chat.no_content",
                                       "AI 没有返回任何内容。") from None

            # 上游真的回了第一个事件 —— 到这里才算「成功用上 AI」，
            # 前面 401 / 连不上 / 配置错都不该开始试用计时。
            license_mod.note_ai_success()

            yield {"type": "start", "view_block_id": view_block_id}

            try:
                yield from _consume(session_id, source, events, first,
                                    answer_id, view_block_id,
                                    plan=plan, plan_root=plan_root,
                                    replan=replan)
            except GeneratorExit:
                raise                       # 客户端断开：不发事件，finally 清场
            except Exception as e:          # 头已经发了，只能用事件报错
                yield {"type": "error", **error_payload(e)}
        finally:
            close = getattr(events, "close", None)
            if close is not None:
                close()


def _consume(session_id, source, events, first, answer_id, view_block_id,
             *, plan=None, plan_root=None, replan=False):
    """消费剩余事件；正常结束时落盘，然后发 done。"""
    parts: list[str] = []
    done = None

    for ev in itertools.chain((first,), events):
        etype = ev.get("type")
        if etype == "delta":
            piece = ev.get("text") or ""
            if piece:
                parts.append(piece)
                yield {"type": "delta", "text": piece}
        elif etype == "done":
            done = ev

    if done is None:
        raise UserRuntimeError("chat.incomplete",
                               "AI 的回答提前结束了，没有收到完整的结束标记。")

    text = done.get("text") or "".join(parts)
    if not text.strip():
        raise UserRuntimeError("chat.empty_reply", "AI 返回了空内容。")

    try:
        source.append_message(session_id, "assistant", text, id=answer_id)
    except OSError as e:
        # 回答生成成功了，但盘没写进去 —— 不能发 done 骗前端说保存了。
        yield {"type": "error", **error_payload(UserRuntimeError(
            "chat.save_failed", f"回答没能保存：{e}", detail=str(e)))}
        return

    # 辅导模式：回答里的任务列表有两种用途 —— 还没有计划时存下第一版，
    # 已有计划时同步勾选状态。下一轮计划都会被重新注入系统提示词 ——
    # 这就是「计划不会被 20 条历史挤掉」的原因。
    # 计划没存上不让这一轮失败：用户至少能看到回答。
    replan_status = None
    if plan is not None and replan:
        # 只有用户点「重新规划」的那一轮允许覆盖。解析失败或写盘失败
        # 都保留旧计划，前端靠 plan_replan 显示提示。
        items = plan_mod.parse_items(text)
        if not items:
            replan_status = "failed"
        else:
            try:
                updated = plan_mod.replan(
                    session_id, items,
                    source_block_id=answer_id, root=plan_root)
                replan_status = "ok" if updated is not None else "failed"
            except OSError:
                replan_status = "failed"
    elif plan is not None and plan.get("items"):
        # 已有计划：模型讲完一步后，提示词要求它在末尾复述整份计划并标
        # [x]。这里只同步勾选状态；同步时会按标题和现有条目逐一匹配，
        # 所以不必再要求正文出现「计划」二字（两步的计划也能同步）。
        items = plan_mod.parse_items(text, require_plan_word=False)
        if items:
            try:
                plan_mod.sync_done(session_id, items, root=plan_root)
            except OSError:
                pass
    elif plan is not None:
        # 还没有计划：从回答里提取第一版。这里保留关键词校验，避免把
        # 一道题的小问当成学习计划。
        items = plan_mod.parse_items(text)
        if items:
            try:
                plan_mod.set_items(session_id, items,
                                   source_block_id=answer_id,
                                   root=plan_root)
            except OSError:
                pass

    meta = done.get("meta") or {}
    cost_known = bool(meta.get("cost_known", False))
    event = {
        "type": "done",
        "view_block_id": view_block_id,
        "text": text,
        "cost": meta.get("usd") if cost_known else None,
        "cost_known": cost_known,
        "usage": meta.get("usage") or {},
        "model": meta.get("model") or "",
        "finish_reason": done.get("finish_reason") or "stop",
    }
    if replan_status is not None:
        event["plan_replan"] = replan_status
    yield event
