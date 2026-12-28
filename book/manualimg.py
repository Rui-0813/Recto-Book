"""给导入书里的 ``<AsyncImage>`` 手动补图。

ChatGPT 的富输出里，生成图常常只是一个 ``<AsyncImage query="…"/>``：
导出包里有 query，**没有图片字节**。用户可以在 ChatGPT 里看到它，
但 Recto 没法凭空还原。这里做两件事：

1. 读取时给每个 ``<AsyncImage>`` 标上 ``data-occ``（这条消息里的第几张），
   有补图记录的再注入 ``src="/media/<sid>/<file>"``；
2. 把补图记录存在会话旁边的 ``<sid>.manual-images.json``，**不改正文**
   （``imports/<sid>.jsonl``）。

为什么不直接改 JSONL
--------------------
正文文件是导入的原始记录，重导同一份导出会整体重写它；把用户补的图
写进去会被下一次导入抹掉。sidecar 按 ``(message_id, occurrence)`` 记，
消息 id 由正文确定性算出，所以重开、重导都还在。

为什么 occurrence 在服务端算
----------------------------
客户端渲染时数第几个 ``<AsyncImage>`` 很容易和正文顺序错位（虚拟滚动、
只渲染一部分）。读取时由服务端按文本顺序写死 ``data-occ``，前端只读这个
属性，两边就永远对得上。
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path

from . import media, store

#: 和 importer / imported 用同一个 sid 形状。
_SID_RE = re.compile(r"^[0-9a-f]{32}$")

#: 只认无属性的自闭合/成对 ``<AsyncImage ...>``。GenUI 的输出都是自闭合；
#: 成对写法也支持，但不处理嵌套（没有这个组件）。
_TAG_RE = re.compile(r"<AsyncImage\b[^>]*?/?>", re.IGNORECASE)
_QUERY_RE = re.compile(
    r"\bquery\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", re.IGNORECASE)
_OCC_RE = re.compile(r"\bdata-occ\s*=", re.IGNORECASE)
_SRC_RE = re.compile(r"\bsrc\s*=", re.IGNORECASE)
_OCC_ATTR_RE = re.compile(r"""\s+data-occ\s*=\s*(?:"[^"]*"|'[^']*')""",
                          re.IGNORECASE)
#: 只认 ``inject`` 自己会写的那种路径，别误删正文里本来就有的 src。
_MEDIA_SRC_ATTR_RE = re.compile(r'\s+src\s*=\s*"/media/[^"]*"',
                                re.IGNORECASE)

_lock = threading.RLock()


def _root(root: Path | str | None = None) -> Path:
    return Path(root) if root else store.DEFAULT_LIBRARY / "imports"


def path_of(sid: str, root: Path | str | None = None) -> Path:
    sid = str(sid or "")
    if not _SID_RE.match(sid):
        raise ValueError(f"非法的导入会话 id：{sid!r}")
    return _root(root) / f"{sid}.manual-images.json"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def read(sid: str, *, root: Path | str | None = None) -> list[dict]:
    """读补图记录；文件不在/坏了就当成空列表。"""
    try:
        path = path_of(sid, root=root)
    except ValueError:
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("images") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            occ = int(row.get("occurrence"))
        except (TypeError, ValueError):
            continue
        if occ < 0:
            continue
        file = str(row.get("file") or "")
        if not file:
            continue
        out.append({
            "message_id": str(row.get("message_id") or ""),
            "occurrence": occ,
            "query": str(row.get("query") or ""),
            "file": file,
            "updated_at": str(row.get("updated_at") or ""),
        })
    return out


def _write(sid: str, entries: list[dict], *, root: Path | str | None = None) -> None:
    path = path_of(sid, root=root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "session_id": sid,
        "images": entries,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def upsert(sid: str, *, message_id: str, occurrence: int, query: str,
           file: str, root: Path | str | None = None) -> dict:
    """写一条补图记录；同一个 ``(message_id, occurrence)`` 覆盖旧的。"""
    with _lock:
        entries = read(sid, root=root)
        entry = {
            "message_id": str(message_id or ""),
            "occurrence": int(occurrence),
            "query": str(query or ""),
            "file": str(file or ""),
            "updated_at": _now(),
        }
        replaced = False
        for i, old in enumerate(entries):
            if (old["message_id"] == entry["message_id"]
                    and old["occurrence"] == entry["occurrence"]):
                entries[i] = entry
                replaced = True
                break
        if not replaced:
            entries.append(entry)
        _write(sid, entries, root=root)
        return entry


def occurrences(text: str) -> list[str]:
    """按文本顺序返回每个 ``<AsyncImage>`` 的 query。"""
    out: list[str] = []
    for match in _TAG_RE.finditer(str(text or "")):
        q = _QUERY_RE.search(match.group(0))
        out.append((q.group(1) if q and q.group(1) is not None
                    else (q.group(2) if q else "")) or "")
    return out


def strip_injected(text: str) -> str:
    """去掉 :func:`inject` 加上的显示属性，还原磁盘上的正文。

    分章缓存和内容指纹只应该关心正文；``data-occ`` 和补图后的 ``src``
    是呈现层信息 —— 用户补一张图，不该让整本书的 AI 分章缓存全部作废。
    """
    if not isinstance(text, str) or not _TAG_RE.search(text):
        return text
    if "data-occ" not in text and "/media/" not in text:
        return text

    def repl(match: re.Match) -> str:
        tag = match.group(0)
        tag = _OCC_ATTR_RE.sub("", tag)
        return _MEDIA_SRC_ATTR_RE.sub("", tag)

    out: list[str] = []
    pos = 0
    for match in _TAG_RE.finditer(text):
        out.append(text[pos:match.start()])
        out.append(repl(match))
        pos = match.end()
    out.append(text[pos:])
    return "".join(out)


def _add_attrs(tag: str, extra: str) -> str:
    """把属性插到标签结束前，保留原来的 ``/>`` / ``>``。"""
    if tag.endswith("/>"):
        return tag[:-2].rstrip() + " " + extra + "/>"
    return tag[:-1].rstrip() + " " + extra + ">"


def inject(text: str, *, sid: str, message_id: str,
           entries: list[dict] | None = None,
           media_root: Path | str | None = None) -> str:
    """给一条消息里的 AsyncImage 加 ``data-occ`` / 已补的 ``src``。"""
    if not isinstance(text, str) or "<AsyncImage" not in text:
        return text
    wanted: dict[int, dict] = {}
    for entry in entries or []:
        if entry.get("message_id") == message_id:
            wanted[int(entry["occurrence"])] = entry
    if not wanted and "data-occ=" in text:
        return text

    root = Path(media_root) if media_root else None
    occ = 0
    out: list[str] = []
    pos = 0

    def repl(match: re.Match) -> str:
        nonlocal occ
        tag = match.group(0)
        q = _QUERY_RE.search(tag)
        query = (q.group(1) if q and q.group(1) is not None
                 else (q.group(2) if q else "")) or ""
        entry = wanted.get(occ)
        add: list[str] = []
        if not _OCC_RE.search(tag):
            add.append(f'data-occ="{occ}"')
        if entry and entry.get("query") == query and not _SRC_RE.search(tag):
            path = (media.image_path(root, sid, entry.get("file"))
                    if root is not None else None)
            if path is not None and path.is_file():
                add.append(f'src="/media/{sid}/{path.name}"')
        occ += 1
        return _add_attrs(tag, " ".join(add)) if add else tag

    for match in _TAG_RE.finditer(text):
        out.append(text[pos:match.start()])
        out.append(repl(match))
        pos = match.end()
    out.append(text[pos:])
    return "".join(out)
