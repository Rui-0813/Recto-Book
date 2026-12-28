"""Kimi Code（桌面版内嵌终端）的会话记录。

数据位置
--------
    ~/.kimi-code/sessions/<workspace>/<session>/state.json
    ~/.kimi-code/sessions/<workspace>/<session>/agents/main/wire.jsonl

``wire.jsonl`` 不是普通聊天 JSONL，而是一条**协议事件流**：

    turn.prompt                 你发出的消息（input 是文本块数组）
    context.append_loop_event
      └─ content.part           AI 的回答：part.type = text / think
      └─ tool.call              工具调用（name + args）
      └─ tool.result            工具结果（按 toolCallId 回填）
    turn.ended / prompt.completed / interaction.* / usage.* 等
                                运行状态，不是书的内容

好消息是：用户消息、AI 正文、思考、工具调用和结果都在里面，足够还原一本书。
坏消息是它是**协议日志**，字段随 Kimi Code 版本变化；解析失败时宁可按
“读不出来”处理，也不能把半截事件当正文。

发布时间：2026-11-30。第一个真实样本是 Kimi Code Desktop 的知乎推文会话。
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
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
    return Path.home() / ".kimi-code" / "sessions"


def _desktop_share() -> Path | None:
    """Kimi 桌面版 Work 模式的 shareDir。

    桌面版把 ``shareDir`` 写在 ``%APPDATA%\\kimi-desktop\\daimon-storage.json``；
    用户可以在设置里改到别的盘（这台机器是 ``D:\\KimiData\\daimon-share``）。
    没配置时退回桌面版默认目录。
    """
    appdata = os.environ.get("APPDATA")
    cfg = (Path(appdata) / "kimi-desktop" / "daimon-storage.json"
           if appdata else None)
    if cfg is not None and cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            share = str(data.get("shareDir") or "").strip()
            if share:
                return Path(share)
        except (OSError, ValueError):
            pass
    if appdata:
        fallback = Path(appdata) / "kimi-desktop" / "daimon-share"
        if fallback.is_dir():
            return fallback
    return None


def default_roots() -> list[Path]:
    """Kimi Code 的实时会话 + 桌面版 Work 会话（如果存在）。"""
    roots = [default_root()]
    share = _desktop_share()
    if share is not None:
        roots.append(share / "daimon" / "runtime" / "kimi-code"
                     / "home" / "sessions")
    return [p for p in roots if p.is_dir()]


def _public_sid(sid: str) -> str:
    """去掉 Kimi 的内部前缀，保留 UUID/32hex。

    ``session_<uuid>``（Code）和 ``conv-<32hex>`` / ``ctitle-<uuid>``
    （桌面 Work）的前 8 位都不是十六进制；Recto 的视图前缀是
    ``sid[:8] + ":"``，保留前缀会让 rawBlockId 剥不掉它，批注锚点就不稳。
    """
    for prefix in ("session_", "conv-", "ctitle-"):
        if sid.startswith(prefix):
            return sid[len(prefix):]
    return sid


def _clip_title(text: str, n: int = 24) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[:n].rstrip() + "…"


def _ms_iso(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).isoformat(
            timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _attachment_text(payload: str) -> str:
    """``<attachment>{json}</attachment>`` → 一个可读的附件占位。"""
    try:
        data = json.loads(payload)
    except (ValueError, TypeError):
        return ""
    rows = data if isinstance(data, list) else [data]
    names: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            name = str(row.get("name") or row.get("file_name") or "").strip()
            if name:
                names.append(name)
    return "\n".join(f"[附件: {n}]" for n in names)


def _peek_first_user(wire: Path) -> str:
    """只读到第一条真正的用户消息，给书架填标题用（不读完整 wire）。"""
    try:
        with wire.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict) or rec.get("type") != "turn.prompt":
                    continue
                origin = rec.get("origin") or {}
                if isinstance(origin, dict) and origin.get("kind") not in ("user", None):
                    continue
                text = _input_text(rec.get("input"))
                if text:
                    return text
    except OSError:
        pass
    return ""


def _clean_prompt(text: str) -> str:
    """去掉 Kimi 注入的 ``<system>`` / ``<meta>`` / ``<attachment>``。

    桌面版 Work 会把 PPTD 交付指令、时间元信息和附件 JSON 直接拼在
    用户消息前面；不清洗的话，书的第一句会是一段系统命令，标题也会错。
    """
    s = str(text or "")
    s = re.sub(r"<system>.*?</system>", "", s, flags=re.S)
    s = re.sub(r"<hook_context>.*?</hook_context>", "", s, flags=re.S)
    s = re.sub(r"<session_context>.*?</session_context>", "", s, flags=re.S)
    s = re.sub(r"<meta\b[^>]*/>", "", s)
    s = re.sub(r"<attachment>(.*?)</attachment>",
               lambda m: _attachment_text(m.group(1)), s, flags=re.S)
    return s.strip()


def _input_text(items) -> str:
    """``turn.prompt.input`` → 纯文本（已清洗系统注入）。"""
    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if isinstance(text, str) and text.strip():
            parts.append(text)
    return _clean_prompt("\n\n".join(parts))


def _result_text(result) -> str:
    """``tool.result.result`` → 可读文本（当前版本是 {output: ...}）。"""
    if isinstance(result, dict):
        for key in ("output", "content", "text", "result"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value
            if isinstance(value, list):
                return "\n".join(str(x) for x in value)
        return ""
    if isinstance(result, str):
        return result
    return ""


def parse_wire(lines, session_id: str, state: dict, *,
               title_hint: str = "", cwd: str = "") -> SourceSession:
    """把 ``wire.jsonl`` 的事件行解析成 SourceSession。

    ``lines`` 可以是打开的文件，也可以是导出 ZIP 里的字符串行列表 ——
    实时来源和官方导出 ZIP 共用这一份解析，避免两套规则漂移。
    """
    state = state if isinstance(state, dict) else {}
    blocks: list[Block] = []
    tools: dict[str, Block] = {}
    seen_prompts: set[str] = set()
    started = _ms_iso(state.get("createdAt"))
    ended = _ms_iso(state.get("updatedAt"))

    def add(block_id: str, kind: str, role: str, ts: str, text: str,
            **kw) -> None:
        blocks.append(Block(block_id=block_id, kind=kind, role=role,
                            timestamp=ts, text=text, **kw))

    for line in lines:
        line = str(line).strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue                  # 尾部半行：跳过，不拖垮整场
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        ts = _ms_iso(rec.get("time")) or ended

        if rtype == "turn.prompt":
            # origin.kind=user 才是用户说的话；injection 是日期等系统注入。
            origin = rec.get("origin") or {}
            if isinstance(origin, dict) and origin.get("kind") not in ("user", None):
                continue
            text = _input_text(rec.get("input"))
            if not text:
                continue
            pid = str(rec.get("promptId") or rec.get("turnId") or "")
            if pid in seen_prompts:
                continue
            seen_prompts.add(pid)
            add(f"p{pid}:0", BLOCK_TEXT, "human", ts, text)
            started = started or ts
            ended = ts or ended
            continue

        if rtype != "context.append_loop_event":
            continue
        event = rec.get("event") or {}
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        eid = str(event.get("uuid") or "")

        if etype == "content.part":
            if not eid:
                continue
            part = event.get("part") or {}
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                text = str(part.get("text") or "")
                if text.strip():
                    add(f"{eid}:0", BLOCK_TEXT, "assistant", ts, text)
                    ended = ts or ended
            elif ptype == "think":
                text = str(part.get("think") or "")
                if text.strip():
                    add(f"{eid}:0", BLOCK_THINKING, "assistant", ts, text)
            continue

        if etype == "tool.call":
            if not eid:
                continue
            name = str(event.get("name") or "")
            args = event.get("args") if isinstance(event.get("args"), dict) else {}
            blk = Block(block_id=f"{eid}:0", kind=BLOCK_TOOL,
                        role="assistant", timestamp=ts, text="",
                        tool_name=name, tool_input=args)
            tools[str(event.get("toolCallId") or "")] = blk
            blocks.append(blk)
            ended = ts or ended
            continue

        if etype == "tool.result":
            # ⚠ tool.result **没有自己的 uuid**，只有 parentUuid /
            # toolCallId。所以不能和 content.part 共用上面的 eid 闸门。
            target = tools.get(str(event.get("toolCallId") or ""))
            if target is not None:
                text = _result_text(event.get("result"))
                target.tool_result = text[:8000] + (
                    "\n…（已截断）" if len(text) > 8000 else "")
            continue

    title = str(title_hint or state.get("title") or "").strip()
    if not title:
        first = next((b.text for b in blocks if b.role == "human"), "")
        title = _clip_title(first) or "Kimi Code 会话"

    return SourceSession(
        session_id=session_id,
        title=_clip_title(title),
        cwd=str(cwd or state.get("cwd") or ""),
        started_at=started,
        ended_at=ended,
        blocks=blocks,
    )


class KimiCodeSource(Source):
    """读 Kimi Code 的本地协议日志。"""

    name = "kimi-code"

    #: 会话目录清单缓存（秒）。和 Claude Code 的 2 秒 TTL 保持一致。
    _FILE_TTL = 2.0

    def __init__(self, root: Path | str | None = None,
                 roots: list[Path | str] | None = None,
                 backup_root: Path | str | None = None) -> None:
        custom = roots is not None or root is not None
        if roots is not None:
            self.roots = [Path(r) for r in roots]
        elif root is not None:
            self.roots = [Path(root)]
        else:
            self.roots = default_roots()
        #: 兼容旧调用方；多根时只是第一个。
        self.root = self.roots[0] if self.roots else default_root()
        #: Recto 自己的存档目录；测试传自定义 root 时也隔离在测试目录下。
        if backup_root is None:
            anchor = self.root if custom else paths.library_root()
            backup_root = Path(anchor) / "session-backups" / self.name
        self.backup_root = Path(backup_root)
        self._cache: tuple[float, dict[str, dict]] | None = None

    # ── 目录 / 元数据 ────────────────────────────────────────────────

    def _sessions(self) -> dict[str, dict]:
        """``session_id -> {dir, state, wire}``，2 秒缓存。

        同时扫描 Kimi Code 的 ``~/.kimi-code/sessions`` 和桌面版 Work
        的 ``<shareDir>/daimon/runtime/kimi-code/home/sessions``；两边
        都是 ``<workspace>/<session>/state.json`` 的形状。
        """
        now = time.monotonic()
        if self._cache is not None and now - self._cache[0] < self._FILE_TTL:
            return self._cache[1]
        out: dict[str, dict] = {}
        for root in self.roots:
            try:
                states = sorted(root.glob("*/*/state.json"))
            except OSError:
                continue
            for state_path in states:
                session_dir = state_path.parent
                try:
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    state = {}
                if not isinstance(state, dict):
                    state = {}
                custom = state.get("custom") if isinstance(state.get("custom"), dict) else {}
                # 桌面版会为“给会话起标题”单开一场内部会话；它不是书。
                if custom.get("sessionKind") == "conversation-title":
                    continue
                sid = _public_sid(str(state.get("id") or session_dir.name))
                if not sid or sid in out:
                    continue
                out[sid] = {
                    "dir": session_dir,
                    "state": state,
                    "wire": session_dir / "agents" / "main" / "wire.jsonl",
                    "state_path": state_path,
                }
        # 源被客户端清理后，回退到 Recto 自己的存档：
        # session-backups/kimi-code/<sid>/{state.json,wire.jsonl}
        try:
            backups = sorted(self.backup_root.glob("*/state.json"))
        except OSError:
            backups = []
        for state_path in backups:
            sid = _public_sid(state_path.parent.name)
            if not sid or sid in out:
                continue
            wire = state_path.parent / "wire.jsonl"
            if not wire.is_file():
                continue
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state = {}
            if not isinstance(state, dict):
                state = {}
            out[sid] = {
                "dir": state_path.parent,
                "state": state,
                "wire": wire,
                "state_path": state_path,
                "backup": True,
            }
        self._cache = (now, out)
        return out

    def backup_files(self) -> dict[str, list[tuple[str, Path]]]:
        """实时会话 → 要复制进存档的文件（已存档的会话不再重复列）。"""
        out: dict[str, list[tuple[str, Path]]] = {}
        for sid, entry in self._sessions().items():
            if entry.get("backup"):
                continue
            files = [("state.json", entry["state_path"])]
            if entry["wire"].is_file():
                files.append(("wire.jsonl", entry["wire"]))
            out[sid] = files
        return out

    def _entry(self, session_id: str) -> dict | None:
        return self._sessions().get(str(session_id or ""))

    # ── Source 接口 ───────────────────────────────────────────────────

    def list_sessions(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for sid, entry in self._sessions().items():
            state = entry["state"]
            title = str(state.get("title") or "").strip()
            if not title:
                # 桌面 Work 的 state 常常没有 title；优先读第一条用户消息，
                # 退而用清洗过的 lastPrompt（里面混着 system/meta）。
                title = _peek_first_user(entry["wire"])
            if not title:
                title = _clean_prompt(str(state.get("lastPrompt") or ""))
            if not title:
                title = str(entry["dir"].parent.name or "")
            out.append((sid, _clip_title(title)))
        return out

    def read_session(self, session_id: str) -> SourceSession:
        entry = self._entry(session_id)
        if entry is None:
            raise FileNotFoundError(f"找不到 Kimi Code 会话 {session_id}")
        return self._parse(session_id, entry)

    def mtime_of(self, session_id: str) -> tuple[int, int]:
        entry = self._entry(session_id)
        if entry is None:
            return (0, 0)
        for p in (entry["wire"], entry["state_path"]):
            try:
                st = p.stat()
                return (st.st_mtime_ns, st.st_size)
            except OSError:
                continue
        return (0, 0)

    def exists(self, session_id: str) -> bool:
        return self._entry(session_id) is not None

    def source_name(self, session_id: str) -> str:
        return self.name if self._entry(session_id) is not None else ""

    # ── 解析 ─────────────────────────────────────────────────────────

    @staticmethod
    def _parse(session_id: str, entry: dict) -> SourceSession:
        state = entry["state"]
        wire: Path = entry["wire"]
        try:
            fh = wire.open("r", encoding="utf-8")
        except OSError:
            raise FileNotFoundError(
                f"Kimi Code 会话没有 wire.jsonl：{wire}") from None
        with fh:
            return parse_wire(fh, session_id, state)
