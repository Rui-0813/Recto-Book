"""Claude Code 的会话记录解析器 —— 第一个数据来源适配器。

原料位置
--------
``~/.claude/projects/<路径编码>/<会话id>.jsonl``（Windows 例：
``C:\\Users\\<你>\\.claude\\projects\\C--Users-You\\*.jsonl``）

格式：JSONL —— 一行一个 JSON 对象。

实测出来的三个坑（2026-10-16，本机 17 场会话 / 7857 行）
--------------------------------------------------------
1. **``type:"user"`` 不等于「用户说的话」。**
   工具返回也挂 user 角色 —— 1213 条 user 记录里只有 **173 条**是真人发言。
   认真人必须看 ``origin.kind == "human"``，不能看 role。

2. **``message.content`` 可能是字符串，也可能是块数组。**
   字符串 158 条、数组 1057 条，两种都得吃（字符串几乎都是真人打的字）。

3. **原始记录约 90% 不是书的内容。**
   tool_use 980 + tool_result 980 + thinking 792 + attachment 1758 + 各类元数据行，
   7857 行里只有 613 个文本块。所以这个文件的主要工作是**往外扔东西**。
"""

from __future__ import annotations

import glob
import json
import time
from pathlib import Path

from .. import paths
from ..model import (
    BLOCK_IMAGE,
    BLOCK_TEXT,
    BLOCK_THINKING,
    BLOCK_TOOL,
    Block,
    SourceSession,
)
from .base import Source


def default_root() -> Path:
    """Claude Code 默认的会话记录目录。"""
    return Path.home() / ".claude" / "projects"


#: structuredPatch 最多保留多少行。diff 再长，读者也不会在侧栏里看完整版。
PATCH_LINE_LIMIT = 400
#: 单个文本字段的截断长度
TEXT_LIMIT = 8000


def _clip_patch(hunks) -> list:
    """把 structuredPatch 裁到合理长度。"""
    out: list = []
    used = 0
    for h in hunks:
        if not isinstance(h, dict):
            continue
        h = dict(h)
        lines = h.get("lines") or []
        room = PATCH_LINE_LIMIT - used
        if room <= 0:
            break
        if len(lines) > room:
            h["lines"] = lines[:room]
            h["_clipped"] = len(lines) - room
        used += len(h["lines"])
        out.append(h)
    return out


def _slim_result(data):
    """给 toolUseResult 瘦身。

    它里面有几个字段是**整个文件**（Edit 的 originalFile、Read 的 file.content），
    动辄几万字。不瘦身的话内容层会被撑爆，而且那些内容和 structuredPatch
    里的上下文是重复的。
    """
    if not isinstance(data, dict):
        return None

    d = dict(data)
    # 这几个都和 tool_use.input 里的内容是同一份东西（注意 input 用 snake_case），
    # 留着就是纯重复 —— 实测能让 payload 从 424KB 降到 150KB 上下。
    for k in ("originalFile", "oldString", "newString", "content"):
        d.pop(k, None)

    f = d.get("file")

    f = d.get("file")
    if isinstance(f, dict):
        f = dict(f)
        f.pop("content", None)           # 整个文件内容 —— 丢掉
        # Read 一个**图片**文件时，file 里是 base64（实测一张 200KB+）。
        # 它和 tool_result.content 里的嵌套图片是同一份数据 —— 那边已经由
        # _sources_of() 收集并落盘，这里留着只会让 payload 凭空多出几 MB。
        f.pop("base64", None)
        d["file"] = f

    if isinstance(d.get("structuredPatch"), list):
        d["structuredPatch"] = _clip_patch(d["structuredPatch"])

    for k in ("stdout", "stderr"):
        v = d.get(k)
        if isinstance(v, str) and len(v) > TEXT_LIMIT:
            d[k] = v[:TEXT_LIMIT] + f"\n…（已截断，原长 {len(v)} 字）"

    return d


def _flatten(content) -> str:
    """把 tool_result 的 content（字符串或块数组）压成纯文本。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for b in content:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            parts.append(b.get("text") or "")
        elif b.get("type") == "image":
            parts.append("[图片]")
    return "\n".join(parts)


def _sources_of(content) -> list[dict]:
    """从块数组里收集图片的 base64 数据。

    解析阶段**临时**拿着 base64；api.get_session() 会立刻把它落盘并清空，
    所以内存和 payload 里都不会长期存着几百 KB 的字符串。
    """
    out: list[dict] = []
    if not isinstance(content, list):
        return out
    for b in content:
        if not isinstance(b, dict) or b.get("type") != "image":
            continue
        src = b.get("source") or {}
        if src.get("type") != "base64" or not src.get("data"):
            continue          # 远程 URL 图片：没有内嵌数据，暂不处理
        out.append({"mime": src.get("media_type") or "image/png",
                    "data": src["data"]})
    return out


class ClaudeCodeSource(Source):
    """读 Claude Code 的本机会话记录。"""

    name = "claude-code"

    #: 「root/*/*.jsonl 清单」缓存多久（秒）。
    #:
    #: 为什么需要缓存：``_path_for()`` 每次都 glob 一遍全部目录，而书架
    #: 一次加载会反复问 mtime —— 57 场会话实测要 glob 几百次，光是目录
    #: 扫描就占掉 200+ ms（ThreadingHTTPServer 的请求因此能慢到 0.7 秒）。
    #: 2 秒足够新会话文件出现后被看见，又不会让界面读到长期旧数据。
    _FILE_TTL = 2.0

    def __init__(self, root: Path | str | None = None,
                 backup_root: Path | str | None = None) -> None:
        self.root = Path(root) if root else default_root()
        #: Recto 自己的存档目录。默认跟着**书库**走：冻结版在
        #: ``%APPDATA%\ai-chat-book\library\claude-backups``，开发版在
        #: 仓库 ``library/claude-backups``。测试传了自定义 root 时，存档
        #: 也放在那个 root 下，避免测试看到真实用户数据。
        if backup_root is None:
            backup_root = (paths.library_root() / "claude-backups"
                           if root is None
                           else Path(root) / "claude-backups")
        self.backup_root = Path(backup_root)
        self._files_cache: tuple[float, list[Path]] | None = None
        self._backup_cache: tuple[float, list[Path]] | None = None
        self._path_index: dict[str, Path] | None = None
        #: session_id -> (文件 mtime, 标题)。标题只从 ai-title 行里捡，
        #: 但只要文件没变就没必要把整个文件再扫一遍。
        self._title_cache: dict[str, tuple[float, str]] = {}

    # ── 文件定位 ──────────────────────────────────────────────────────

    def _files(self) -> list[Path]:
        now = time.monotonic()
        if self._files_cache is None or now - self._files_cache[0] >= self._FILE_TTL:
            files = sorted(Path(p) for p in glob.glob(str(self.root / "*" / "*.jsonl")))
            self._files_cache = (now, files)
            self._path_index = None          # 清单变了，索引必须重算
        return self._files_cache[1]

    def _paths(self) -> dict[str, Path]:
        """``session_id -> 文件`` 索引；和 ``_files()`` 共用同一代缓存。"""
        self._files()
        if self._path_index is None:
            self._path_index = {f.stem: f for f in self._files_cache[1]}
        return self._path_index

    def _backup_files(self) -> list[Path]:
        """Recto 自己的 Claude 存档；同样做 2 秒缓存。"""
        now = time.monotonic()
        if (self._backup_cache is None
                or now - self._backup_cache[0] >= self._FILE_TTL):
            try:
                files = sorted(self.backup_root.glob("*.jsonl"))
            except OSError:
                files = []
            self._backup_cache = (now, files)
        return self._backup_cache[1]

    def _path_for(self, session_id: str) -> Path | None:
        """优先实时文件；源被删了就用 Recto 的存档。"""
        live = self._paths().get(session_id)
        if live is not None:
            return live
        for f in self._backup_files():
            if f.stem == session_id:
                return f
        return None

    # ── Source 接口 ───────────────────────────────────────────────────

    def list_sessions(self) -> list[tuple[str, str]]:
        """只读标题，不解析正文 —— 界面会反复调这个方法。

        标题直接捡 Claude Code 自己生成的（``ai-title`` 记录），零成本。
        **实时文件优先，存档补上源已被删掉的会话** —— 后者正是书能在
        Claude Code 清理之后继续存在的原因。
        """
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for f in self._files():
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            hit = self._title_cache.get(f.stem)
            if hit is not None and hit[0] == mtime:
                title = hit[1]
            else:
                title = self._title_of(f)
                self._title_cache[f.stem] = (mtime, title)
            out.append((f.stem, title))
            seen.add(f.stem)
        for f in self._backup_files():
            if f.stem in seen:
                continue
            # 存档文件的 mtime 是复制时保留的源 mtime；缓存键用文件名 +
            # mtime，和实时文件共用同一张表也不会混淆（不同 sid）。
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            hit = self._title_cache.get(f.stem)
            if hit is not None and hit[0] == mtime:
                title = hit[1]
            else:
                title = self._title_of(f)
                self._title_cache[f.stem] = (mtime, title)
            out.append((f.stem, title))
            seen.add(f.stem)
        return out

    def read_session(self, session_id: str) -> SourceSession:
        path = self._path_for(session_id)
        if path is None:
            raise FileNotFoundError(f"找不到会话 {session_id}")
        return self._parse(path)

    def mtime_of(self, session_id: str) -> tuple[int, int]:
        """``(mtime_ns, size)`` —— 给缓存做失效判断用。

        和 ``LiveSource`` 保持**同一种戳形状**：注册表里两种来源混在一起，
        浮点和元组并存会让「缓存有没有变」的判断失去意义。
        字节数兜住「mtime 精度不足、内容又恰好等长」的极端情况。
        """
        p = self._path_for(session_id)
        if p is None:
            return (0, 0)
        try:
            st = p.stat()
        except OSError:
            return (0, 0)               # 文件在缓存清单之后被删掉了
        return (st.st_mtime_ns, st.st_size)

    # ── 解析 ──────────────────────────────────────────────────────────

    @staticmethod
    def _title_of(path: Path) -> str:
        """扫一遍找 ``ai-title`` 记录。比解析全文便宜得多。"""
        try:
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    if '"ai-title"' not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("type") == "ai-title":
                        return rec.get("aiTitle") or ""
        except OSError:
            pass
        return ""

    def _parse(self, path: Path) -> SourceSession:
        title = ""
        cwd = ""
        started = ended = ""
        blocks: list[Block] = []
        #: tool_use 的 id -> Block。工具返回挂的是 user 角色、且在调用之后出现，
        #: 所以靠这张表把结果**回填**到对应的调用上。
        tool_index: dict[str, Block] = {}

        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    # 程序被杀时最后一行可能写了一半 —— 跳过，不要中断整场会话
                    continue

                rtype = rec.get("type")

                # 来源自己生成的标题：捡现成的，比让 AI 重跑一遍省事得多
                if rtype == "ai-title":
                    title = rec.get("aiTitle") or title
                    continue

                # 其余一切（mode / permission-mode / atis-latch / attachment /
                # file-history-* / last-prompt / system …）都是噪音，直接扔
                if rtype not in ("user", "assistant"):
                    continue

                if not cwd:
                    cwd = rec.get("cwd") or ""

                ts = rec.get("timestamp") or ""
                if ts:
                    # 记录在文件里基本按时间顺序写，取首尾即可
                    started = started or ts
                    ended = ts

                blocks.extend(self._blocks_of(rec, tool_index))

        return SourceSession(
            session_id=path.stem,
            title=title,
            cwd=cwd,
            started_at=started,
            ended_at=ended,
            blocks=blocks,
        )

    @staticmethod
    def _blocks_of(rec: dict, tool_index: dict[str, Block]) -> list[Block]:
        """把一条 user/assistant 记录，翻译成零个或多个 Block。"""
        uid = rec.get("uuid") or ""
        rtype = rec.get("type")
        ts = rec.get("timestamp") or ""
        is_human = (rec.get("origin") or {}).get("kind") == "human"
        content = (rec.get("message") or {}).get("content")
        out: list[Block] = []

        # 坑 2 的一半：content 是字符串 —— 真人打字最常见的形式
        if isinstance(content, str):
            if rtype == "user" and is_human and content.strip():
                out.append(Block(
                    block_id=f"{uid}:0", kind=BLOCK_TEXT, role="human",
                    timestamp=ts, text=content,
                ))
            return out

        if not isinstance(content, list):
            return out

        for i, raw in enumerate(content):
            if not isinstance(raw, dict):
                continue
            btype = raw.get("type")
            bid = f"{uid}:{i}"          # ← 铁律：锚点在这里定型

            if btype == "text":
                text = raw.get("text") or ""
                if not text.strip():
                    continue
                if rtype == "assistant":
                    out.append(Block(bid, BLOCK_TEXT, "assistant", ts, text=text))
                elif is_human:
                    # 坑 1：不是所有 user 记录都是真人说的话
                    out.append(Block(bid, BLOCK_TEXT, "human", ts, text=text))

            elif btype == "thinking":
                out.append(Block(bid, BLOCK_THINKING, "assistant", ts,
                                 text=raw.get("thinking") or ""))

            elif btype == "tool_use":
                blk = Block(bid, BLOCK_TOOL, "assistant", ts,
                            tool_name=raw.get("name") or "",
                            tool_input=raw.get("input") or {})
                tool_index[raw.get("id") or bid] = blk
                out.append(blk)

            elif btype == "tool_result":
                # 工具返回是 user 角色，但它不是「用户说的话」—— 回填到调用上
                target = tool_index.get(raw.get("tool_use_id") or "")
                if target is not None:
                    target.tool_result = _flatten(raw.get("content"))
                    # 工具返回里也可能带图片（比如 Read 一个图片文件）。
                    # 同样先临时拿着 base64，api 层落盘后换成 URL。
                    target.result_images.extend(_sources_of(raw.get("content")))
                    # 结构化版本挂在**记录顶层**，不在块里。注意它末尾的
                    # camelCase 和 tool_use.input 的 snake_case 是两套命名。
                    target.tool_result_data = _slim_result(rec.get("toolUseResult"))

            elif btype == "image":
                # 图片数据先临时带在 Block 里，由 api.get_session() 落盘。
                # **不要让它进 JSON payload** —— 一张 300KB，base64 后还要再涨。
                src = raw.get("source") or {}
                data = src.get("data") if src.get("type") == "base64" else ""
                out.append(Block(
                    bid, BLOCK_IMAGE,
                    "human" if is_human else "assistant", ts,
                    text="[图片]", image_id=bid,
                    image_mime=src.get("media_type") or "image/png",
                    image_data=data or "",
                ))

        return out
