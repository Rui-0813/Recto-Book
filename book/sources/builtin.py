"""内置教程 —— 第三个数据来源，也是唯一**跟着程序走**的来源。

为什么教程要伪装成一场普通会话
------------------------------
教程不是帮助弹窗。它必须像真书一样出现在书架上，能打开、能划线、
能搜索、能被页边栏渲染 —— 否则「对话即书」这句话就只是宣传语。

所以它和 ``ClaudeCodeSource`` / ``LiveSource`` 一样，只做一件事：
把外部的某种存储（这里是打包进程序的 JSON）翻译成 ``SourceSession``。
上层（pipeline / layout / api / web）完全不知道这本书是内置的。

只读性
------
``TUTORIAL_SID`` 是固定的 32 位小写十六进制：它必须能通过 live 的
文件名校验，也必须能作为 ``^[0-9a-f]{8}:`` 的视图前缀。**不能用
``"tutorial"``** —— 那会让块 ID 的切片、路由、localStorage 全部对不上。

块 ID 用 ``tut-01-q:0`` / ``tut-01-a:0``：稳定、可读，而且**不以
8 位十六进制开头**，所以不会被 ``layout.raw_block_id()`` 误当前缀剥掉。

绝不抛异常
----------
``registry._scan()`` 只捕获 ``OSError``。资源文件缺失、JSON 损坏、
字段类型不对，都必须在这里消化成「没有这本书」，否则整个书架打不开。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from .. import i18n as i18n_mod
from .. import paths
from ..model import (
    BLOCK_IMAGE, BLOCK_TEXT, BLOCK_THINKING, BLOCK_TOOL, Block, SourceSession,
)
from .base import Source

log = logging.getLogger(__name__)

#: 教程会话的固定 id。32 位小写十六进制，非法字符会让前端路由和块 ID
#: 前缀同时失效。**每种语言一个**：内容不同、标注锚点也不同，共用 SID 会让
#: 会话缓存、搜索索引和标注互相串。
TUTORIAL_SID = "7c1a9e4d2b8f43a6c5d0e9f1a2b3c4d5"
TUTORIAL_SID_EN = "9f2c7b6a1d4e4f0a8b3c5d7e9f1a2b3c"

#: 书架上的书名。章节标题由每章的「问题」自动生成（一轮问答一章）。
TUTORIAL_TITLE = "新手教程"

#: 教程自带的示例标注用这个前缀。**它们是只读数据**：
#: 每次请求时由本适配器现场注入，绝不写进 `library/annotations.json`。
#: 保留前缀后，后端在保存时可以直接把它们过滤掉 —— 用户划一条新线，
#: 不会把四个示例一起「存」进自己的标注文件。
DEMO_ID_PREFIX = "tut-demo-"

#: 示例标注只允许四档颜色，和前端 KINDS 一一对应。
DEMO_COLORS = frozenset({"important", "todo", "question", "material"})

#: 默认资源路径：开发时在仓库里，打包后跟着 ``web/`` 一起进 ``_MEIPASS``。
DEFAULT_PATH = Path("book") / "builtin" / "tutorial.json"
DEFAULT_PATH_EN = Path("book") / "builtin" / "tutorial.en.json"

#: 块 ID 前缀。两种语言必须不同 —— 原始块 ID 是全局键（搜索索引、待办计数
#: 都用它），共用 `tut-` 会让两本书的内容在索引里互相覆盖。
PREFIXES = {"zh": "tut-", "en": "tut-en-"}


@dataclass(frozen=True)
class Edition:
    """一本内置教程：语言、会话 id、文件、块 ID 前缀。"""

    lang: str
    session_id: str
    path: Path
    prefix: str

    @property
    def demo_id_prefix(self) -> str:
        # zh 保持历史 id（tut-demo-<color>），en 加语言段避免撞车。
        return DEMO_ID_PREFIX if self.lang == "zh" else f"{DEMO_ID_PREFIX}{self.lang}-"


class BuiltinSource(Source):
    """读取打包进程序的教程 JSON（每种语言一本 edition）。"""

    name = "builtin"

    def __init__(self, path: Path | str | None = None,
                 session_id: str = TUTORIAL_SID,
                 lang: str = "zh",
                 editions: list[Edition] | None = None) -> None:
        if editions is not None:
            self.editions = list(editions)
        elif path is not None:
            # 测试/工具注入自定义文件：默认当成中文那一本。
            lang = i18n_mod.normalize(lang)
            self.editions = [Edition(lang, session_id, Path(path),
                                     PREFIXES[lang])]
        else:
            base = paths.bundle_root()
            self.editions = [
                Edition("zh", TUTORIAL_SID, base / DEFAULT_PATH, PREFIXES["zh"]),
                Edition("en", TUTORIAL_SID_EN, base / DEFAULT_PATH_EN,
                        PREFIXES["en"]),
            ]
        #: 会话 id -> (文件戳, 解析结果)。每本 edition 各一份缓存：
        #: 两种语言的文件不同，共用一个槽会互相覆盖。
        self._cache: dict[str, tuple[tuple[int, int], dict | None]] = {}

        # 兼容旧属性（测试和工具会读 self.path / self.session_id）。
        first = self.editions[0] if self.editions else None
        self.path = first.path if first is not None else Path(DEFAULT_PATH)
        self.session_id = first.session_id if first is not None else session_id

    # ── 加载 ──────────────────────────────────────────────────────────

    def _edition(self, session_id: str) -> Edition | None:
        for ed in self.editions:
            if ed.session_id == session_id:
                return ed
        return None

    def _edition_for_lang(self, lang: str) -> Edition | None:
        want = i18n_mod.normalize(lang)
        for ed in self.editions:
            if ed.lang == want:
                return ed
        return self.editions[0] if self.editions else None

    def _load(self, ed: Edition) -> dict | None:
        """读并校验资源；任何问题都返回 None，不抛异常。"""
        try:
            st = ed.path.stat()
        except OSError:
            return None
        stamp = (st.st_mtime_ns, st.st_size)
        cached = self._cache.get(ed.session_id)
        if cached is not None and cached[0] == stamp:
            return cached[1]

        data: dict | None = None
        try:
            raw = ed.path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            chapters = parsed.get("chapters") if isinstance(parsed, dict) else None
            if isinstance(chapters, list) and chapters:
                data = parsed
            else:
                log.warning("内置教程缺少 chapters：%s", ed.path)
        except (OSError, ValueError, UnicodeError) as e:
            # UnicodeError 兜住「用记事本另存成 GBK」这种真实会发生的坏文件
            log.warning("内置教程读取失败：%s（%s）", ed.path, e)

        self._cache[ed.session_id] = (stamp, data)
        return data

    # ── Source 接口 ───────────────────────────────────────────────────

    def list_sessions(self) -> list[tuple[str, str]]:
        # 这里**不能**只捕获 OSError —— 契约是「绝不抛异常」。
        out: list[tuple[str, str]] = []
        try:
            for ed in self.editions:
                data = self._load(ed)
                if data is None:
                    continue
                title = str(data.get("title") or
                            i18n_mod.tr(ed.lang, "tutorial.title"))
                out.append((ed.session_id, title))
            return out
        except Exception:                       # noqa: BLE001 —— 见模块文档
            log.exception("内置教程清单失败")
            return []

    def session_id_for(self, lang: str) -> str:
        """某种语言的教程 SID；该语言缺文件时退回第一本。"""
        ed = self._edition_for_lang(lang)
        return ed.session_id if ed is not None else TUTORIAL_SID

    def read_session(self, session_id: str) -> SourceSession:
        ed = self._edition(session_id)
        data = self._load(ed) if ed is not None else None
        if ed is None or data is None:
            raise FileNotFoundError(f"找不到内置会话 {session_id}")

        ts = str(data.get("updated_at") or "")
        blocks: list[Block] = []
        for i, ch in enumerate(data.get("chapters") or []):
            if not isinstance(ch, dict):
                continue
            question = str(ch.get("question") or "").strip()
            if not question:
                continue                    # 没有问题的章无法当章首，跳过
            cid = str(ch.get("id") or f"{i + 1:02d}")
            # 一轮问答 = 一章：human 块是章首，assistant 块跟在后面。
            blocks.append(Block(
                block_id=f"{ed.prefix}{cid}-q:0",
                kind=BLOCK_TEXT,
                role="human",
                timestamp=ts,
                text=question,
            ))
            for j, item in enumerate(ch.get("blocks") or []):
                block = _answer_block(f"{ed.prefix}{cid}-a:{j}", item, ts)
                if block is not None:
                    blocks.append(block)

        if not blocks:
            raise FileNotFoundError(f"内置教程没有可用章节：{ed.path}")

        return SourceSession(
            session_id=ed.session_id,
            title=str(data.get("title") or
                      i18n_mod.tr(ed.lang, "tutorial.title")),
            cwd=i18n_mod.tr(ed.lang, "tutorial.cwd"),
            started_at=ts,
            ended_at=ts,
            blocks=blocks,
        )

    def mtime_of(self, session_id: str) -> tuple[int, int]:
        """文件戳。资源不存在或已损坏时返回 ``(0, 0)``。

        必须和另外两个适配器同一种形状 —— 书架缓存把 ``(sid, stamp)``
        直接当键用，混进浮点会让「有没有变」的判断失效。
        """
        ed = self._edition(session_id)
        if ed is None or self._load(ed) is None:
            return (0, 0)
        try:
            st = ed.path.stat()
        except OSError:
            return (0, 0)
        return (st.st_mtime_ns, st.st_size)

    def exists(self, session_id: str) -> bool:
        ed = self._edition(session_id)
        return ed is not None and self._load(ed) is not None

    def source_name(self, session_id: str) -> str:
        return self.name

    # ── 示例标注 ──────────────────────────────────────────────────────

    def demo_annotations(self, lang: str = "zh") -> list[dict]:
        """教程里自带的四条示例标注（真数据形态，但**不落盘**）。

        为什么不做成静态样式：教程要让用户点得开、看得见左栏的分类计数，
        它就是一本普通的书。但教程是只读的，示例也不能被编辑或删除 ——
        所以用固定 id（``tut-demo-<color>`` / ``tut-demo-en-<color>``）
        现场注入：GET 时出现在列表里，POST 时被后端过滤掉，永远不污染
        用户数据。

        只返回**当前语言**那一本的示例：两本教程的 `exact` 文本不同，
        混在一起会让另一本的锚点在前端变成「对不上原文」的灰条。

        任何字段不合法都跳过，绝不抛异常 —— 一本教程不值得让书架打不开。
        """
        try:
            ed = self._edition_for_lang(lang)
            data = self._load(ed) if ed is not None else None
            if ed is None or data is None:
                return []
            ts = str(data.get("updated_at") or "")
            out: list[dict] = []
            seen: set[str] = set()
            for item in data.get("annotations") or []:
                if not isinstance(item, dict):
                    continue
                anchor = str(item.get("anchor") or "")
                exact = str(item.get("exact") or "")
                color = str(item.get("color") or "")
                if not anchor or not exact or color not in DEMO_COLORS:
                    continue
                ann_id = ed.demo_id_prefix + color
                if ann_id in seen:          # 同一档只留第一条
                    continue
                seen.add(ann_id)
                try:
                    offset = int(item.get("offset") or 0)
                except (TypeError, ValueError):
                    offset = 0
                out.append({
                    "ann_id": ann_id,
                    "book": ed.session_id,
                    "anchor": anchor,
                    "offset": offset,
                    "length": len(exact),
                    "quote": {"exact": exact, "prefix": "", "suffix": ""},
                    "color": color,
                    "kind": "highlight",
                    "body": str(item.get("body") or ""),
                    "created_at": ts,
                    "state": "found",
                    "demo": True,
                })
            return out
        except Exception:                   # noqa: BLE001 —— 见模块文档
            log.exception("内置教程示例标注失败")
            return []


#: 教程 JSON 支持的回答块。任何字段不合法都返回 None（跳过这一块），
#: 而不是让整本书打不开。
def _answer_block(block_id: str, item, ts: str) -> Block | None:
    if not isinstance(item, dict):
        return None
    kind = item.get("type")

    if kind == "prose":
        text = str(item.get("text") or "")
        if not text.strip():
            return None
        return Block(block_id=block_id, kind=BLOCK_TEXT, role="assistant",
                     timestamp=ts, text=text)

    if kind == "thinking":
        # 「思考」块：前端渲染成默认收起的 <details>，读者点开就能看。
        # 教程里放一段真实的推理样例，比一张截图更能说明这个块是干什么的。
        text = str(item.get("text") or "")
        if not text.strip():
            return None
        return Block(block_id=block_id, kind=BLOCK_THINKING, role="assistant",
                     timestamp=ts, text=text)

    if kind == "image":
        # 预置 URL 会被 media.materialize() 原样保留 —— 它只处理 base64。
        # 图片文件放在 web/tutorial/，由现有静态服务按 /tutorial/... 提供。
        src = str(item.get("src") or "")
        if not src:
            return None
        return Block(block_id=block_id, kind=BLOCK_IMAGE, role="assistant",
                     timestamp=ts, image_url=src,
                     text=str(item.get("caption") or ""))

    if kind == "tool":
        tool = str(item.get("tool") or "")
        if not tool:
            return None
        inp = item.get("input")
        rd = item.get("result_data")
        return Block(
            block_id=block_id,
            kind=BLOCK_TOOL,
            role="assistant",
            timestamp=ts,
            tool_name=tool,
            tool_input=inp if isinstance(inp, dict) else {},
            tool_result=str(item.get("result") or ""),
            tool_result_data=rd if isinstance(rd, dict) else None,
        )

    return None
