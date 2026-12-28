"""把对话里的**远程图片**下载到本地，正文改成 ``/media/...``。

为什么必须下载，而不是留着原链接
--------------------------------
书签脚本从豆包页面拿到的是 CDN 地址，形如
``https://p11-flow-imagex-sign.byteimg.com/...&x-signature=...``。
那个签名**会过期**，而且离开登录态的浏览器不一定还能取到。留着链接
意味着这本书在几周之后变成一排空图 —— 比现在更糟。

下载一次、改成本地路径，图片才真正属于用户。

和 ``media.py`` 的分工
----------------------
``media.py`` 处理**已经是本地**的 base64（AI 回答里内嵌的图）；
这里处理**还在网上**的图片。两者都落到 ``library/media/<sid>/``。

安全
----
URL 来自网页内容，不是可信输入。所以：
* 只下 http/https，且拒绝内网地址（SSRF）；
* 单个文件、单个对话都有上限；
* 超时就放弃这一张，正文退回可点的链接 —— 宁缺勿卡。
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

#: 只认这两种写法：``![alt](url)`` 和书签脚本写的 ``[图片](url)``。
#: 普通链接（用户贴的文章地址）**不下载** —— 那不是图片，也不该替他存。
_IMG_RE = re.compile(r"(!?)\[([^\]]*)\]\((https?://[^)\s]+)\)")

#: 单个对话最多下多少张、每张多大、总共多长时间。
#: 数值取「够用但不至于让导入卡住」：豆包一场对话实测 4–22 张。
MAX_IMAGES = 40
MAX_BYTES = 12 * 1024 * 1024
TOTAL_SECONDS = 30.0
PER_TIMEOUT = 8.0

_EXT_BY_TYPE = {
    "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png",
    "image/gif": "gif", "image/webp": "webp", "image/svg+xml": "svg",
    "image/bmp": "bmp",
}


def _public_addr(addr: str) -> bool:
    """一个 IP 字面量是不是公网地址（IPv4-mapped IPv6 先拆回 IPv4）。"""
    try:
        ip = ipaddress.ip_address(str(addr or "").strip("[]"))
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_global


def _resolves_public(host: str, port: int) -> bool:
    """域名解析出来的**每一个**地址都必须是公网。

    只看字面量是不够的：``evil.example`` 可以解析到 127.0.0.1 或
    169.254.169.254（云元数据），把本机/内网当成免费代理。任何一个
    返回地址是内网就整体拒绝 —— 不挑"第一个能用的"。
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    if not infos:
        return False
    return all(_public_addr(info[4][0]) for info in infos)


def _is_public_host(host: str, port: int = 443) -> bool:
    """拒绝 localhost / 内网 / 链路本地 —— 别让一段网页把本机当代理。"""
    if not host:
        return False
    host = host.strip("[]").rstrip(".").lower()
    if host in ("localhost", "localhost.localdomain"):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return _resolves_public(host, port)
    return _public_addr(host)


def _is_public_url(url: str) -> bool:
    """只允许 http/https 的公网 URL（端口写法必须合法）。"""
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        parsed.port                        # 端口非法时这里会抛 ValueError
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if parsed.username or parsed.password:       # 不替别人带凭据
        return False
    return _is_public_host(host)


class _PublicOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """每一次重定向都重新校验目标地址。

    urllib 默认会自动跟随 3xx；只校验初始 URL 的话，公网地址 302 到
    ``http://127.0.0.1:...`` 就绕过了第一道检查。这里逐跳校验。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_public_url(target):
            raise urllib.error.URLError("redirect to a non-public address blocked")
        return super().redirect_request(req, fp, code, msg, headers, target)


_OPENER = urllib.request.build_opener(_PublicOnlyRedirect())


def _ext_for(content_type: str, url: str) -> str:
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype in _EXT_BY_TYPE:
        return _EXT_BY_TYPE[ctype]
    path = urllib.parse.urlparse(url).path.lower()
    for ext in ("png", "jpg", "jpeg", "gif", "webp", "bmp", "svg"):
        if path.endswith("." + ext):
            return "jpg" if ext == "jpeg" else ext
    return "png"


def _fetch(url: str, timeout: float) -> tuple[bytes, str] | None:
    if not _is_public_url(url):
        return None
    req = urllib.request.Request(url, headers={
        # 没有 UA 时字节的 CDN 可能回 403；这不伪装成浏览器，只是自报家门。
        "User-Agent": "Recto/0.2 (image import)",
        "Accept": "image/*",
    })
    try:
        # 用带逐跳校验的 opener，而不是全局 urlopen：后者会静默跟随
        # 一个公网 → 内网的重定向。
        with _OPENER.open(req, timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if ctype and not ctype.lower().startswith("image/"):
                return None
            data = resp.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                return None
            return data, ctype
    except (urllib.error.URLError, OSError, ValueError):
        return None


def localize(texts: list[str], *, media_root: Path, subdir: str,
             deadline: float | None = None) -> tuple[list[str], int]:
    """下载正文里的图片，返回 ``(新正文, 下载成功数)``。

    ``media_root/<subdir>/`` 是落盘位置；``subdir`` 传 sid，和这本书同生共死。
    同一张图（URL 相同）只下一次；同一对话里出现多次时复用同一个文件。
    """
    start = time.monotonic()
    budget = deadline or TOTAL_SECONDS
    target_dir = Path(media_root) / subdir
    cache: dict[str, str] = {}
    done = 0

    def swap(match: re.Match) -> str:
        nonlocal done
        bang, alt, url = match.group(1), match.group(2), match.group(3)
        # 只处理「图片」这一类：![...](url) 或 [图片](url)
        if not bang and alt not in ("图片", "image", "Image", "IMG", ""):
            return match.group(0)
        if url in cache:
            return f"![{alt or '图片'}]({cache[url]})"
        if done >= MAX_IMAGES or time.monotonic() - start > budget:
            return match.group(0)
        got = _fetch(url, PER_TIMEOUT)
        if not got:
            return match.group(0)
        data, ctype = got
        ext = _ext_for(ctype, url)
        name = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16] + "." + ext
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            (target_dir / name).write_bytes(data)
        except OSError:
            return match.group(0)
        rel = f"/media/{subdir}/{name}"
        cache[url] = rel
        done += 1
        return f"![{alt or '图片'}]({rel})"

    return [(_IMG_RE.sub(swap, t) if _IMG_RE.search(t) else t) for t in texts], done
