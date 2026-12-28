"""「导入的对话」来源 —— 读 ``book/importer.py`` 写出的规范化文件。

导出的原始文件可能上百 MB、结构也各不相同；导入时已经解析并写成了
统一的 JSONL（见 importer.py 的模块说明），这里只做最轻的事：

    library/imports/<32hex>.jsonl  →  SourceSession

一层薄适配器的好处是上层（api / layout / 搜索 / 标注）完全不需要知道
「这本书是从 ChatGPT 导进来的」。它和 Claude Code 的会话走同一套规则。

**一份文件 = 一场会话 = 书架上一本书**（用户 2026-10-21 定）。
文件里每段对话的边界记在 meta 行，由 api 变成章节。
"""

from __future__ import annotations

import glob
import json
import re
from pathlib import Path

from .. import manualimg, store
from ..model import BLOCK_IMAGE, BLOCK_TEXT, Block, SourceSession
from .base import Source

#: sid 是内容 hash 的前 32 位十六进制。和 live 共用同一个形状，
#: 这样 path 拼接前可以做同一套校验。
SID_RE = re.compile(r"^[0-9a-f]{32}$")

ROLES = ("human", "assistant")

#: 已经下载到本地的图片：``![图片](/media/<sid>/xxx.png)``。
#: **只切本地的**：还是远程链接的图片（下载失败 / 还没升级的书）保持原样，
#: 当普通文字渲染成可点的链接 —— 阅读页不该去连别人的 CDN。
LOCAL_IMG_RE = re.compile(r"!\[([^\]]*)\]\((/media/[^)\s]+)\)")

#: meta 的 ``format`` / ``source`` → AI 来源键(界面文案由 api.py 负责)。
#: ``mixed`` / ``paste`` 不在表里:识别不出具体 AI,就不给标签。
_PLATFORM_KEYS = {
    "chatgpt": "chatgpt",
    "claude": "claude",
    "kimi-code": "kimi",
    "doubao": "doubao",
}


def check_sid(sid: str) -> str:
    """拼路径前必须过这一关 —— sid 直接来自 URL。"""
    sid = str(sid or "")
    if not SID_RE.match(sid):
        raise ValueError(f"非法的导入会话 id：{sid!r}")
    return sid


def _clip_title(text: str, n: int = 24) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= n else s[:n].rstrip() + "…"


def _split_images(mid: str, role: str, ts: str, text: str) -> list[Block]:
    """一条消息 → 若干块：文字块 + 图片块。

    为什么要切：图片块在 ``segment.route`` 里会被路由成 ``card`` —— 正文里
    显示成一张卡片，点开在页边栏看大图。如果整条消息是一个文本块，图片就
    只是正文里的一个 ``<img>``，没有卡片。

    没有本地图片的消息**原样返回一个块**（``mid:0``），不改变现有书的
    块结构，已存在的划线不会因为这次改动错位。
    """
    hits = list(LOCAL_IMG_RE.finditer(text))
    if not hits:
        return [Block(block_id=f"{mid}:0", kind=BLOCK_TEXT, role=role,
                      timestamp=ts, text=text)]

    out: list[Block] = []
    pos = 0
    for hit in hits:
        before = text[pos:hit.start()].strip()
        if before:
            out.append(Block(block_id=f"{mid}:{len(out)}", kind=BLOCK_TEXT,
                             role=role, timestamp=ts, text=before))
        url = hit.group(2)
        bid = f"{mid}:{len(out)}"
        # text 是卡片的图注。我们抓到的 alt 基本都是「图片」这种占位词，
        # 当图注显示只是噪音，所以留空；image_url 才是页边栏里展开的那张。
        out.append(Block(block_id=bid, kind=BLOCK_IMAGE, role=role,
                         timestamp=ts, text="", image_id=bid,
                         image_url=url))
        pos = hit.end()
    tail = text[pos:].strip()
    if tail:
        out.append(Block(block_id=f"{mid}:{len(out)}", kind=BLOCK_TEXT,
                         role=role, timestamp=ts, text=tail))
    return out


class ImportedSource(Source):
    """把用户导入的导出文件当普通会话来源。"""

    name = "imported"

    def __init__(self, root: Path | str | None = None) -> None:
        #: 默认 ``library/imports``；测试注入临时目录，绝不碰真实书库。
        self.root = Path(root) if root else store.DEFAULT_LIBRARY / "imports"
        #: sid -> ((mtime_ns, size), meta)
        self._meta_cache: dict[str, tuple[tuple[int, int], dict]] = {}

    # ── 路径 / 读 meta ────────────────────────────────────────────────

    def _path_of(self, sid: str) -> Path:
        return self.root / f"{check_sid(sid)}.jsonl"

    def _read_meta(self, path: Path) -> dict:
        """只读第一行。坏文件返回空 dict，绝不抛。"""
        try:
            with path.open("r", encoding="utf-8") as fh:
                line = fh.readline()
            if not line.strip():
                return {}
            meta = json.loads(line)
        except (OSError, ValueError, UnicodeError):
            return {}
        if not isinstance(meta, dict) or meta.get("type") != "meta":
            return {}
        return meta

    def _meta_for(self, path: Path) -> dict:
        sid = path.stem
        try:
            st = path.stat()
        except OSError:
            return {}
        stamp = (st.st_mtime_ns, st.st_size)
        hit = self._meta_cache.get(sid)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        meta = self._read_meta(path)
        self._meta_cache[sid] = (stamp, meta)
        return meta

    # ── Source 接口 ───────────────────────────────────────────────────

    def list_sessions(self) -> list[tuple[str, str]]:
        """列出全部导入会话，最近导入的在前。

        不用 TTL：刚导入的文件必须立刻出现在书架上（和 live 同理）。
        每个文件的失败都自己吞掉 —— registry 的 ``_scan`` 只接 ``OSError``。
        """
        out: list[tuple[str, int, str]] = []
        try:
            paths = glob.glob(str(self.root / "*.jsonl"))
        except OSError:
            return []
        for raw in paths:
            path = Path(raw)
            sid = path.stem
            if not SID_RE.match(sid):
                continue                     # 临时文件、别人的文件，装作没看见
            try:
                st = path.stat()
            except OSError:
                continue
            try:
                meta = self._meta_for(path)
                title = str(meta.get("title") or "").strip()
            except Exception:                # noqa: BLE001 —— 坏文件不能拖垮书架
                title = ""
            out.append((sid, st.st_mtime_ns, title))
        out.sort(key=lambda t: t[1], reverse=True)
        return [(sid, title) for sid, _stamp, title in out]

    def read_session(self, session_id: str) -> SourceSession:
        path = self._path_of(session_id)
        if not path.is_file():
            raise FileNotFoundError(f"找不到导入的会话 {session_id}")
        return self._parse(path)

    def mtime_of(self, session_id: str) -> tuple[int, int]:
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

    # ── 给书架用：这本书其实来自哪个 AI ──────────────────────────────
    #
    # 「导入」只是入口,不是来源。同一批导入书里,有的来自 ChatGPT、有的
    # 来自 Claude、有的来自 Kimi 导出包 —— 平台信息在写盘时就记进了 meta
    # 第一行,这里只负责读出来。**不标**识别不出的(纯粘贴 / 混合格式):
    # 分组已经说了是"导入的对话",编一个标签反而像在装作知道。

    def platform_key(self, session_id: str) -> str:
        """``chatgpt`` / ``claude`` / ``kimi`` / ``doubao``;不知道返回空串。

        两条导入路径写 meta 的口径不同(见 importer.py):文件导出是
        ``source=format=chatgpt``;Kimi 导出包和书签抓取是
        ``source="imported", format=kimi-code / doubao``。所以**先认
        format,再退回 source** —— 已经导入过的老文件不用重导。
        """
        try:
            meta = self._meta_for(self._path_of(session_id))
        except (OSError, ValueError):
            return ""
        for field in ("format", "source"):
            key = _PLATFORM_KEYS.get(str(meta.get(field) or "").strip().lower())
            if key:
                return key
        return ""

    def ai_source_keys(self, session_id: str) -> list[str]:
        key = self.platform_key(session_id)
        return [key] if key else []

    def file_of(self, session_id: str) -> str:
        """导入时的原始文件名。

        页眉里 ``cwd`` 那一格对导入的书没有意义（没有工作目录），拿文件名
        顶上 —— 「Imported · A Balcony Herb Garden.json」比「Imported · 导入」
        有信息量，也不会把中文占位词漏进英文界面。
        """
        try:
            meta = self._meta_for(self._path_of(session_id))
        except (OSError, ValueError):
            return ""
        return str(meta.get("file") or "").strip()

    # ── 给 api 用：对话边界 ──────────────────────────────────────────

    def conversations_of(self, session_id: str) -> list[dict]:
        """每段对话的 ``{index, title, first_block_id}``（meta 行的副本）。"""
        try:
            meta = self._meta_for(self._path_of(session_id))
        except (OSError, ValueError):
            return []
        items = meta.get("conversations")
        if not isinstance(items, list):
            return []
        out: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            block_id = item.get("first_block_id")
            if not isinstance(block_id, str) or not block_id:
                continue
            out.append({
                "index": item.get("index") if isinstance(item.get("index"), int)
                else len(out),
                "title": str(item.get("title") or "").strip(),
                "first_block_id": block_id,
            })
        return out

    def source_index(self) -> dict[str, dict]:
        """``source_id → 这段对话已经在哪本导入书里``。

        续聊判重用：ChatGPT 导出每段对话带 ``id``、Claude 带 ``uuid``，
        同一个 id 再次出现就是同一段对话。没有稳定 id 的导出（匿名样本）
        不会进这张表，也就不会被误判成续聊。

        返回 ``{source_id: {session_id, book_title, conv_index,
        conv_count, first_block_id}}``。同一个 source_id 出现在多本书里时
        优先**单对话书**（``conv_count == 1``），其次取 mtime 最新的那本。
        实现委托给 :func:`book.importer.source_index`，预览与写盘共用
        同一套判定，避免两处口径漂移。
        """
        from .. import importer
        return importer.source_index(self.root)

    # ── 解析 ─────────────────────────────────────────────────────────

    def _parse(self, path: Path) -> SourceSession:
        meta = self._read_meta(path)
        blocks: list[Block] = []
        stamps: list[str] = []
        # 手动补图的 sidecar：每条 assistant 消息读取时注入 src/data-occ。
        manual = manualimg.read(path.stem, root=self.root)
        media_root = Path(self.root).parent / "media"

        try:
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue            # 尾行被截断 / 手改坏了
                    if not isinstance(rec, dict):
                        continue
                    # meta 行可能是第一行，也可能因为手改出现在别处。
                    if rec.get("type") == "meta":
                        continue
                    mid = rec.get("id")
                    role = rec.get("role")
                    text = rec.get("text")
                    if not isinstance(mid, str) or not mid:
                        continue
                    if role not in ROLES:
                        continue
                    if not isinstance(text, str) or not text.strip():
                        continue
                    ts = rec.get("ts") if isinstance(rec.get("ts"), str) else ""
                    if ts:
                        stamps.append(ts)
                    if role == "assistant":
                        # 只给助手消息注入：用户消息走 linksOnlyHtml，
                        # 本来就不渲染 GenUI 组件。
                        text = manualimg.inject(
                            text, sid=path.stem, message_id=mid,
                            entries=manual, media_root=media_root)
                    blocks.extend(_split_images(mid, role, ts, text))
        except (OSError, UnicodeError):
            raise FileNotFoundError(f"导入文件读不出来：{path.name}")

        if not blocks:
            raise FileNotFoundError(f"导入文件里没有可读消息：{path.name}")

        title = str(meta.get("title") or "").strip()
        if not title:
            first_human = next((b.text for b in blocks if b.role == "human"), "")
            title = _clip_title(first_human) or "导入的对话"

        return SourceSession(
            session_id=path.stem,
            title=title,
            cwd="导入",
            started_at=stamps[0] if stamps else "",
            ended_at=stamps[-1] if stamps else "",
            blocks=blocks,
        )
