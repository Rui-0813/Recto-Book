"""图片落盘 —— 解析时内嵌的 base64 → 磁盘文件 + 一个 URL。

为什么不直接把 base64 放进 JSON payload
----------------------------------------
一场会话最多 22 张图，实测每张 base64 约 300KB。若原样塞进
``/api/session/<id>`` 的返回值，payload 会从 250KB 涨到 8MB 量级，
而且**每次打开书都要传一遍**。浏览器显示图片本来就要发请求，
不如落盘一次、按需取，还能让浏览器自己解码。

文件名为什么由 block_id 决定
----------------------------
block_id（``<消息uuid>:<块序号>``）就是内容层的稳定 ID。用它做文件名有两个
好处：① 同一张图重复解析时覆盖同一个文件，不会越存越多；② 图片和正文里的
锚点对得上，将来要做「图片批注」不用另造一套 ID。

⚠ block_id 里的冒号在 Windows 上不能做文件名 —— 统一换成下划线。
"""

from __future__ import annotations

import base64
import os
import re
import time
import uuid
from pathlib import Path

from . import store

#: 图片根目录：library/media/<session_id>/<文件名>
MEDIA_ROOT = store.DEFAULT_LIBRARY / "media"

#: 允许存进书库的图片类型。**SVG 不在内**：它能带脚本，浏览器直接打开
#: 就是一个同源页面，而书库里的文件来自不可信的导入包。
IMAGE_MIMES = ("image/png", "image/jpeg", "image/gif", "image/webp")

#: 单张图片的硬上限。前端会先压到 1600px，这里是服务端兜底。
MAX_IMAGE_BYTES = 6 * 1024 * 1024

_EXT = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
}

_SAFE = re.compile(r"[^A-Za-z0-9._-]")

#: sid 只可能是 32 位小写十六进制 —— 它会被拼进路径。
_SID = re.compile(r"^[0-9a-f]{32}$")

#: 落盘文件名：字母数字 + 点横杠下划线，扩展名必须在白名单里。
_NAME = re.compile(r"^[A-Za-z0-9._-]+\.(?:png|jpg|jpeg|gif|webp)$", re.I)


def _safe(name: str) -> str:
    return _SAFE.sub("_", name)


def sniff_image_mime(data: bytes) -> str:
    """按**文件头**判断类型；认不出返回空串。

    为什么不信客户端给的 mime：那只是一个字符串，改一下就能把任意
    字节伪装成 PNG。扩展名同理。字节是唯一可信的。
    """
    head = bytes(data[:16])
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _atomic_write(path: Path, data: bytes) -> None:
    """先写同目录临时文件、再 ``os.replace`` —— 读者永远看不到半张图。

    Windows 上杀毒软件可能短暂锁住刚写的文件，``replace`` 偶尔报
    ``PermissionError``；重试一次比让整条消息失败划算。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.part-%s" % (path.name, uuid.uuid4().hex))
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.replace(tmp, path)
        except PermissionError:
            time.sleep(0.05)
            os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def save_bytes(root: Path, name: str, mime: str, data: bytes) -> Path:
    """把字节写到 ``root/<name>.<ext>``，返回最终路径。

    失败抛 ``OSError`` —— 调用方（live 消息）必须知道"这张图没存下来"，
    不能静默跳过然后记一条指向不存在文件的消息。
    """
    ext = _EXT.get(mime) or "png"
    path = Path(root) / ("%s.%s" % (_safe(name), ext))
    _atomic_write(path, data)
    return path


def _write(root: Path, name: str, mime: str, data_b64: str) -> str:
    """写一张图，返回它的 URL；解码失败返回空串（不拖垮整场会话）。"""
    try:
        data = base64.b64decode(data_b64, validate=False)
        path = save_bytes(root, name, mime, data)
    except (ValueError, OSError):
        return ""
    # URL 里的 session 段就是目录名
    return "/media/%s/%s" % (root.name, path.name)


def image_path(root: Path, sid: str, filename: str) -> Path | None:
    """校验并解析一张图片的路径；不合法返回 ``None``。

    ``/media`` 路由已经做过一次目录穿越检查，这里是**第二道**：
    后面要按 sid + 文件名去读文件（拼提示词），不能只依赖调用方守规矩。
    """
    if not _SID.match(str(sid or "")):
        return None
    name = str(filename or "")
    if not name or Path(name).name != name or not _NAME.match(name):
        return None
    path = (Path(root) / sid / name).resolve()
    try:
        path.relative_to((Path(root) / sid).resolve())
    except ValueError:
        return None
    return path


def image_data_url(root: Path, sid: str, filename: str,
                   mime: str = "") -> str:
    """读一张图，转成 ``data:<mime>;base64,…``；不可用时返回空串。

    ``mime`` 参数只是提示：真正用的是**文件头嗅探**的结果。
    """
    path = image_path(root, sid, filename)
    if path is None or not path.is_file():
        return ""
    try:
        if path.stat().st_size > MAX_IMAGE_BYTES:
            return ""
        data = path.read_bytes()
    except OSError:
        return ""
    kind = sniff_image_mime(data)
    if kind not in IMAGE_MIMES:
        return ""
    return "data:%s;base64,%s" % (kind, base64.b64encode(data).decode("ascii"))


def materialize(session) -> int:
    """把一场会话里所有内嵌图片落盘，并换成 URL。

    返回写了多少张（调试用）。**幂等**：重复调用只是重写同样的文件 ——
    这也保证原始记录里换了图之后，页面不会拿到旧图。
    """
    root = MEDIA_ROOT / session.session_id
    written = 0

    for b in session.blocks:
        if getattr(b, "image_data", ""):
            url = _write(root, _safe(b.block_id), getattr(b, "image_mime", ""),
                         b.image_data)
            if url:
                b.image_url = url
                written += 1
            # **无论成功与否都清空**：失败就退化成"没有图片"，
            # 绝不能把 base64 留在缓存对象里被下次序列化出去。
            b.image_data = ""

        if b.result_images:
            kept: list[dict] = []
            for n, im in enumerate(b.result_images):
                if not isinstance(im, dict):
                    continue
                if im.get("url"):
                    kept.append({"mime": im.get("mime", ""), "url": im["url"]})
                    continue
                data = im.get("data")
                if not data:
                    continue
                url = _write(root, "%s-%d" % (_safe(b.block_id), n),
                             im.get("mime", ""), data)
                if url:
                    kept.append({"mime": im.get("mime", ""), "url": url})
                    written += 1
            b.result_images = kept

    return written
