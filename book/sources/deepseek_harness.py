"""DeepSeek Harness（桌面版）的会话记录。

数据位置
--------
    ~/.dsh/sessions/<workspace>/session-<uuid>/session.v4.jsonl.zstd

文件是 **zstd 压缩的 JSONL 事件流**（Python 3.14 起标准库自带
``compression.zstd``，不需要额外依赖）。事件类型里和书有关的只有四类：

    session                     元数据（id / createdAt / cwd）
    user/message                用户消息；只有 source.kind == "user" 是真人
    assistant/message           AI 的一步输出（text / reasoning / tool-call）
    tool/result                 工具结果，按 toolCallId 回填到调用上
    session/title               来源自己生成的标题（后出现的覆盖先前的）

实测坑（2026-12-02，本机 20 场会话）
------------------------------------
1. **``user/message`` 不等于真人发言。** 同一份文件里还有
   ``runtime-context`` / ``time-context`` / ``skill-catalog`` 三种注入消息，
   它们混在用户角色里；不按 ``source.kind`` 过滤，书里会全是系统提示词。
2. **图片不在 JSONL 里。** 消息里只有 ``attachmentId: sha256:<hex>``，
   真正的字节在 ``~/.dsh/attachments/v1/objects/<前两位>/<hex>``。
3. **``tool/call`` 事件和 ``assistant/message`` 里的 tool-call 块是重复的。**
   只取后者，前者只用来在需要时核对；结果仍从 ``tool/result`` 回填。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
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

try:                                    # Python 3.14+ 标准库
    from compression import zstd as _zstd
except ImportError:                     # 3.13 及以前：有第三方包也能用
    try:
        import zstandard as _zstd       # type: ignore[no-redef]
    except ImportError:                 # pragma: no cover - 环境问题
        _zstd = None


#: 单个工具结果最多保留多少字 —— 和 Claude Code 适配器保持一致。
TEXT_LIMIT = 8000
#: 单张图片上限。超过就当没有，避免一条消息把内存/payload 撑爆。
IMAGE_BYTES_LIMIT = 12 * 1024 * 1024


def default_root() -> Path:
    """DeepSeek Harness 默认的会话目录。"""
    return Path.home() / ".dsh" / "sessions"


def default_attachments_root() -> Path:
    """内容寻址的附件仓库。"""
    return Path.home() / ".dsh" / "attachments" / "v1" / "objects"


def _public_sid(name: str) -> str:
    """``session-<uuid>`` → ``<uuid>``。

    和 Kimi 一样：Recto 用 ``sid[:8]`` 做视图前缀，前 8 位必须是十六进制，
    rawBlockId 才能把它剥掉、保证批注锚点稳定。
    """
    return name[len("session-"):] if name.startswith("session-") else name


def _clip_title(text: str, n: int = 24) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[:n].rstrip() + "…"


def _ms_iso(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).isoformat(
            timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _decompress(path: Path) -> str:
    """读 zstd 压缩的 JSONL。解不开时抛 OSError 交给注册表跳过。

    ⚠ 文件是**追加写**的：每次写入都追加一个独立的 zstd frame，实测一场
    7 MB 的会话有 3000 多个 frame。别再用 ``zstd.decompress(data)`` ——
    它每遇到一个 frame 就新建 decompressor、把剩余字节整段切片复制，
    复杂度是 O(帧数 × 文件大小)：单文件 6.7 秒，冷启动 40 秒里 28 秒
    耗在这。流式读（``zstd.open``）逐帧推进、不复制剩余数据，同一
    文件 0.09 秒。
    """
    if _zstd is None:                   # pragma: no cover - 环境问题
        raise OSError("当前 Python 不支持 zstd（需要 3.14+ 或 zstandard 包）")
    try:
        if getattr(_zstd, "__name__", "") == "compression.zstd":
            with _zstd.open(path, "rb") as fh:
                raw = fh.read()
        else:                           # 第三方 zstandard 包
            with path.open("rb") as fh:
                reader = _zstd.ZstdDecompressor().stream_reader(
                    fh, read_across_frames=True)
                with reader:
                    raw = reader.read()
    except OSError:
        raise
    except Exception as exc:            # ZstdError 等 → 按"读不了"处理
        raise OSError(str(exc)) from exc
    return raw.decode("utf-8", errors="replace")


def _content_parts(content) -> list[dict]:
    return [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []


def _text_of(content) -> str:
    return "\n".join(
        str(c.get("text") or "") for c in _content_parts(content)
        if c.get("type") == "text" and str(c.get("text") or "").strip()
    )


class DeepSeekSource(Source):
    """读 DeepSeek Harness 的 zstd 事件流。"""

    name = "deepseek-harness"

    #: 会话清单缓存（秒），和 Claude / Kimi / Gemini 保持一致。
    _FILE_TTL = 2.0

    def __init__(self, root: Path | str | None = None,
                 attachments_root: Path | str | None = None,
                 backup_root: Path | str | None = None) -> None:
        custom = root is not None
        self.root = Path(root) if root else default_root()
        self.attachments_root = (Path(attachments_root) if attachments_root
                                 else default_attachments_root())
        #: Recto 自己的存档目录；测试传自定义 root 时隔离在测试目录下。
        if backup_root is None:
            anchor = self.root if custom else paths.library_root()
            backup_root = Path(anchor) / "session-backups" / self.name
        self.backup_root = Path(backup_root)
        self._cache: tuple[float, dict[str, dict]] | None = None
        #: 清单缓存（秒）：和别的来源一样，2 秒内不重复 stat 每个文件取标题。
        self._list_cache: tuple[float, list[tuple[str, str]]] | None = None
        #: sid -> ((mtime_ns, size), title)：文件没变就不重复解压。
        self._title_cache: dict[str, tuple[tuple[int, int], str]] = {}
        #: 标题的磁盘缓存：冷启动取标题要把所有 zstd 解一遍（本机 0.9 秒），
        #: 文件没变就复用上次的标题。只在用默认根目录（生产）时启用；
        #: 测试传自定义 root 时隔离在测试目录下，不写真实书库。
        self._title_cache_path: Path | None = (
            None if custom
            else paths.library_root() / "cache" / "deepseek-titles.json")
        self._title_disk: dict | None = None
        self._title_disk_dirty = False

    # ── 会话发现 ──────────────────────────────────────────────────────

    def _sessions(self) -> dict[str, dict]:
        now = time.monotonic()
        if self._cache is not None and now - self._cache[0] < self._FILE_TTL:
            return self._cache[1]
        out: dict[str, dict] = {}
        try:
            files = sorted(self.root.glob("*/session-*/session.v4.jsonl.zstd"))
        except OSError:
            files = []
        for path in files:
            sid = _public_sid(path.parent.name)
            if not sid or sid in out:
                continue
            out[sid] = {"dir": path.parent, "path": path}
        # 源被清理后回退到 Recto 存档：
        # session-backups/deepseek-harness/<sid>/session.v4.jsonl.zstd
        try:
            backups = sorted(self.backup_root.glob("*/session.v4.jsonl.zstd"))
        except OSError:
            backups = []
        for path in backups:
            sid = path.parent.name
            if not sid or sid in out:
                continue
            out[sid] = {"dir": path.parent, "path": path, "backup": True}
        self._cache = (now, out)
        return out

    def backup_files(self) -> dict[str, list[tuple[str, Path]]]:
        """实时会话 → 要复制进存档的文件（已存档的会话不再重复列）。"""
        return {sid: [("session.v4.jsonl.zstd", entry["path"])]
                for sid, entry in self._sessions().items()
                if not entry.get("backup")}

    def _stamp(self, entry: dict) -> tuple[int, int]:
        try:
            st = entry["path"].stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return (0, 0)

    def _titles_disk(self) -> dict:
        if self._title_disk is not None:
            return self._title_disk
        data: dict = {}
        if self._title_cache_path is not None:
            try:
                raw = json.loads(
                    self._title_cache_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = raw
            except (OSError, ValueError):
                data = {}
        self._title_disk = data
        return data

    def _save_titles_disk(self) -> None:
        if (self._title_cache_path is None or not self._title_disk_dirty
                or self._title_disk is None):
            return
        path = self._title_cache_path
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self._title_disk, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(path)
            self._title_disk_dirty = False
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _title_of(self, sid: str, entry: dict) -> str:
        """解压后扫标题。标题是事件流的一部分，只能整份解。

        标题取**最后一次**带值的 ``session/title`` 事件 —— 所以从后往前
        找那一行就够了，不用 splitlines 把整份（24 MB）切成几千行。
        """
        stamp = self._stamp(entry)
        hit = self._title_cache.get(sid)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        disk = self._titles_disk()
        saved = disk.get(sid)
        if (isinstance(saved, list) and len(saved) == 3
                and saved[0] == stamp[0] and saved[1] == stamp[1]):
            title = str(saved[2] or "")
            self._title_cache[sid] = (stamp, title)
            return title
        title = ""
        try:
            text = _decompress(entry["path"])
        except OSError:
            text = ""
        if text:
            pos = text.rfind('"session/title"')
            while pos != -1:
                start = text.rfind("\n", 0, pos) + 1
                end = text.find("\n", pos)
                line = text[start:end if end != -1 else len(text)].strip()
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    rec = None
                if isinstance(rec, dict) and rec.get("type") == "session/title":
                    value = str(
                        (rec.get("data") or {}).get("title") or "").strip()
                    if value:
                        title = value
                        break
                pos = text.rfind('"session/title"', 0, pos)
        title = _clip_title(title)
        self._title_cache[sid] = (stamp, title)
        if self._title_cache_path is not None:
            disk[sid] = [stamp[0], stamp[1], title]
            self._title_disk_dirty = True
        return title

    # ── Source 接口 ───────────────────────────────────────────────────

    def list_sessions(self) -> list[tuple[str, str]]:
        now = time.monotonic()
        if (self._list_cache is not None
                and now - self._list_cache[0] < self._FILE_TTL):
            return self._list_cache[1]
        pairs = [(sid, self._title_of(sid, entry))
                 for sid, entry in self._sessions().items()]
        self._save_titles_disk()
        self._list_cache = (now, pairs)
        return pairs

    def read_session(self, session_id: str) -> SourceSession:
        entry = self._sessions().get(str(session_id or ""))
        if entry is None:
            raise FileNotFoundError(f"找不到 DeepSeek 会话 {session_id}")
        return self._parse(session_id, entry)

    def mtime_of(self, session_id: str) -> tuple[int, int]:
        entry = self._sessions().get(str(session_id or ""))
        return self._stamp(entry) if entry is not None else (0, 0)

    def exists(self, session_id: str) -> bool:
        return str(session_id or "") in self._sessions()

    def source_name(self, session_id: str) -> str:
        return self.name if self.exists(session_id) else ""

    # ── 附件 ──────────────────────────────────────────────────────────

    def _attachment(self, att) -> dict | None:
        """``attachmentId: sha256:<hex>`` → ``{mime, data, width, height}``。"""
        if not isinstance(att, dict):
            return None
        aid = str(att.get("attachmentId") or "")
        if not aid.startswith("sha256:"):
            return None
        digest = aid.split(":", 1)[1]
        if len(digest) < 3:
            return None
        path = self.attachments_root / digest[:2] / digest
        try:
            if path.stat().st_size > IMAGE_BYTES_LIMIT:
                return None
            raw = path.read_bytes()
        except OSError:
            return None
        return {
            "mime": str(att.get("mediaType") or "image/png"),
            # 直接给原始字节：附件仓库里本来就是二进制，再 base64 编码一遍
            # 只会和 media 的解码相互抵消（实测 679 张图浪费 0.6 秒）。
            "data": raw,
            "width": int(att.get("width") or 0),
            "height": int(att.get("height") or 0),
        }

    # ── 解析 ──────────────────────────────────────────────────────────

    def _parse(self, session_id: str, entry: dict) -> SourceSession:
        blocks: list[Block] = []
        tools: dict[str, Block] = {}
        title = ""
        cwd = ""
        started = ended = ""
        created_at = 0

        try:
            lines = _decompress(entry["path"]).splitlines()
        except OSError:
            raise FileNotFoundError(f"读不了 DeepSeek 会话 {session_id}")

        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue                  # 尾部半行：跳过，不拖垮整场
            if not isinstance(rec, dict):
                continue

            rtype = rec.get("type")
            ts = _ms_iso(rec.get("time"))
            if ts:
                started = started or ts
                ended = ts or ended

            if rtype == "session":
                # 注意：createdAt / cwd 在**记录顶层**，不在 data 里。
                data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
                cwd = str(rec.get("cwd") or data.get("cwd") or cwd)
                created_at = rec.get("createdAt") or data.get("createdAt") or created_at
                continue

            if rtype == "session/title":
                value = str((rec.get("data") or {}).get("title") or "").strip()
                if value:
                    title = value
                continue

            if rtype == "user/message":
                self._parse_user(rec, ts, blocks)
                continue

            if rtype == "assistant/message":
                self._parse_assistant(rec, ts, blocks, tools)
                continue

            if rtype == "tool/result":
                self._parse_result(rec, tools)

        started = _ms_iso(created_at) or started
        title = _clip_title(title)
        if not title:
            first = next((b.text for b in blocks if b.role == "human"), "")
            title = _clip_title(first) or "DeepSeek 会话"

        return SourceSession(
            session_id=session_id,
            title=title,
            cwd=cwd,
            started_at=started,
            ended_at=ended,
            blocks=blocks,
        )

    def _parse_user(self, rec: dict, ts: str, blocks: list[Block]) -> None:
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        source = data.get("source") if isinstance(data.get("source"), dict) else {}
        # 坑 1：kind 不是 user 的都是系统注入（runtime-context / time-context /
        # skill-catalog …），它们不是读者说的话。
        if source.get("kind") not in ("user", None):
            return
        mid = str(data.get("id") or "")
        if not mid:
            return
        for i, part in enumerate(_content_parts(data.get("content"))):
            btype = part.get("type")
            bid = f"{mid}:{i}"
            if btype == "text":
                text = str(part.get("text") or "")
                if text.strip():
                    blocks.append(Block(bid, BLOCK_TEXT, "human", ts, text=text))
            elif btype == "image":
                att = self._attachment(part.get("attachment"))
                blocks.append(Block(
                    bid, BLOCK_IMAGE, "human", ts, text="[图片]",
                    image_id=bid,
                    image_mime=(att or {}).get("mime", ""),
                    image_data=(att or {}).get("data", ""),
                    image_width=(att or {}).get("width", 0),
                    image_height=(att or {}).get("height", 0),
                ))
            elif btype == "file":
                name = str((part.get("attachment") or {}).get("name") or "")
                if name:
                    blocks.append(Block(bid, BLOCK_TEXT, "human", ts,
                                        text=f"[文件: {name}]"))

    def _parse_assistant(self, rec: dict, ts: str, blocks: list[Block],
                         tools: dict[str, Block]) -> None:
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        mid = str(message.get("id") or "")
        if not mid:
            return
        for i, part in enumerate(_content_parts(message.get("content"))):
            btype = part.get("type")
            bid = f"{mid}:{i}"
            if btype == "text":
                text = str(part.get("text") or "")
                if text.strip():
                    blocks.append(Block(bid, BLOCK_TEXT, "assistant", ts, text=text))
            elif btype == "reasoning":
                text = str(part.get("text") or "")
                if text.strip():
                    blocks.append(Block(bid, BLOCK_THINKING, "assistant", ts,
                                        text=text))
            elif btype == "tool-call":
                name = str(part.get("name") or "")
                args = part.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {"raw": args}
                if not isinstance(args, dict):
                    args = {}
                blk = Block(bid, BLOCK_TOOL, "assistant", ts, text="",
                            tool_name=name, tool_input=args)
                tools[str(part.get("id") or bid)] = blk
                blocks.append(blk)

    def _parse_result(self, rec: dict, tools: dict[str, Block]) -> None:
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        # toolCallId 在 message 里，不在 data 顶层（实测 v4 事件流）。
        call_id = (message.get("toolCallId") or data.get("toolCallId")
                   or (message.get("source") or {}).get("callId") or "")
        target = tools.get(str(call_id))
        if target is None:
            return
        text = _text_of(message.get("content"))
        if text:
            target.tool_result = text[:TEXT_LIMIT] + (
                "\n…（已截断）" if len(text) > TEXT_LIMIT else "")
        for part in _content_parts(message.get("content")):
            if part.get("type") != "image":
                continue
            att = self._attachment(part.get("attachment"))
            if att:
                target.result_images.append(att)
