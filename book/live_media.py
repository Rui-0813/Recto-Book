"""书内对话发图片：校验、落盘、清理。

为什么单独一个模块
------------------
``media.py`` 管的是「图片已经确定了，怎么存、怎么给 URL」；
这里管的是「用户从浏览器传上来的东西，能不能信」。

两者的失败方式完全不同：media 的失败是磁盘问题，这里的失败是**输入问题** ——
base64 坏了、图太大、把 exe 改名成 .png、一次发 30 张。输入问题必须变成
带错误码的人话，而不是让 ``binascii`` 抛一个用户看不懂的异常。

信任边界只有一条：**字节是唯一可信的**。
客户端给的 mime、文件名、宽高全部当提示，mime 一律按文件头重新嗅探。
"""

from __future__ import annotations

import base64
import binascii
from pathlib import Path

from . import media
from .errors import UserValueError

#: 一条消息最多几张图。再多，图片 token 会压过对话本身。
MAX_IMAGES_PER_MESSAGE = 4

#: 一条消息里所有图片解码后的总字节上限。
MAX_TOTAL_IMAGE_BYTES = 16 * 1024 * 1024

#: 整个请求体（JSON + base64）的上限。base64 会比原始字节大 1/3。
MAX_REQUEST_BYTES = 24 * 1024 * 1024

#: 文件名最多留多少字（只用于显示，不参与拼路径）。
NAME_LIMIT = 80


def _name_of(raw, index: int) -> str:
    """客户端文件名 → 一个可安全显示的名字。"""
    name = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:NAME_LIMIT] or "image-%d" % (index + 1)


def _dim(raw) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 0
    return max(0, min(n, 20000))


def _decode(item: dict, index: int) -> bytes:
    raw = item.get("data")
    if raw is None:
        raw = item.get("base64")
    if not isinstance(raw, str) or not raw.strip():
        raise UserValueError("live.image_decode",
                             "第 %d 张图片没有内容" % (index + 1),
                             index=index + 1)

    # 允许直接贴 data URL：前端 FileReader 给的就是这个形状。
    if raw.lstrip().lower().startswith("data:"):
        _head, sep, tail = raw.partition(",")
        if not sep:
            raise UserValueError("live.image_decode",
                                 "第 %d 张图片的 data URL 不完整" % (index + 1),
                                 index=index + 1)
        raw = tail

    raw = "".join(raw.split())          # 容忍换行与空格
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise UserValueError("live.image_decode",
                             "第 %d 张图片不是合法的 base64" % (index + 1),
                             index=index + 1) from None
    if not data:
        raise UserValueError("live.image_decode",
                             "第 %d 张图片是空的" % (index + 1),
                             index=index + 1)
    return data


def validate_images(items) -> list[dict]:
    """把请求体里的 ``images`` 变成一个**可信**的列表。

    返回的每一项是 ``{data: bytes, mime: str, name: str, w: int, h: int}``。
    任何一项不合格就整条消息失败 —— 不能悄悄丢一张，否则用户会以为
    「明明发了三张，书里只有两张」。``images`` 缺失或为空返回 ``[]``。
    """
    if items is None or items == []:
        return []
    if not isinstance(items, list):
        raise UserValueError("live.bad_images", "images 必须是一个数组")

    if len(items) > MAX_IMAGES_PER_MESSAGE:
        raise UserValueError(
            "live.image_too_many",
            "一条消息最多发 %d 张图片，这次发了 %d 张"
            % (MAX_IMAGES_PER_MESSAGE, len(items)),
            max=MAX_IMAGES_PER_MESSAGE, count=len(items))

    out: list[dict] = []
    total = 0
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise UserValueError("live.bad_images",
                                 "第 %d 张图片的格式不对" % (index + 1),
                                 index=index + 1)
        data = _decode(item, index)
        if len(data) > media.MAX_IMAGE_BYTES:
            raise UserValueError(
                "live.image_too_big",
                "第 %d 张图片太大（%d 字节，上限 %d）"
                % (index + 1, len(data), media.MAX_IMAGE_BYTES),
                index=index + 1, size=len(data), limit=media.MAX_IMAGE_BYTES)
        total += len(data)
        if total > MAX_TOTAL_IMAGE_BYTES:
            raise UserValueError(
                "live.images_too_big",
                "图片总大小超限（%d 字节，上限 %d）"
                % (total, MAX_TOTAL_IMAGE_BYTES),
                size=total, limit=MAX_TOTAL_IMAGE_BYTES)

        # **按文件头**认定类型，客户端说的 mime 不算数。
        mime = media.sniff_image_mime(data)
        if mime not in media.IMAGE_MIMES:
            raise UserValueError(
                "live.image_bad_type",
                "第 %d 张图片不是 PNG / JPEG / GIF / WebP" % (index + 1),
                index=index + 1, mime=str(item.get("mime") or ""))

        out.append({
            "data": data,
            "mime": mime,
            "name": _name_of(item.get("name"), index),
            "w": _dim(item.get("w")),
            "h": _dim(item.get("h")),
        })
    return out


def delete_images(media_root: Path, sid: str, records: list[dict]) -> None:
    """best effort 地删掉一批刚写的图 —— 消息没保存成功时不留孤儿文件。"""
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        path = media.image_path(Path(media_root), sid, str(rec.get("file") or ""))
        if path is None:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def save_images(media_root: Path, sid: str, message_id: str,
                prepared: list[dict]) -> list[dict]:
    """把校验过的图片写进 ``<media_root>/<sid>/``，返回记录列表。

    文件名 = ``<消息id>-<序号>``，和导入侧用 block_id 命名的思路一致：
    同一条消息重复保存会覆盖同一批文件，不会越存越多。

    任何一张写失败：删掉已经写成功的，然后抛 ``live.image_write_failed``。
    **不允许半套** —— 消息要么带着全部图片落盘，要么一张都没有。
    """
    root = Path(media_root) / sid
    written: list[dict] = []
    try:
        for index, item in enumerate(prepared):
            path = media.save_bytes(root, "%s-%d" % (message_id, index + 1),
                                    item["mime"], item["data"])
            written.append({
                "file": path.name,
                "mime": item["mime"],
                "name": item["name"],
                "w": item["w"],
                "h": item["h"],
                "size": len(item["data"]),
            })
    except OSError as exc:
        delete_images(media_root, sid, written)
        raise UserValueError("live.image_write_failed",
                             "图片没能保存：%s" % exc,
                             detail=str(exc)) from None
    return written
