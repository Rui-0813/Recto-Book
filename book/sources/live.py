"""书内对话的数据来源 —— 第二个适配器，也是第一个**可写**的来源。

为什么它在 sources/ 而不是单独一个模块
--------------------------------------
它和 ``ClaudeCodeSource`` 干的是同一件事：把外面某种存储翻译成
``SourceSession``。区别只有两点：

    别人写的（Claude Code）  只读
    应用自己写的（这里）      可读可写

所以上层（pipeline / api / web）不需要知道书是导入的还是聊出来的 ——
这正是「四道可替换接缝」的意思。

存储格式
--------
``<root>/<sid>.jsonl``，一行一条消息::

    {"id": "9f2c…", "role": "human", "text": "……", "ts": "2026-10-19T…Z"}

为什么仍然用 JSONL：内容是**追加**出来的，而追加不需要读旧数据。
崩溃时最多丢半行，读取时跳过即可 —— 和 Claude Code 的日志同一个思路。

★ 内容层「不可变」的新含义：新增之后不能改。
  日志式追加 + 视图式分章，让「对话可以实时发生」和「标注永远不会漂移」
  同时成立。
"""

from __future__ import annotations

import glob
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .. import file_text, media, store
from ..errors import UserValueError
from ..model import BLOCK_FILE, BLOCK_IMAGE, BLOCK_TEXT, Block, SourceSession
from .base import Source

#: sid 只允许 32 位小写十六进制 —— 它会被直接拼进文件名，
#: 不校验就能用 ``../content`` 读到书库外面去。
SID_RE = re.compile(r"^[0-9a-f]{32}$")

#: 标题最多取多少字（和临时分章的章名保持一致）。
TITLE_LIMIT = 24

#: 合法角色。内容层只有这两种。
ROLES = ("human", "assistant")

#: 每条会话一把写锁。两个线程同时追加时必须串行，否则一个 ``write()``
#: 可能在另一个写到一半时插进来，产出两行拼在一起的坏 JSON。
_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def _lock_for(sid: str) -> threading.RLock:
    with _locks_guard:
        lock = _locks.get(sid)
        if lock is None:
            lock = _locks[sid] = threading.RLock()
        return lock


def _now_iso() -> str:
    """UTC ISO 时间，形状和 Claude Code 的 timestamp 一致。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def check_sid(sid: str) -> str:
    """校验 sid，非法就抛 ``ValueError``。

    所有**拼路径**的地方都必须先过这一关；``mtime_of`` 也一样 ——
    读别人的文件同样危险。
    """
    if not isinstance(sid, str) or not SID_RE.match(sid):
        raise UserValueError("live.bad_sid",
                             f"非法的 live 会话 id：{sid!r}", sid=str(sid))
    return sid


class LiveSource(Source):
    """读写「书内对话」的会话文件。"""

    name = "live"

    def __init__(self, root: Path | str | None = None) -> None:
        #: 默认 ``library/live``；测试注入临时目录，绝不碰真实书库。
        self.root = Path(root) if root else store.DEFAULT_LIBRARY / "live"
        #: sid -> ((mtime_ns, size), 标题)
        self._title_cache: dict[str, tuple[tuple[int, int], str]] = {}

    # ── 路径 ──────────────────────────────────────────────────────────

    def _path_of(self, sid: str) -> Path:
        return self.root / f"{check_sid(sid)}.jsonl"

    # ── 写侧 ──────────────────────────────────────────────────────────

    def create_session(self) -> str:
        """生成一个新的会话 id —— **不碰磁盘**。

        第一条消息由 ``append_message()`` 的追加模式建出文件。
        这样「打开了空白页但一句话没说」永远不会留下一本空书，
        进程中途被杀也不会。
        """
        while True:
            sid = uuid.uuid4().hex
            if not self._path_of(sid).exists():
                return sid

    def append_message(self, sid: str, role: str, text: str,
                       id: str | None = None,
                       images: list[dict] | None = None,
                       files: list[dict] | None = None) -> dict:
        """追加一条消息，返回落盘后的记录。

        顺序是 **写整行 → flush → fsync → utime**：

        - 一次写完整行，读者要么看到整行、要么看不到（尾行不完整会被跳过）；
        - fsync 之后才回复前端 —— 说「保存了」就必须真的在盘上；
        - utime 强制刷新时间戳：缓存戳是 ``(mtime_ns, size)``，某些文件系统
          的 mtime 精度不够，连续两次等长写入可能拿到同一个值。

        ``images`` / ``files`` 是**已经落盘**的记录（见 ``live_media.save_images``
        与 ``live_files.save_files``）。``text`` 可以为空，但「文字、图片、
        文件都空」的消息没有意义，直接拒绝。附件只属于人话 —— AI 的回答里
        永远不会有用户上传的图或文件。
        """
        check_sid(sid)
        if role not in ROLES:
            raise ValueError(f"非法的角色：{role!r}")
        if not isinstance(text, str):
            raise TypeError("text 必须是字符串")

        rec_id = id or uuid.uuid4().hex
        shots = _clean_images(rec_id, images if role == "human" else None)
        docs = _clean_files(rec_id, files if role == "human" else None)
        if not text.strip() and not shots and not docs:
            raise ValueError("消息必须有文字、图片或文件")

        rec = {
            "id": rec_id,
            "role": role,
            "text": text,
            "ts": _now_iso(),
        }
        if shots:
            rec["images"] = shots
        if docs:
            rec["files"] = docs
        line = json.dumps(rec, ensure_ascii=False) + "\n"

        with _lock_for(sid):
            self.root.mkdir(parents=True, exist_ok=True)
            path = self._path_of(sid)

            # 上一次进程被杀在写一半处时，文件尾没有换行。直接追加会让
            # 新消息粘在半截 JSON 上，**新消息也一起坏掉**。先补一个换行 ——
            # 半截那行仍然被跳过，但新的一行是干净的。
            prefix = ""
            if path.exists():
                try:
                    if path.stat().st_size:
                        with path.open("rb") as fh:
                            fh.seek(-1, os.SEEK_END)
                            if fh.read(1) != b"\n":
                                prefix = "\n"
                except OSError:
                    pass

            with path.open("a", encoding="utf-8") as fh:
                fh.write(prefix + line)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.utime(path)          # 保证缓存戳一定变化
            except OSError:
                pass                    # 极端情况下缓存慢一拍，不是数据问题
        return rec

    # ── Source 接口 ───────────────────────────────────────────────────

    def list_sessions(self) -> list[tuple[str, str]]:
        """列出全部 live 会话，新的在前。

        不用 Claude Code 那边的 2 秒 TTL：这里的文件由本进程写，
        写完立刻就该出现在书架上。代价只是 glob 一个平铺目录。
        """
        out: list[tuple[str, tuple[int, int], str]] = []
        for raw in glob.glob(str(self.root / "*.jsonl")):
            p = Path(raw)
            sid = p.stem
            if not SID_RE.match(sid):
                continue                # 不是我们写的文件，装作没看见
            try:
                st = p.stat()
            except OSError:
                continue
            stamp = (st.st_mtime_ns, st.st_size)
            hit = self._title_cache.get(sid)
            if hit is not None and hit[0] == stamp:
                title = hit[1]
            else:
                title = self._title_of(p)
                self._title_cache[sid] = (stamp, title)
            out.append((sid, stamp, title))

        out.sort(key=lambda t: t[1][0], reverse=True)   # 最近修改的在前
        return [(sid, title) for sid, _stamp, title in out]

    def read_session(self, session_id: str) -> SourceSession:
        path = self._path_of(session_id)
        if not path.exists():
            raise FileNotFoundError(f"找不到 live 会话 {session_id}")
        return self._parse(path)

    def mtime_of(self, session_id: str) -> tuple[int, int]:
        """``(mtime_ns, size)`` —— **只读**，绝不在里面 utime。

        在 ``mtime_of`` 里 utime 会让戳永远变、缓存永远不命中；
        而且「查询」顺手改文件的修改时间，本身就是错的。
        不存在时返回 ``(0, 0)``，和 Claude Code 适配器的空值形状一致。
        """
        try:
            st = self._path_of(session_id).stat()
        except (OSError, ValueError):
            return (0, 0)
        return (st.st_mtime_ns, st.st_size)

    def exists(self, session_id: str) -> bool:
        try:
            return self._path_of(session_id).is_file()
        except (OSError, ValueError):
            return False

    def source_name(self, session_id: str) -> str:
        return self.name

    # ── 解析 ──────────────────────────────────────────────────────────

    def _messages(self, path: Path) -> list[dict]:
        """读出全部合法消息。

        任何一行非法都跳过，而不是中断整场会话 —— 最常见的原因是
        程序在写最后一行时被杀掉，留下半截 JSON。
        """
        out: list[dict] = []
        try:
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue        # 尾行写了一半 —— 这一条本来就没写成功
                    if not isinstance(rec, dict):
                        continue
                    if not isinstance(rec.get("id"), str) or not rec["id"]:
                        continue
                    if rec.get("role") not in ROLES:
                        continue
                    # 老记录一定有 text；新记录可能只有图片/文件。
                    # 三样都没有才是坏数据。
                    text = rec.get("text")
                    if not isinstance(text, str):
                        text = ""
                    shots = _clean_images(rec["id"], rec.get("images"))
                    docs = _clean_files(rec["id"], rec.get("files"))
                    if not text.strip() and not shots and not docs:
                        continue
                    rec["text"] = text
                    if shots:
                        rec["images"] = shots
                    else:
                        rec.pop("images", None)   # 别把非法条目留在缓存对象里
                    if docs:
                        rec["files"] = docs
                    else:
                        rec.pop("files", None)
                    out.append(rec)
        except OSError:
            pass
        return out

    def _parse(self, path: Path) -> SourceSession:
        blocks: list[Block] = []
        started = ended = ""
        title = ""
        sid = path.stem

        for rec in self._messages(path):
            text = rec["text"]
            shots = rec.get("images") or []
            docs = rec.get("files") or []
            if not title and rec["role"] == "human":
                title = _rec_title(rec)
            ts = rec.get("ts") or ""
            if isinstance(ts, str) and ts:
                started = started or ts
                ended = ts

            # 文字块永远占 :0（有文字时）；图片从 :1 起，文件接在图片后面。
            # 这样「同一条消息有没有文字」不会改变附件的 id。
            if text.strip():
                blocks.append(Block(
                    block_id=f"{rec['id']}:0",
                    kind=BLOCK_TEXT,
                    role=rec["role"],
                    timestamp=ts if isinstance(ts, str) else "",
                    text=text,
                ))
            for n, im in enumerate(shots):
                blocks.append(Block(
                    block_id=f"{rec['id']}:{n + 1}",
                    kind=BLOCK_IMAGE,
                    role=rec["role"],
                    timestamp=ts if isinstance(ts, str) else "",
                    # 纯图消息没有文字：用文件名当图注，也让「一轮一章」
                    # 有一个稳定、跟界面语言无关的章名。
                    text="" if text.strip() else im["name"],
                    image_id=im["file"],
                    image_mime=im["mime"],
                    image_url="/media/%s/%s" % (sid, im["file"]),
                    image_width=im["w"],
                    image_height=im["h"],
                ))
            next_index = len(shots) + 1
            for doc in docs:
                blocks.append(Block(
                    block_id=f"{rec['id']}:{next_index}",
                    kind=BLOCK_FILE,
                    role=rec["role"],
                    timestamp=ts if isinstance(ts, str) else "",
                    # 纯文件消息用文件名当图注 —— 和图片同一条规则。
                    text="" if text.strip() else doc["name"],
                    file_name=doc["name"],
                    file_mime=doc["mime"],
                    file_size=doc["size"],
                    file_url="/media/%s/%s" % (sid, doc["file"]),
                    file_text_id=doc["text_file"],
                    file_chars=doc["chars"],
                    file_pages=doc["pages"],
                    file_note=doc["note"],
                    file_truncated=doc["truncated"],
                ))
                next_index += 1

            # 文件页面的渲染图排在所有文件块后面：它们是**图片块**，
            # 走和截图同一条渲染/发送路径，只是多一个 image_page 标记。
            for doc in docs:
                for page in doc.get("page_images") or []:
                    blocks.append(Block(
                        block_id=f"{rec['id']}:{next_index}",
                        kind=BLOCK_IMAGE,
                        role=rec["role"],
                        timestamp=ts if isinstance(ts, str) else "",
                        text="",
                        image_id=page["file"],
                        image_mime="image/png",
                        image_url="/media/%s/%s" % (sid, page["file"]),
                        image_width=page["w"],
                        image_height=page["h"],
                        image_page=page["page"],
                    ))
                    next_index += 1

        return SourceSession(
            session_id=sid,
            title=title or "新对话",
            cwd="我的对话",
            started_at=started,
            ended_at=ended,
            blocks=blocks,
        )

    def _title_of(self, path: Path) -> str:
        """只读到第一条人话为止 —— 书架不吃正文，别为标题解析全文。"""
        try:
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (isinstance(rec, dict)
                            and rec.get("role") == "human"):
                        got = _rec_title(rec)
                        if got:
                            return got
        except OSError:
            pass
        return "新对话"


#: mime → 扩展名。和 ``media._EXT`` 保持一致；只用于校验文件名，
#: 真正决定扩展名的是写入方 ``media.save_bytes``。
_IMAGE_EXT = {"image/png": "png", "image/jpeg": "jpg",
              "image/gif": "gif", "image/webp": "webp"}


def _clip_title(text: str) -> str:
    text = " ".join(str(text).split())
    return text[:TITLE_LIMIT] + ("…" if len(text) > TITLE_LIMIT else "")


def _dim(raw) -> int:
    """像素/字节数：非法值一律当 0，不让一条坏记录坏掉整本书。"""
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 0
    return max(0, min(n, 10 ** 9))


def _clean_images(rec_id: str, raw) -> list[dict]:
    """把记录里的 ``images`` 过滤成可信的条目。

    读侧和写侧共用这一份：写侧挡住手滑，读侧挡住**盘上被人改过的文件**。
    文件名必须以本消息 id 开头、只能是纯文件名、mime 必须在白名单里、
    扩展名必须对得上 —— 任何一条不满足就丢掉这张图，而不是让整条消息消失。
    """
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("file") or "")
        mime = str(item.get("mime") or "").lower()
        if mime not in media.IMAGE_MIMES:
            continue
        if not name or Path(name).name != name:
            continue
        if not name.startswith("%s-" % rec_id):
            continue
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext != _IMAGE_EXT[mime] and not (mime == "image/jpeg"
                                            and ext == "jpeg"):
            continue
        out.append({
            "file": name,
            "mime": mime,
            "name": _clip_title(item.get("name") or "image"),
            "w": _dim(item.get("w")),
            "h": _dim(item.get("h")),
            "size": _dim(item.get("size")),
        })
    return out


def _clean_files(rec_id: str, raw) -> list[dict]:
    """把记录里的 ``files`` 过滤成可信的条目。

    规则和 ``_clean_images`` 完全同构：文件名必须是纯文件名、必须以
    ``<消息id>-f`` 开头、扩展名必须在解析器白名单里；``text_file`` 必须是
    同前缀的 ``.txt``。任何一条不满足就丢掉这个文件，不让它毁掉整条消息。
    """
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("file") or "")
        if not name or Path(name).name != name:
            continue
        if not name.startswith("%s-f" % rec_id):
            continue
        ext = file_text.ext_of(name)
        if ext not in file_text.KIND_OF_EXT:
            continue

        text_file = str(item.get("text_file") or "")
        if not text_file or Path(text_file).name != text_file:
            continue
        if not text_file.startswith("%s-f" % rec_id):
            continue
        if file_text.ext_of(text_file) != "txt":
            continue

        note = str(item.get("note") or "")
        if note not in ("", "scanned", "math"):
            note = ""
        # 页面渲染图：同样按「纯文件名 + 本消息前缀 + 合法扩展名」过滤。
        pages: list[dict] = []
        for page in item.get("page_images") or []:
            if not isinstance(page, dict):
                continue
            pname = str(page.get("file") or "")
            if not pname or Path(pname).name != pname:
                continue
            if not pname.startswith("%s-f" % rec_id) or not pname.endswith(".png"):
                continue
            try:
                page_no = int(page.get("page") or 0)
            except (TypeError, ValueError):
                page_no = 0
            if not 1 <= page_no <= 100000:
                continue
            pages.append({
                "file": pname,
                "page": page_no,
                "w": _dim(page.get("w")),
                "h": _dim(page.get("h")),
                "size": _dim(page.get("size")),
            })
        out.append({
            "file": name,
            "text_file": text_file,
            "mime": file_text.MIME_OF_EXT.get(ext, "text/plain"),
            "name": _clip_title(item.get("name") or name),
            "size": _dim(item.get("size")),
            "chars": _dim(item.get("chars")),
            "pages": _dim(item.get("pages")),
            "note": note,
            "truncated": bool(item.get("truncated")),
            "page_images": pages,
        })
    return out


def _rec_title(rec: dict) -> str:
    """一条消息能拿来当标题的文字：正文优先，其次图名，最后文件名。"""
    text = rec.get("text")
    if isinstance(text, str) and text.strip():
        return _clip_title(text)
    for im in rec.get("images") or []:
        if isinstance(im, dict) and str(im.get("name") or "").strip():
            return _clip_title(im["name"])
    for doc in rec.get("files") or []:
        if isinstance(doc, dict) and str(doc.get("name") or "").strip():
            return _clip_title(doc["name"])
    return ""
