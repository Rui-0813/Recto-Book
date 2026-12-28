"""OpenAI Codex CLI 的会话记录。

数据位置
--------
    ~/.codex/sessions/<YYYY>/<MM>/<DD>/rollout-<时间>-<uuid>.jsonl
    ~/.codex/archived_sessions/rollout-<时间>-<uuid>.jsonl
    ~/.codex/session_index.jsonl          （id → thread_name，标题）

rollout 是**追加日志**，一行一个 JSON 事件：

    session_meta     会话元数据（session_id / cwd / timestamp / cli_version）
    response_item    对话内容：message / reasoning / function_call /
                     custom_tool_call / *_call_output / web_search_call
    event_msg        UI 事件（token_count / item_completed …），不是书的内容
    turn_context / token_usage_record / world_state    运行状态

三个坑（2026-12-06，本机 Codex CLI 0.174 + Codex Desktop 0.171）
------------------------------------------------------------------
1. **role=user 不等于真人发言。** 第一条 user 消息常是 AGENTS.md 注入，
   还有 ``<environment_context>``（日期/工作区）和「Files mentioned by the
   user → ## My request:」包装。不清洗，书的第一页会变成系统提示词。
2. **reasoning 默认是加密的。** 0.174 的 ``summary`` 全为空，只有
   ``encrypted_content``；只有摘要/正文确实带文字时才生成思考块。
3. **同一场会话可能同时出现在 sessions/ 和 archived_sessions/。**
   按 session_id 去重，保留更新的一份；归档文件是**平铺**的，没有
   日期层级，扫描时两个根都要看。

和 Kimi/Gemini 一样：rollout 是协议日志，字段随版本变化；解析失败时
宁可少一块，也不能把半截事件当正文。
"""

from __future__ import annotations

import json
import re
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


#: 单个工具结果最多保留多少字 —— 和 Claude Code / DeepSeek 适配器一致。
TEXT_LIMIT = 8000

#: 单张图片上限。Codex 把截图以 data URI 塞进 JSONL，一张常见 300KB；
#: 超过上限就当没有，避免一条消息把内存和 payload 撑爆。
IMAGE_BYTES_LIMIT = 12 * 1024 * 1024

#: rollout 文件名里的会话 UUID（文件名兜底；正常应从 session_meta 读）。
_UUID_RE = re.compile(
    r"rollout-.*?-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")

#: Codex 注入的项目指令块：它挂在 user role 下，但不是人说的话。
#: 连同 ``<INSTRUCTIONS>…</INSTRUCTIONS>`` 一起剥掉 —— 有的版本会把
#: 用户真正的问题接在同一块的末尾，整条丢弃会误伤。
_AGENTS_BLOCK = re.compile(
    r"^\s*#\s*AGENTS\.md instructions for.*?</INSTRUCTIONS>", re.S)

#: 用户附件消息里的图片占位标签（真正的字节在 input_image 块里）。
_IMAGE_TAG = re.compile(r"<image\b[^>]*>", re.I)


def default_root() -> Path:
    """Codex 默认的数据目录（不是 sessions 子目录）。"""
    return Path.home() / ".codex"


def _clip_title(text: str, n: int = 24) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[:n].rstrip() + "…"


def _sid_from_name(name: str) -> str:
    """``rollout-<时间>-<uuid>.jsonl`` → ``<uuid>``；不匹配返回空串。

    清单扫描靠文件名取 sid，**不读文件** —— 书架每隔两秒就要问一次
    会话清单，会话多了以后逐个开文件会明显拖慢界面。
    """
    m = _UUID_RE.search(name)
    return m.group(1) if m else ""


def _clean_user(text: str) -> str:
    """去掉 Codex 注入的上下文，只留读者真正写的话。

    处理的三种包装（实测）：

        <environment_context>…</environment_context>    日期 / 工作区
        # AGENTS.md instructions for …                  项目指令
        # Files mentioned by the user: … ## My request: 附件包装
    """
    s = str(text or "")
    if _AGENTS_BLOCK.match(s):
        s = _AGENTS_BLOCK.sub("", s, count=1)
    elif s.lstrip().startswith("# AGENTS.md instructions for"):
        # 没有闭合标签的残缺注入：宁可不显示，也不能把系统提示词当正文。
        return ""
    s = re.sub(r"<environment_context>.*?</environment_context>", "",
               s, flags=re.S)
    # 附件包装：真正的请求在最后一个 "## My request:" 之后。用 find 而不是
    # rfind —— 用户自己的话里可能出现同样的标题，先出现的那个才是包装分隔符。
    marker = "## My request:"
    idx = s.find(marker)
    if idx != -1:
        s = s[idx + len(marker):]
    elif s.lstrip().startswith("# Files mentioned by the user:"):
        # 只有文件清单、没有请求段的残缺包装：整块都是系统生成的。
        return ""
    s = _IMAGE_TAG.sub("", s)
    return s.strip()


def _text_parts(content) -> str:
    """message.content → 纯文本块；图片块交给 ``_images``。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    out: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") not in ("input_text", "output_text", "text"):
            continue
        text = part.get("text")
        if isinstance(text, str) and text.strip():
            out.append(text)
    return "\n".join(out)


def _images(content) -> list[dict]:
    """收集 ``input_image`` 里的 data URI（Codex 截图）。

    远程 URL 图片没有内嵌字节，跳过 —— 和 Claude Code 适配器同一条规则。
    """
    if not isinstance(content, list):
        return []
    out: list[dict] = []
    for part in content:
        if not isinstance(part, dict) or part.get("type") != "input_image":
            continue
        url = str(part.get("image_url") or "")
        if not url.startswith("data:"):
            continue
        header, _, data = url.partition(",")
        if ";base64" not in header or not data:
            continue
        mime = header[5:].split(";", 1)[0] or "image/png"
        # base64 长度约为原始字节的 4/3；先按长度挡掉超大图，避免解码。
        if len(data) > IMAGE_BYTES_LIMIT * 4 // 3:
            continue
        out.append({"mime": mime, "data": data})
    return out


def _reasoning_text(payload: dict) -> str:
    """reasoning 事件 → 可读思考。

    0.174 的 ``summary`` 通常是空数组，只有 ``encrypted_content``；
    这种情况下返回空串，不要硬塞密文。
    """
    out: list[str] = []
    for key in ("summary", "content"):
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                out.append(text)
    return "\n".join(out)


def _tool_input(raw) -> dict:
    """工具参数：dict 原样；JSON 字符串解析；其它（例如 JS 源码）打包。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return {}
        try:
            value = json.loads(s)
        except ValueError:
            return {"input": raw}
        return value if isinstance(value, dict) else {"input": value}
    return {}


def _output_text(value) -> str:
    """工具输出：字符串原样，块数组按 text 拼接。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(filter(None, (_output_text(x) for x in value)))
    if isinstance(value, dict):
        text = value.get("text")
        if isinstance(text, str):
            return text
    return ""


def _tool_name(payload: dict) -> str:
    name = str(payload.get("name") or "tool")
    namespace = str(payload.get("namespace") or "")
    if namespace and not name.startswith(namespace + "."):
        return f"{namespace}.{name}"
    return name


class CodexSource(Source):
    """读 Codex CLI 的 rollout 追加日志。"""

    #: 适配器名字 = 来源键。界面显示 "Codex CLI"（见 api.py）。
    name = "codex-cli"

    #: 会话清单缓存（秒），和 Claude / Kimi / Gemini / DeepSeek 一致。
    _FILE_TTL = 2.0

    def __init__(self, root: Path | str | None = None,
                 backup_root: Path | str | None = None) -> None:
        custom = root is not None
        #: ``root`` 是 ``~/.codex`` 本身（sessions/ 和 session_index 的父目录）。
        self.root = Path(root) if root else default_root()
        self.sessions_root = self.root / "sessions"
        self.archived_root = self.root / "archived_sessions"
        self.index_path = self.root / "session_index.jsonl"
        #: Recto 自己的存档目录；测试传自定义 root 时隔离在测试目录下。
        if backup_root is None:
            anchor = self.root if custom else paths.library_root()
            backup_root = anchor / "session-backups" / self.name
        self.backup_root = Path(backup_root)
        self._cache: tuple[float, dict[str, dict]] | None = None
        #: (mtime_ns, size) -> {session_id: thread_name}
        self._index_cache: tuple[tuple[int, int], dict[str, str]] | None = None
        #: sid -> ((mtime_ns, size), 标题)：文件没变就不重复找第一条用户消息。
        self._title_cache: dict[str, tuple[tuple[int, int], str]] = {}

    # ── 会话发现 ──────────────────────────────────────────────────────

    def _rollout_files(self) -> list[Path]:
        """实时 + 归档两处的 rollout 文件。归档是平铺的，没有日期层级。"""
        files: list[Path] = []
        try:
            files.extend(sorted(self.sessions_root.rglob("rollout-*.jsonl")))
        except OSError:
            pass
        try:
            files.extend(sorted(self.archived_root.glob("rollout-*.jsonl")))
        except OSError:
            pass
        return files

    @staticmethod
    def _peek_meta(path: Path) -> tuple[str, str, str]:
        """只读到 session_meta，返回 ``(sid, cwd, started_at)``。

        正常情况下它是第一行；少数版本前面会先写工具清单，所以最多看 20 行。
        """
        sid = cwd = started = ""
        try:
            with path.open("r", encoding="utf-8") as fh:
                for n, line in enumerate(fh):
                    if n >= 20:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict) or rec.get("type") != "session_meta":
                        continue
                    payload = rec.get("payload") or {}
                    sid = str(payload.get("session_id") or payload.get("id") or "")
                    cwd = str(payload.get("cwd") or "")
                    started = str(payload.get("timestamp") or rec.get("timestamp") or "")
                    break
        except OSError:
            pass
        if not sid:
            m = _UUID_RE.search(path.name)
            if m:
                sid = m.group(1)
        return sid, cwd, started

    def _sessions(self) -> dict[str, dict]:
        now = time.monotonic()
        if self._cache is not None and now - self._cache[0] < self._FILE_TTL:
            return self._cache[1]

        out: dict[str, dict] = {}
        for path in self._rollout_files():
            sid = _sid_from_name(path.name)
            cwd = started = ""
            if not sid:                  # 文件名没认出来时才读文件头兜底
                sid, cwd, started = self._peek_meta(path)
            if not sid:
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            stamp = (st.st_mtime_ns, st.st_size)
            entry = {
                "path": path,
                "cwd": cwd,
                "started_at": started,
                "stamp": stamp,
                "archived": self.archived_root in path.parents,
            }
            old = out.get(sid)
            # 同一 sid 多份时保留更新的；时间戳完全相同则优先实时文件。
            if (old is None or stamp > old["stamp"]
                    or (stamp == old["stamp"] and old["archived"]
                        and not entry["archived"])):
                out[sid] = entry

        # 源被客户端清理后，回退到 Recto 自己的存档：
        # session-backups/codex-cli/<sid>/rollout.jsonl
        try:
            backups = sorted(self.backup_root.glob("*/rollout.jsonl"))
        except OSError:
            backups = []
        for path in backups:
            sid = path.parent.name
            if not sid or sid in out:
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            out[sid] = {
                "path": path,
                # 存档文件不预读头部；_parse 会从 session_meta 里取 cwd 和时间。
                "cwd": "",
                "started_at": "",
                "stamp": (st.st_mtime_ns, st.st_size),
                "archived": False,
                "backup": True,
            }

        self._cache = (now, out)
        return out

    def _entry(self, session_id: str) -> dict | None:
        return self._sessions().get(str(session_id or ""))

    def backup_files(self) -> dict[str, list[tuple[str, Path]]]:
        """实时会话 → 要复制进存档的文件（已存档的会话不再重复列）。

        统一存成 ``rollout.jsonl``：原文件名带时间和 UUID，回退读取时
        不必再解析一遍文件名。
        """
        out: dict[str, list[tuple[str, Path]]] = {}
        for sid, entry in self._sessions().items():
            if entry.get("backup"):
                continue
            out[sid] = [("rollout.jsonl", entry["path"])]
        return out

    # ── 标题 ─────────────────────────────────────────────────────────

    def _thread_names(self) -> dict[str, str]:
        """读 ``session_index.jsonl``：sid → Codex 自己生成的会话名。

        它是追加文件，同名 id 后出现的覆盖先前的 —— 这里顺着读即可。
        索引读不出来不算错：标题还有"第一条用户消息"兜底。
        """
        try:
            st = self.index_path.stat()
        except OSError:
            return {}
        stamp = (st.st_mtime_ns, st.st_size)
        if self._index_cache is not None and self._index_cache[0] == stamp:
            return self._index_cache[1]
        names: dict[str, str] = {}
        try:
            with self.index_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    sid = str(rec.get("id") or "")
                    title = str(rec.get("thread_name") or "").strip()
                    if sid and title:
                        names[sid] = title
        except OSError:
            pass
        self._index_cache = (stamp, names)
        return names

    @staticmethod
    def _peek_first_user(path: Path) -> str:
        """扫到第一条真正的用户消息为止（给标题用，不读完整 rollout）。"""
        try:
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict) or rec.get("type") != "response_item":
                        continue
                    payload = rec.get("payload") or {}
                    if payload.get("type") != "message":
                        continue
                    if payload.get("role") != "user":
                        continue
                    content = payload.get("content")
                    text = _clean_user(_text_parts(content))
                    if text:
                        return text
                    if _images(content):
                        return "[图片]"
        except OSError:
            pass
        return ""

    def _title_of(self, sid: str, entry: dict) -> str:
        name = self._thread_names().get(sid, "")
        if name:
            return _clip_title(name)
        stamp = entry.get("stamp") or (0, 0)
        hit = self._title_cache.get(sid)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        title = _clip_title(self._peek_first_user(entry["path"]))
        self._title_cache[sid] = (stamp, title)
        return title

    # ── Source 接口 ───────────────────────────────────────────────────

    def list_sessions(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for sid, entry in self._sessions().items():
            title = self._title_of(sid, entry) or "Codex CLI 会话"
            out.append((sid, title))
        return out

    def read_session(self, session_id: str) -> SourceSession:
        entry = self._entry(session_id)
        if entry is None:
            raise FileNotFoundError(f"找不到 Codex CLI 会话 {session_id}")
        return self._parse(session_id, entry)

    def mtime_of(self, session_id: str) -> tuple[int, int]:
        entry = self._entry(session_id)
        if entry is None:
            return (0, 0)
        try:
            st = entry["path"].stat()
        except OSError:
            return (0, 0)
        return (st.st_mtime_ns, st.st_size)

    def exists(self, session_id: str) -> bool:
        return self._entry(session_id) is not None

    def source_name(self, session_id: str) -> str:
        return self.name if self._entry(session_id) is not None else ""

    # ── 解析 ─────────────────────────────────────────────────────────

    def _parse(self, session_id: str, entry: dict) -> SourceSession:
        blocks: list[Block] = []
        tools: dict[str, Block] = {}
        cwd = str(entry.get("cwd") or "")
        started = str(entry.get("started_at") or "")
        ended = ""
        line_no = 0

        try:
            fh = entry["path"].open("r", encoding="utf-8")
        except OSError:
            raise FileNotFoundError(
                f"读不了 Codex CLI 会话 {session_id}") from None

        with fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                line_no += 1
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue              # 正在写入的尾部半行：跳过
                if not isinstance(rec, dict):
                    continue

                ts = str(rec.get("timestamp") or "")
                if ts:
                    started = started or ts
                    ended = ts

                rtype = rec.get("type")
                if rtype == "session_meta":
                    payload = rec.get("payload") or {}
                    cwd = str(payload.get("cwd") or cwd)
                    started = str(payload.get("timestamp") or started)
                    continue
                if rtype != "response_item":
                    continue

                payload = rec.get("payload") or {}
                ptype = payload.get("type")
                item_id = str(payload.get("id") or f"line{line_no}")

                if ptype == "message":
                    self._parse_message(payload, item_id, ts, blocks)
                    continue

                if ptype == "reasoning":
                    text = _reasoning_text(payload)
                    if text.strip():
                        blocks.append(Block(
                            block_id=f"{item_id}:0", kind=BLOCK_THINKING,
                            role="assistant", timestamp=ts, text=text))
                    continue

                if ptype in ("function_call", "custom_tool_call"):
                    raw = (payload.get("input")
                           if ptype == "custom_tool_call"
                           else payload.get("arguments"))
                    call_id = str(payload.get("call_id") or item_id)
                    blk = Block(
                        block_id=f"{item_id}:0", kind=BLOCK_TOOL,
                        role="assistant", timestamp=ts, text="",
                        tool_name=_tool_name(payload),
                        tool_input=_tool_input(raw))
                    tools[call_id] = blk
                    blocks.append(blk)
                    continue

                if ptype in ("function_call_output", "custom_tool_call_output"):
                    target = tools.get(str(payload.get("call_id") or ""))
                    if target is not None:
                        text = _output_text(payload.get("output"))
                        target.tool_result = text[:TEXT_LIMIT] + (
                            "\n…（已截断）" if len(text) > TEXT_LIMIT else "")
                    continue

                if ptype == "web_search_call":
                    action = payload.get("action") or {}
                    query = action.get("query") or ""
                    queries = action.get("queries") or []
                    if not query and isinstance(queries, list):
                        query = " / ".join(str(q) for q in queries if q)
                    if query:
                        blocks.append(Block(
                            block_id=f"{item_id}:0", kind=BLOCK_TOOL,
                            role="assistant", timestamp=ts, text="",
                            tool_name="web_search",
                            tool_input={"query": str(query)}))

        first_user = next(
            (b.text for b in blocks
             if b.role == "human" and b.kind == BLOCK_TEXT), "")
        title = _clip_title(self._thread_names().get(session_id, ""))
        if not title:
            title = _clip_title(first_user) or "Codex CLI 会话"

        return SourceSession(
            session_id=session_id,
            title=title,
            cwd=cwd,
            started_at=started,
            ended_at=ended,
            blocks=blocks,
        )

    @staticmethod
    def _parse_message(payload: dict, item_id: str, ts: str,
                       blocks: list[Block]) -> None:
        """message 事件 → 正文 / 图片块。developer / system 一律跳过。"""
        role = payload.get("role")
        if role not in ("user", "assistant"):
            return
        content = payload.get("content")

        if isinstance(content, str):
            parts: list = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            parts = content
        else:
            return

        for index, part in enumerate(parts):
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            bid = f"{item_id}:{index}"

            if ptype in ("input_text", "output_text", "text"):
                text = part.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
                if role == "user":
                    text = _clean_user(text)
                    if not text:
                        continue
                blocks.append(Block(
                    block_id=bid, kind=BLOCK_TEXT,
                    role="human" if role == "user" else "assistant",
                    timestamp=ts, text=text))
                continue

            if ptype == "input_image" and role == "user":
                for image in _images([part]):
                    blocks.append(Block(
                        block_id=bid, kind=BLOCK_IMAGE, role="human",
                        timestamp=ts, text="[图片]", image_id=bid,
                        image_mime=image["mime"],
                        image_data=image["data"]))
