"""检查 Recto 有没有新版本（只在用户点「检查更新」时联网）。

为什么不自动检查
----------------
隐私政策写的是「用户不点就不联网」：Recto 只在明确动作时访问外网
（问 AI、更新价目、检查更新）。所以启动流程里不挂任何检查钩子。

版本信息来源
------------
公开站点上的 ``version.json``（和隐私政策 / 购买页同一个 Netlify 站点，
源文件 ``docs/store-site/version.json``）::

    {"version": "0.3.11", "url": "https://apps.microsoft.com/detail/..."}

``url`` 可选：有新版本时「更新」按钮要打开的地址，默认是 Microsoft
Store 页面。文件格式不对、连不上都只影响这一次检查，不缓存任何状态。
"""

from __future__ import annotations

import json
import os
import re
import socket
import urllib.error
import urllib.request

from . import __version__

#: 版本清单的地址。改了要同步隐私政策里「检查更新时联网」的说明。
#: ``ACB_UPDATE_URL`` 只给测试/排障用（和 ACB_PORT / ACB_HOME 一样）。
VERSION_URL = (os.environ.get("ACB_UPDATE_URL")
               or "https://recto-privacy.netlify.app/version.json")

#: 没在清单里指定下载地址时，指向 Microsoft Store 产品页。
STORE_URL = "https://apps.microsoft.com/detail/9P1F472V522J"

#: 单次请求超时（秒）。只是一个小 JSON，不需要久等。
TIMEOUT = 6.0

#: 下载上限：正常不到 1 KB，挡住异常大包。
MAX_BYTES = 64 * 1024

_VERSION_RE = re.compile(r"^[vV]?(\d+(?:\.\d+){0,3})$")


def parse_version(text) -> tuple[int, ...] | None:
    """``"v0.3.10"`` → ``(0, 3, 10)``；不是合法版本号返回 None。

    必须按数字比较：字符串比较会把 ``0.3.10`` 排在 ``0.3.9`` 前面。
    """
    m = _VERSION_RE.match(str(text or "").strip())
    if not m:
        return None
    return tuple(int(part) for part in m.group(1).split("."))


def is_newer(latest, current) -> bool:
    """latest 是否比 current 新。版本号不是数字点的（如 dated 串）判 False。"""
    a = parse_version(latest)
    b = parse_version(current)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    a += (0,) * (n - len(a))
    b += (0,) * (n - len(b))
    return a > b


def _download(url: str, timeout: float) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "ai-chat-book/update-check (+local)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as res:
        raw = res.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("version file is too large")
    return raw


def _safe_url(value) -> str:
    """清单里的下载地址只收 http(s)；坏的/缺的退回商店页。"""
    url = str(value or "").strip()
    if url.startswith(("https://", "http://")):
        return url
    return STORE_URL


def error_payload(exc: BaseException) -> tuple[str, dict]:
    """检查失败的异常 → ``(错误码, 参数)``，前端按错误码说清是哪种失败。

    区分开「连不上 / 超时 / 服务器文件不存在 / 内容不对」—— 它们对用户
    意味着完全不同的下一步（查网络 / 稍后再试 / 反馈问题）。
    """
    if isinstance(exc, urllib.error.HTTPError):
        status = int(getattr(exc, "code", 0) or 0)
        if status in (403, 404):
            # 清单还没发布 / 被站点挡住，不是用户网络问题。
            return "updates.not_found", {"status": status}
        return "updates.http_error", {"status": status}
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "updates.timeout", {}
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "updates.timeout", {}
        return "updates.network", {"detail": str(reason or exc)}
    if isinstance(exc, ValueError):
        # json.JSONDecodeError / UnicodeDecodeError 都在这里。
        return "updates.bad_response", {"detail": str(exc) or "invalid data"}
    if isinstance(exc, OSError):
        return "updates.network", {"detail": str(exc)}
    return "updates.check_failed", {"detail": str(exc)}


def check(current: str | None = None, url: str | None = None,
          timeout: float = TIMEOUT) -> dict:
    """联网取最新版本号并和当前版本比较。

    网络错误 / 文件格式不对都抛异常，由 ``api.check_update`` 变成
    ``{ok: false, code}``。成功返回::

        {"current": "0.3.10", "latest": "0.3.11",
         "has_update": true, "url": "https://..."}
    """
    cur = str(current or __version__)
    raw = _download(url or VERSION_URL, timeout)
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("version file is not a JSON object")
    latest = payload.get("version")
    if parse_version(latest) is None:
        raise ValueError("version file has no valid version")
    latest = str(latest).strip().lstrip("vV")
    return {
        "current": cur,
        "latest": latest,
        "has_update": is_newer(latest, cur),
        "url": _safe_url(payload.get("url")),
    }
