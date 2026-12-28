"""四层数据结构 —— 全项目的「唯一真相」。

所有模块都读写这里定义的类型。**稳定 ID 的约定只在这里定义一次**，
别的地方一律引用它，不许自己另造一套 ID。

铁律
----
标注锚在 ``Block.block_id``，格式是 ``"<消息uuid>:<块序号>"``。

不用页码、不用内容 hash。所以改窗口大小、调字号、重排版、
甚至让 AI 把整本书重新分章，**标注一个都不会错位**。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# ── 内容层 ────────────────────────────────────────────────────────────

BLOCK_TEXT = "text"          # 正文
BLOCK_TOOL = "tool_use"      # 工具调用
BLOCK_THINKING = "thinking"  # AI 的思考
BLOCK_IMAGE = "image"        # 图片
BLOCK_FILE = "file"          # 用户发来的文件（原件 + 抽取出的文字）


@dataclass
class Block:
    """内容层的**最小单位**，也是标注的锚点。导入后不再修改。"""

    block_id: str                      # "<消息uuid>:<块序号>" ← 铁律的落点
    kind: str                          # BLOCK_* 之一
    role: str                          # "human"（真人打的话）| "assistant"
    timestamp: str = ""                # ISO 时间

    text: str = ""                     # 正文类块用（text / thinking）

    tool_name: str = ""                # 工具类块用：Bash / Edit / AskUserQuestion …
    tool_input: dict = field(default_factory=dict)
    tool_result: str = ""              # 对应工具返回的结果（压平后的文本），解析时回填
    tool_result_data: dict | None = None   # 工具返回的**结构化**版本，见下

    # tool_result_data 来自记录顶层的 toolUseResult，比压平的文本好得多：
    #   Edit  → structuredPatch：**现成的行级 diff**，不用自己写 LCS
    #   Bash  → stdout / stderr 分开
    #   Read  → file: {filePath, startLine, numLines, totalLines}
    # 注意它用 **camelCase**（filePath），而 tool_input 用 snake_case（file_path）——
    # 这是这套格式里最容易栽的地方，别人已经在上面栽过一次。

    image_id: str = ""                 # 图片类块用：块标识

    # ── 图片数据 ──
    # 原始记录里图片是 base64 内嵌的，一张约 300KB。**不能把它塞进 JSON payload**
    # —— 一场会话最多 22 张，payload 会从 250KB 涨到 8MB，每次打开都传一遍。
    # 所以解析时临时带在这里，api.get_session() 里落盘（book/media.py）后
    # 立刻清空，正文只拿一个 URL。落盘文件名由 block_id 决定 —— 稳定、可重建。
    image_mime: str = ""               # image/png / image/jpeg …
    image_data: str = ""               # base64；**落盘后清空，不写进 content.json**
    image_url: str = ""                # "/media/<session>/<block>.png"

    #: 原始像素尺寸。只用于估算图片 token（服务商按图块计费），
    #: 0 表示未知 —— 估不出来时按一张普通截图算，不影响正确性。
    image_width: int = 0
    image_height: int = 0

    #: >0 表示这是「从 PDF 某页渲染出来的图」，值是页码（1 起）。
    #: 界面据此显示「第 N 页」，也用它和用户自己发的截图区分开。
    image_page: int = 0

    #: 工具返回里内嵌的图片（例如 Read 一个图片文件）。落盘后是 [{mime, url}]。
    result_images: list = field(default_factory=list)

    # ── 文件附件（书内对话专用）──
    # 和图片一样：原件落盘，正文只拿 URL；抽取出的文字单独存成 .txt，
    # 需要发给模型时才读 —— 几十万字塞进 payload 会把书架拖垮。
    file_name: str = ""                # 显示用文件名
    file_mime: str = ""
    file_size: int = 0
    file_url: str = ""                 # "/media/<会话>/<消息id>-f1.pdf"
    file_text_id: str = ""             # 抽取文字的 .txt 文件名
    file_chars: int = 0
    file_pages: int = 0
    file_note: str = ""                # "" | "scanned" | "math"
    file_truncated: bool = False


@dataclass
class SourceSession:
    """一场会话 —— 这是**采集单位，不是内容单位**。

    实测证明会话边界只是存储产物：同一主题常常横跨多场会话
    （《对话成书》就是两场），一场会话也会主题漂移。
    所以会话只是原料，真正的「书」由结构层重新组织。
    """

    session_id: str
    title: str = ""            # 来源自己生成的标题（Claude Code 的 ai-title）—— 捡现成的
    cwd: str = ""
    started_at: str = ""
    ended_at: str = ""
    blocks: list[Block] = field(default_factory=list)

    @property
    def human_turns(self) -> int:
        """真人说了几句话 —— 判断是不是空壳会话的关键指标。"""
        return sum(1 for b in self.blocks if b.role == "human")

    @property
    def char_count(self) -> int:
        """正文字数（不含工具调用和思考）。"""
        return sum(len(b.text) for b in self.blocks if b.kind == BLOCK_TEXT)


# ── 结构层 ────────────────────────────────────────────────────────────


@dataclass
class Section:
    """章 / 卷 / 节。

    **是视图，不是容器**：它只存 block_id 的引用，不存内容。
    所以重新分章不动内容，把一段话挪个位置也只是改一个引用 ——
    这正是「可以让 AI 随便判断归置」的底气。
    """

    section_id: str
    title: str
    block_ids: list[str] = field(default_factory=list)
    level: int = 2                             # 1=卷 2=章 3=节，层数自由
    parent_id: str | None = None               # 预留：将来加「部/节」层不必重建数据
    summary: str = ""                          # 章前导语


@dataclass
class Book:
    """结构层：一本书。"""

    book_id: str
    title: str
    session_ids: list[str] = field(default_factory=list)   # 引用，不是拷贝
    sections: list[Section] = field(default_factory=list)
    summary: str = ""


@dataclass
class Library:
    """结构层：整个书架。

    结构层**可整体重算** —— 丢了能重建，所以可以让 AI 重新归置一遍。
    这条性质是「AI 判断错了也不怕」的保险丝。
    """

    books: list[Book] = field(default_factory=list)
    unplaced: list[str] = field(default_factory=list)   # 没有归入任何书的会话 id


# ── 标注层 ────────────────────────────────────────────────────────────

#: 划线固定四档，便于筛选。**档位名称用户可以改**，但档位数不动。
HIGHLIGHT_KINDS = ("important", "todo", "question", "material")

HIGHLIGHT_LABELS = {
    "important": "重要",
    "todo": "待办",
    "question": "疑问",
    "material": "素材",
}

#: 每档配一个小标记 —— **不能只靠颜色区分**（色弱、深色模式、黑白打印）。
HIGHLIGHT_MARKS = {
    "important": "★",
    "todo": "☐",
    "question": "?",
    "material": "✂",
}


@dataclass
class Annotation:
    """标注层 —— **用户数据，永不自动重建**。单独存一个文件，AI 碰不到它。

    锚点是**双 selector**（调研 W3C Web Annotation Data Model 的结论）：

        位置 · anchor + offset + length        —— 快
        内容 · quote {exact, prefix, suffix}   —— 内容变了之后靠它救回来

    **只存位置是不够的。** 位置里的"段序号"是渲染器算出来的，改动渲染逻辑
    就会全体移位；而纯位置锚在内容变动后**没有任何恢复能力**。
    这是标准做法，不是"以防万一"。

    解析（把标注对回当前文档）发生在**前端** —— 因为只有渲染完的 DOM 知道
    每一段的文本。后端只负责持久化。解析结果三态：
    found / ambiguous / orphaned，**orphaned 从不丢弃**，留着人工重锚。

    实现见 `web/js/anchor.js`，它有一套自测（`/_selftest.html`）。
    """

    ann_id: str
    book: str = ""                     # 属于哪本书（session_id）；空表示还没归过书
    anchor: str = ""                   # "<消息uuid>:<块序号>.<段序号>" 例：4b863d6e-…:2.5
    offset: int = 0                    # 段内字符偏移（位置 selector 的另一半）
    length: int = 0
    quote: dict = field(default_factory=dict)   # {"exact", "prefix", "suffix"}

    kind: str = "highlight"            # highlight | thread
    color: str = "important"           # HIGHLIGHT_KINDS 之一
    messages: list = field(default_factory=list)  # kind == "thread" 时的一问一答线程
    body: str = ""                     # 批注正文
    created_at: str = ""
    state: str = "found"               # found | ambiguous | orphaned（前端解析后写入）
