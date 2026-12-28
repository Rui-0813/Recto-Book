"""书内对话发文件：校验、解析、落盘、清理。

和 ``live_media.py`` 是同一个位置的两个模块，分工刻意保持对称：

    图片：字节可信 → 按文件头嗅探 → 存原图
    文件：字节可信 → 按文件头嗅探 → **解析成文字** → 存原件 + 存文字

为什么解析必须在**落盘之前**
----------------------------
解析失败（加密 PDF、坏掉的 docx、把 exe 改名成 .pdf）如果发生在落盘之后，
就会留下一批没人引用的孤儿文件。先校验、先解析、再写盘，任何一步失败
整条消息 400，磁盘上什么都不留。

为什么不把解析文字写进 JSONL 记录
---------------------------------
一份教材可能抽出几十万字。写进记录会让「打开书架」每次都解析一遍大文件，
payload 也会跟着膨胀。所以文字单独存成 ``<消息id>-f<n>.txt``，
记录里只留字符数；只有 ``chat.build_messages`` 需要时才读盘。
"""

from __future__ import annotations

import base64
import binascii
import os
from pathlib import Path

from . import file_text, pdf_pages
from .errors import UserValueError

#: 一条消息最多几个文件。图片已经有单条 4 张的上限，文件再少一点。
MAX_FILES_PER_MESSAGE = 3

#: 单个文件原始字节上限。
MAX_FILE_BYTES = 10 * 1024 * 1024

#: 一条消息里所有文件的总字节上限。
MAX_TOTAL_FILE_BYTES = 20 * 1024 * 1024

#: 整个请求体（JSON + base64）的上限。base64 比原始字节大 1/3。
MAX_FILES_REQUEST_BYTES = 40 * 1024 * 1024

#: 一个文件最多带几页渲染图（和 file_text 的候选页上限一致）。
MAX_PAGE_IMAGES = file_text.MAX_PAGE_IMAGES

#: 一份文件的页面图片总字节上限。实测一页 1080×810 的 PNG 约 166KB，
#: 12 页约 2MB；这里留足余量，防止竖版高分辨率扫描页把请求撑爆。
MAX_PAGE_BYTES = 12 * 1024 * 1024

#: 文件名最多留多少字（只用于显示，不参与拼路径）。
NAME_LIMIT = 80

#: 允许出现在 /media 路径里的扩展名：解析器的白名单 + 抽取出来的 .txt
#: + 渲染出来的页面图片。
_PATH_EXT = (frozenset(file_text.KIND_OF_EXT)
             | {"txt", "png", "jpg", "jpeg", "webp", "gif"})


def _name_of(raw, index: int) -> str:
    """客户端文件名 → 安全显示名（basename、可打印、限长）。"""
    name = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:NAME_LIMIT] or "file-%d" % (index + 1)


def _decode(item: dict, index: int) -> bytes:
    raw = item.get("data")
    if raw is None:
        raw = item.get("base64")
    if not isinstance(raw, str) or not raw.strip():
        raise UserValueError("live.file_decode",
                             "第 %d 个文件没有内容" % (index + 1),
                             index=index + 1)

    # 前端 FileReader 给的是 data URL；也允许直接贴裸 base64。
    if raw.lstrip().lower().startswith("data:"):
        _head, sep, tail = raw.partition(",")
        if not sep:
            raise UserValueError("live.file_decode",
                                 "第 %d 个文件的 data URL 不完整" % (index + 1),
                                 index=index + 1)
        raw = tail

    raw = "".join(raw.split())
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise UserValueError("live.file_decode",
                             "第 %d 个文件不是合法的 base64" % (index + 1),
                             index=index + 1) from None
    if not data:
        raise UserValueError("live.file_decode",
                             "第 %d 个文件是空的" % (index + 1),
                             index=index + 1)
    return data


def validate_files(items, *, allow_pages: bool = True) -> list[dict]:
    """把请求体里的 ``files`` 变成**已解析**的列表。

    返回每一项::

        {data, name, ext, kind, mime,
         text, chars, pages, note, truncated,
         page_images: [{page, data, w, h}]}

    ``allow_pages=False``（模型明确不支持看图）时跳过页面渲染：
    渲染出来的图只能给模型看，存着只会占空间；文字照常解析。

    任何一项不合格整条消息失败 —— 和图片一样，不允许悄悄丢一个，
    否则用户会以为「明明发了三个，书里只有两个」。
    """
    if items is None or items == []:
        return []
    if not isinstance(items, list):
        raise UserValueError("live.bad_files", "files 必须是一个数组")

    if len(items) > MAX_FILES_PER_MESSAGE:
        raise UserValueError(
            "live.file_too_many",
            "一条消息最多发 %d 个文件，这次发了 %d 个"
            % (MAX_FILES_PER_MESSAGE, len(items)),
            max=MAX_FILES_PER_MESSAGE, count=len(items))

    out: list[dict] = []
    total = 0
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise UserValueError("live.bad_files",
                                 "第 %d 个文件的格式不对" % (index + 1),
                                 index=index + 1)
        data = _decode(item, index)
        if len(data) > MAX_FILE_BYTES:
            raise UserValueError(
                "live.file_too_big",
                "第 %d 个文件太大（%d 字节，上限 %d）"
                % (index + 1, len(data), MAX_FILE_BYTES),
                index=index + 1, size=len(data), limit=MAX_FILE_BYTES)
        total += len(data)
        if total > MAX_TOTAL_FILE_BYTES:
            raise UserValueError(
                "live.files_too_big",
                "文件总大小超限（%d 字节，上限 %d）"
                % (total, MAX_TOTAL_FILE_BYTES),
                size=total, limit=MAX_TOTAL_FILE_BYTES)

        name = _name_of(item.get("name"), index)
        kind = file_text.kind_of(name)

        # 解析（内部含文件头校验）。失败在这里抛，什么都不写。
        try:
            parsed = file_text.extract(name, data)
        except UserValueError as exc:
            # 序号补进错误信息：用户一次发三个文件时需要知道是哪个坏了。
            exc.params.setdefault("index", index + 1)
            exc.params.setdefault("name", name)
            raise
        except Exception as exc:            # noqa: BLE001  解析器内部意外
            raise UserValueError(
                "live.file_parse_failed",
                "第 %d 个文件解析失败：%s" % (index + 1, exc),
                index=index + 1, name=name, detail=str(exc)) from None

        ext = file_text.ext_of(name)
        page_images: list[dict] = []
        candidates = parsed.get("candidate_pages") or []
        if kind == "pdf" and allow_pages and candidates:
            try:
                rendered = pdf_pages.render_pages(data, candidates)
            except Exception:           # noqa: BLE001  渲染失败只损失图片
                rendered = []
            total_pages = 0
            for item_page in rendered:
                if len(page_images) >= MAX_PAGE_IMAGES:
                    break
                if total_pages + len(item_page["data"]) > MAX_PAGE_BYTES:
                    break
                total_pages += len(item_page["data"])
                page_images.append(item_page)

        out.append({
            "data": data,
            "name": name,
            "ext": ext,
            "kind": kind,
            "mime": file_text.MIME_OF_EXT.get(ext, "text/plain"),
            "page_images": page_images,
            **parsed,
        })
    return out


def _atomic_write(path: Path, data: bytes) -> None:
    """先写同目录临时文件、再 ``os.replace`` —— 读者永远看不到半个文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.part-%s" % (path.name, os.getpid()))
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def save_files(media_root: Path, sid: str, message_id: str,
               prepared: list[dict]) -> list[dict]:
    """把校验过的文件写进 ``<media_root>/<sid>/``，返回记录列表。

    每个文件写两份：

        <消息id>-f<n>.<原扩展名>   原件（供「打开原文件」/ 下载）
        <消息id>-f<n>.txt          抽取出来的文字（模型和卡片用）

    任何一步失败：删掉已经写成功的，抛 ``live.file_write_failed``。
    """
    root = Path(media_root) / sid
    written: list[dict] = []
    try:
        for index, item in enumerate(prepared):
            stem = "%s-f%d" % (message_id, index + 1)
            ext = item["ext"] or "bin"
            path = root / ("%s.%s" % (stem, ext))
            _atomic_write(path, item["data"])
            # 不能直接叫 ``<stem>.txt``：用户发来的本来就是 txt 时，
            # 抽取结果会把原件覆盖掉。
            text_path = root / (stem + ".text.txt")
            _atomic_write(text_path, item["text"].encode("utf-8"))

            # 公式页 / 扫描页的渲染图：<stem>-p<页码>.png
            page_recs: list[dict] = []
            for page_item in item.get("page_images") or []:
                page_no = int(page_item["page"])
                page_name = "%s-p%d.png" % (stem, page_no)
                _atomic_write(root / page_name, page_item["data"])
                page_recs.append({
                    "file": page_name,
                    "page": page_no,
                    "w": int(page_item.get("w") or 0),
                    "h": int(page_item.get("h") or 0),
                    "size": len(page_item["data"]),
                })

            written.append({
                "file": path.name,
                "text_file": text_path.name,
                "mime": item["mime"],
                "name": item["name"],
                "size": len(item["data"]),
                "chars": item["chars"],
                "pages": item["pages"],
                "note": item["note"],
                "truncated": bool(item["truncated"]),
                "page_images": page_recs,
            })
    except OSError as exc:
        delete_files(media_root, sid, written)
        raise UserValueError("live.file_write_failed",
                             "文件没能保存：%s" % exc,
                             detail=str(exc)) from None
    return written


def delete_files(media_root: Path, sid: str, records: list[dict]) -> None:
    """best effort 地删掉一批刚写的文件 —— 消息没保存成功时不留孤儿。"""
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        names = [str(rec.get("file") or ""), str(rec.get("text_file") or "")]
        for page in rec.get("page_images") or []:
            if isinstance(page, dict):
                names.append(str(page.get("file") or ""))
        for name in names:
            path = _path_in(Path(media_root), sid, name)
            if path is None:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _path_in(media_root: Path, sid: str, filename: str) -> Path | None:
    """把 ``<sid>/<filename>`` 解析成真实路径；任何可疑输入返回 ``None``。"""
    name = str(filename or "")
    if not name or Path(name).name != name:
        return None
    ext = file_text.ext_of(name)
    if ext not in _PATH_EXT:
        return None
    root = Path(media_root)
    target = (root / sid / name).resolve()
    try:
        target.relative_to((root / sid).resolve())
    except ValueError:
        return None
    return target


def file_path(media_root: Path, sid: str, filename: str) -> Path | None:
    """原件路径（用于「打开原文件」）。"""
    return _path_in(media_root, sid, filename)


def text_path(media_root: Path, sid: str, filename: str) -> Path | None:
    """抽取文字的路径；只接受 ``.txt``。"""
    if file_text.ext_of(filename) != "txt":
        return None
    return _path_in(media_root, sid, filename)
