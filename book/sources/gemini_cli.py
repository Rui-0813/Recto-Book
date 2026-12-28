"""Gemini CLI 的会话记录。

数据位置
--------
    ~/.gemini/tmp/<project>/chats/session-*.jsonl
    ~/.gemini/history/<project>/.project_root

它不是“一行一条消息”，而是一条**追加式操作日志**：

    首行 / $set          元数据（sessionId / projectHash / startTime …）
    {id,type:"user"}     用户消息
    {id,type:"gemini"}   AI 消息（content / thoughts / toolCalls）
    {$patch:{updates}}   按消息 id 增量替换 content、合并 toolCalls.result
    {$patch:{removeIds}} 删除消息
    {$patch:{orderIds}}  重排消息
    {$rewindTo:"<id>"}   回退：删掉该 id 及其之后的全部消息
    {type:"info"|"error"} 运行状态，不是书的内容

为什么要重放而不是“读最后一条”
------------------------------
Gemini 流式输出时会把同一条消息的 content 反复 patch；工具结果也会在
后续 patch 里合并进 toolCalls。直接取原始消息记录，会得到一堆空 content
或缺少工具结果的半成品。这里照着 Gemini CLI 自己的
`createJsonlRecordAccumulator` 语义重放，再翻译成 Recto 的 Block。

Gemini CLI 0.71.1 的 bundle 是 Apache-2.0；这里不是复制它的代码，而是
按它的公开读取规则写一个最小只读实现。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .. import paths
from ..model import (
    BLOCK_TEXT,
    BLOCK_THINKING,
    BLOCK_TOOL,
    Block,
    SourceSession,
)
from .base import Source


def default_root() -> Path:
    return Path.home() / ".gemini" / "tmp"


def _clip_title(text: str, n: int = 24) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[:n].rstrip() + "…"


def _content_text(content) -> str:
    """Gemini 的 content 可能是字符串，也可能是 part 数组。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out: list[str] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                out.append(part["text"])
        return "\n".join(out)
    return ""


def _ignored_user(text: str) -> bool:
    """Gemini 自己的“不算用户内容”规则。

    `<session_context>` / `<hook_context>` 是 CLI 注入的上下文；`/`、`?`
    开头的是斜杠命令 / 帮助，不是读者写的话。
    """
    s = str(text or "").strip()
    return (not s or s.startswith("/") or s.startswith("?")
            or s.startswith("<session_context>")
            or s.startswith("<hook_context>"))


def _tool_result_text(result) -> str:
    """toolCalls[i].result → 可读文本。

    当前版本是 ``[{functionResponse: {response: {output: "..."}}}]``。
    """
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("output", "content", "text"):
            if isinstance(result.get(key), str):
                return result[key]
        fr = result.get("functionResponse")
        if isinstance(fr, dict):
            return _tool_result_text(fr.get("response"))
        return ""
    if isinstance(result, list):
        return "\n".join(filter(None, (_tool_result_text(x) for x in result)))
    return ""


def _tool_call_name(tc: dict) -> str:
    return str(tc.get("name") or tc.get("displayName") or "")


def _tool_call_input(tc: dict) -> dict:
    args = tc.get("args")
    return args if isinstance(args, dict) else {}


class GeminiSource(Source):
    """读 Gemini CLI 的本地追加日志。"""

    name = "gemini"

    _FILE_TTL = 2.0

    def __init__(self, root: Path | str | None = None,
                 history_root: Path | str | None = None,
                 backup_root: Path | str | None = None) -> None:
        custom = root is not None
        self.root = Path(root) if root else default_root()
        #: ``history/<project>/.project_root`` 在 ``tmp`` 的兄弟目录。
        self.history_root = (Path(history_root) if history_root is not None
                             else self.root.parent / "history")
        #: Recto 自己的存档目录；测试传自定义 root 时隔离在测试目录下。
        if backup_root is None:
            anchor = self.root if custom else paths.library_root()
            backup_root = Path(anchor) / "session-backups" / self.name
        self.backup_root = Path(backup_root)
        self._cache: tuple[float, dict[str, dict]] | None = None

    # ── 会话发现 ──────────────────────────────────────────────────────

    def _sessions(self) -> dict[str, dict]:
        now = time.monotonic()
        if self._cache is not None and now - self._cache[0] < self._FILE_TTL:
            return self._cache[1]
        out: dict[str, dict] = {}
        try:
            files = sorted(self.root.glob("*/chats/session-*.jsonl"))
        except OSError:
            files = []
        for path in files:
            meta, first_user = self._peek(path)
            sid = str(meta.get("sessionId") or "")
            if not sid:
                continue
            project = path.parent.parent.name
            out[sid] = {
                "path": path,
                "project": project,
                "meta": meta,
                "title": _clip_title(first_user or project or sid),
                "cwd": self._project_root(project),
            }
        # 源被清理后回退到 Recto 存档：
        # session-backups/gemini/<sid>/session.jsonl
        try:
            backups = sorted(self.backup_root.glob("*/session.jsonl"))
        except OSError:
            backups = []
        for path in backups:
            sid = path.parent.name
            if not sid or sid in out:
                continue
            meta, first_user = self._peek(path)
            out[sid] = {
                "path": path,
                "project": "",
                "meta": meta,
                "title": _clip_title(first_user or sid),
                "cwd": "",
                "backup": True,
            }
        self._cache = (now, out)
        return out

    def backup_files(self) -> dict[str, list[tuple[str, Path]]]:
        """实时会话 → 要复制进存档的文件（已存档的会话不再重复列）。"""
        return {sid: [("session.jsonl", entry["path"])]
                for sid, entry in self._sessions().items()
                if not entry.get("backup")}

    def _project_root(self, project: str) -> str:
        p = self.history_root / project / ".project_root"
        try:
            return p.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    @staticmethod
    def _peek(path: Path) -> tuple[dict, str]:
        """只读到第一条真正的用户消息，给书架填标题用。"""
        meta: dict = {}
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
                    if not isinstance(rec, dict):
                        continue
                    if not meta and rec.get("sessionId"):
                        meta = rec
                        continue
                    if rec.get("type") == "user":
                        text = _content_text(rec.get("content"))
                        if not _ignored_user(text):
                            return meta, text
        except OSError:
            pass
        return meta, ""

    # ── Source 接口 ───────────────────────────────────────────────────

    def list_sessions(self) -> list[tuple[str, str]]:
        return [(sid, entry["title"])
                for sid, entry in self._sessions().items()]

    def read_session(self, session_id: str) -> SourceSession:
        entry = self._sessions().get(str(session_id or ""))
        if entry is None:
            raise FileNotFoundError(f"找不到 Gemini 会话 {session_id}")
        return self._replay(session_id, entry)

    def mtime_of(self, session_id: str) -> tuple[int, int]:
        entry = self._sessions().get(str(session_id or ""))
        if entry is None:
            return (0, 0)
        try:
            st = entry["path"].stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return (0, 0)

    def exists(self, session_id: str) -> bool:
        return str(session_id or "") in self._sessions()

    def source_name(self, session_id: str) -> str:
        return self.name if self.exists(session_id) else ""

    # ── 重放：照 Gemini CLI 的 accumulator 语义 ─────────────────────

    @staticmethod
    def _apply_patch(patch: dict, messages: dict) -> None:
        target = messages.get(str(patch.get("id") or "")) if patch.get("id") else None
        if target is None:
            return
        if "content" in patch and patch.get("content") is not None:
            target["content"] = patch["content"]
        # 工具结果只在原有 toolCalls 上合并；不新增调用。
        if isinstance(patch.get("toolCalls"), list) and target.get("type") == "gemini":
            calls = target.get("toolCalls")
            if isinstance(calls, list):
                by_id = {str(tc.get("id") or ""): tc for tc in calls
                         if isinstance(tc, dict)}
                for tcp in patch["toolCalls"]:
                    if not isinstance(tcp, dict):
                        continue
                    tc = by_id.get(str(tcp.get("id") or ""))
                    if tc is not None and "result" in tcp:
                        tc["result"] = tcp["result"]

    @classmethod
    def _replay(cls, session_id: str, entry: dict) -> SourceSession:
        path: Path = entry["path"]
        messages: dict[str, dict] = {}
        meta: dict = dict(entry["meta"])

        try:
            fh = path.open("r", encoding="utf-8")
        except OSError:
            raise FileNotFoundError(f"Gemini 会话读不出来：{path}") from None

        with fh:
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

                if "$rewindTo" in rec:
                    rewind = str(rec.get("$rewindTo") or "")
                    ids = list(messages)
                    if rewind in messages:
                        cut = ids.index(rewind)
                        for mid in ids[cut:]:
                            messages.pop(mid, None)
                    else:
                        messages.clear()
                    continue

                if isinstance(rec.get("$patch"), dict):
                    patch = rec["$patch"]
                    # 单条 patch 可能把自己的 id 放在 patch 顶层，也可能
                    # 把一组更新放在 updates 里；两种都照 Gemini 的语义处理。
                    if isinstance(patch.get("id"), str):
                        cls._apply_patch(patch, messages)
                    if isinstance(patch.get("updates"), list):
                        for item in patch["updates"]:
                            if isinstance(item, dict):
                                cls._apply_patch(item, messages)
                    for mid in patch.get("removeIds") or []:
                        if isinstance(mid, str):
                            messages.pop(mid, None)
                    order = patch.get("orderIds")
                    if isinstance(order, list):
                        order_set = {mid for mid in order
                                     if isinstance(mid, str) and mid in messages}
                        prefix = [(mid, msg) for mid, msg in messages.items()
                                  if mid not in order_set]
                        ordered = [(mid, messages[mid]) for mid in order
                                   if isinstance(mid, str) and mid in messages]
                        messages.clear()
                        messages.update(prefix)
                        messages.update(ordered)
                    continue

                if isinstance(rec.get("$set"), dict):
                    updates = rec["$set"]
                    if isinstance(updates.get("messages"), list):
                        messages.clear()
                        for msg in updates["messages"]:
                            if isinstance(msg, dict) and msg.get("id"):
                                messages[str(msg["id"])] = msg
                    meta.update({k: v for k, v in updates.items()
                                 if k != "messages"})
                    continue

                # 普通消息记录：有 id，且没有 $patch。
                mid = rec.get("id")
                if isinstance(mid, str) and mid:
                    messages[mid] = rec

        # 转换为 Recto 的 Block。顺序就是 messages 的插入顺序（已应用 orderIds）。
        blocks: list[Block] = []
        first_user = ""
        for mid, msg in messages.items():
            mtype = msg.get("type")
            ts = str(msg.get("timestamp") or "")
            if mtype == "user":
                text = _content_text(msg.get("content"))
                if _ignored_user(text):
                    continue
                if not first_user:
                    first_user = text
                blocks.append(Block(block_id=f"{mid}:0", kind=BLOCK_TEXT,
                                    role="human", timestamp=ts, text=text))
                continue

            if mtype != "gemini":
                continue

            text = _content_text(msg.get("content"))
            thoughts = msg.get("thoughts") if isinstance(msg.get("thoughts"), list) else []
            for i, th in enumerate(thoughts):
                if not isinstance(th, dict):
                    continue
                body = str(th.get("description") or th.get("subject") or "").strip()
                if body:
                    blocks.append(Block(
                        block_id=f"{mid}:t{i}", kind=BLOCK_THINKING,
                        role="assistant", timestamp=ts, text=body))
            if text.strip():
                blocks.append(Block(block_id=f"{mid}:0", kind=BLOCK_TEXT,
                                    role="assistant", timestamp=ts, text=text))

            calls = msg.get("toolCalls") if isinstance(msg.get("toolCalls"), list) else []
            for i, tc in enumerate(calls):
                if not isinstance(tc, dict):
                    continue
                name = _tool_call_name(tc)
                result = _tool_result_text(tc.get("result"))
                blocks.append(Block(
                    block_id=f"{mid}:c{i}", kind=BLOCK_TOOL,
                    role="assistant", timestamp=ts, text="",
                    tool_name=name, tool_input=_tool_call_input(tc),
                    tool_result=result[:8000] + (
                        "\n…（已截断）" if len(result) > 8000 else "")))

        title = _clip_title(first_user) or entry.get("title") or session_id
        return SourceSession(
            session_id=session_id,
            title=title,
            cwd=str(entry.get("cwd") or ""),
            started_at=str(meta.get("startTime") or ""),
            ended_at=str(meta.get("lastUpdated") or ""),
            blocks=blocks,
        )
