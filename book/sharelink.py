"""从 ChatGPT 公开分享链接（``chatgpt.com/share/…``）导入对话。

为什么值得单独做一条导入路
--------------------------
ChatGPT 官方导出要先在设置里申请，等上一两天，而且有些图片根本不在包里；
公开分享链接一秒钟就能生成，页面里直接嵌着整段对话的结构化数据。
对「只读快照式导入」来说，分享链接比导出包快得多，也更容易拿到。

分享页面里的数据在哪
--------------------
ChatGPT 分享页由 React Router 服务端渲染，对话数据通过 turbo-stream
流写进 ``<script>`` 里的 ``streamController.enqueue("…")`` 调用。
老页面则是 ``<script id="__NEXT_DATA__">``。两种格式都认。

拿到的是 ``{title, conversation_id, mapping, current_node, …}`` ——
和官方导出的单段对话**几乎同形**，所以这里只负责「下载 + 解码 + 还原
成导出形状」，后面的过滤、分书、判重、续聊更新全部复用 ``importer``。

图片
----
分享页里的图片指针可能是 ``https://…``（可直接下载），也可能是
``file-service://…``（要靠 ``metadata.attachments`` 里的下载地址对应）。
这里把可下载的指针保留下来，导入时下载成 ``/media/...``；下不下来的
留给原有缺图占位，不拖垮整次导入。
"""

from __future__ import annotations

import json
import http.client
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import importer, media, remoteimg
from .errors import UserValueError

#: 只认 ChatGPT 自己的域名。其它站点、内网地址一律拒绝。
_ALLOWED_HOSTS = frozenset({"chatgpt.com", "www.chatgpt.com",
                            "chat.openai.com"})

#: ``/share/<id>`` 或 ``/share/e/<id>``；``/s/t_…`` 是单条回答切片，不收。
_SHARE_PATH_RE = re.compile(r"^/share/(?:e/)?([0-9a-fA-F-]{8,64})/?$")

#: 分享页 HTML 的读取上限。真实页面一般在几百 KB 到 2 MB。
MAX_HTML_BYTES = 12 * 1024 * 1024
#: 未登录可读的分享 JSON 上限（长对话的 mapping 可能几 MB）。
MAX_SHARE_JSON_BYTES = 64 * 1024 * 1024
FETCH_TIMEOUT = 30.0

#: 单个分享导入的图片预算，与书签导入同一套量级。
MAX_IMAGES = 40
IMAGE_TOTAL_BYTES = importer.MAX_IMPORT_IMAGE_TOTAL
#: 用户确认「继续导入」后：不设时间/张数上限，只留一个防止磁盘被写爆的
#: 总大小上限（正常大相册几十 MB，512MB 足够兜底）。
UNLIMITED_IMAGE_TOTAL_BYTES = 512 * 1024 * 1024
IMAGE_TIMEOUT = 8.0
IMAGE_BUDGET_SECONDS = 30.0

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")

_HTTP_RE = re.compile(r"^https?://", re.I)
_IMG_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

#: turbo-stream 的特殊值（React Router 的 wire 协议）。
_HOLE = -1
_NAN = -2
_NEG_INF = -3
_NEG_ZERO = -4
_NULL_VALUE = -5
_POS_INF = -6
_UNDEFINED = -7


# ── URL 校验 ──────────────────────────────────────────────────────────


def parse_share_url(text: str) -> tuple[str, str]:
    """返回 ``(规范化的分享地址, share_id)``；不像分享链接就报错。

    接受不带 ``https://`` 的粘贴、带 ``?utm=…`` 的链接、老域名
    ``chat.openai.com``。私有对话链接 ``/c/…`` 单独报错 —— 那需要登录，
    本来也抓不到，提示要明确。
    """
    raw = str(text or "").strip()
    if not raw:
        raise UserValueError("import.share_bad_url",
                             "请粘贴 ChatGPT 的分享链接。")
    if len(raw) > 2048:
        raise UserValueError("import.share_bad_url",
                             "这个链接太长了，不像分享链接。")
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urllib.parse.urlsplit(raw)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        raise UserValueError("import.share_bad_url",
                             "这个链接的格式不对。") from None
    if (parts.scheme.lower() not in ("http", "https")
            or parts.username or parts.password
            or port not in (None, 80, 443)
            or host not in _ALLOWED_HOSTS):
        raise UserValueError("import.share_bad_url",
                             "这不是 ChatGPT 的分享链接。")
    path = parts.path or "/"
    if path.startswith("/c/"):
        raise UserValueError(
            "import.share_private",
            "这是私有对话链接，请用「分享」生成的公开链接（/share/…）。")
    match = _SHARE_PATH_RE.match(path)
    if not match or not re.search(r"[0-9a-f]{8}", match.group(1), re.I):
        raise UserValueError(
            "import.share_bad_url",
            "这不是 ChatGPT 的分享链接（应为 chatgpt.com/share/…）。")
    share_id = match.group(1).lower()
    canonical = "https://chatgpt.com" + path.rstrip("/")
    return canonical, share_id


# ── 下载分享页 ────────────────────────────────────────────────────────


class _ShareRedirect(urllib.request.HTTPRedirectHandler):
    """只允许在 ChatGPT 域名之间跳转（http → https、旧域名 → 新域名）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlsplit(target)
        host = (parsed.hostname or "").lower()
        if (parsed.scheme.lower() != "https" or host not in _ALLOWED_HOSTS
                or parsed.username or parsed.password
                or parsed.port not in (None, 443)):
            raise urllib.error.URLError("redirect to a disallowed host")
        return super().redirect_request(req, fp, code, msg, headers, target)


_OPENER = urllib.request.build_opener(_ShareRedirect())


def fetch_share_json(share_id: str) -> dict | None:
    """尝试未登录可读的分享接口，直接拿原始对话 JSON（含 mapping）。

    ``chatgpt.com/backend-anon/share/<id>`` 和 ``backend-api`` 两个前缀
    都实测可匿名访问，返回的就是官方导出里单段对话的形状（title /
    conversation_id / mapping / current_node / linear_conversation）——
    比解析 HTML 更完整（富组件、图片指针、分支都在）。接口是未文档化的，
    任何失败都返回 ``None``，让调用方回退到 HTML 解析。
    """
    sid = urllib.parse.quote(str(share_id or ""), safe="")
    for prefix in ("backend-anon", "backend-api"):
        url = f"https://chatgpt.com/{prefix}/share/{sid}"
        req = urllib.request.Request(url, headers={
            "User-Agent": _UA,
            "Accept": "application/json",
            "Referer": f"https://chatgpt.com/share/{sid}",
        })
        try:
            with _OPENER.open(req, timeout=FETCH_TIMEOUT) as resp:
                declared = resp.headers.get("Content-Length") or ""
                try:
                    if int(declared) > MAX_SHARE_JSON_BYTES:
                        continue
                except ValueError:
                    pass
                raw = resp.read(MAX_SHARE_JSON_BYTES + 1)
                if len(raw) > MAX_SHARE_JSON_BYTES:
                    continue
                obj = json.loads(raw.decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError,
                UnicodeDecodeError, http.client.HTTPException):
            continue
        if isinstance(obj, dict) and (
                isinstance(obj.get("mapping"), dict)
                or isinstance(obj.get("linear_conversation"), list)):
            return obj
    return None


def fetch_html(url: str) -> str:
    """下载分享页 HTML。错误全部翻成带错误码的 UserValueError。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://chatgpt.com/",
    })
    try:
        with _OPENER.open(req, timeout=FETCH_TIMEOUT) as resp:
            final_host = (urllib.parse.urlsplit(resp.geturl()).hostname or "").lower()
            if final_host not in _ALLOWED_HOSTS:
                raise UserValueError("import.share_bad_url",
                                     "分享链接被重定向到了其它网站。")
            declared = resp.headers.get("Content-Length") or ""
            try:
                if int(declared) > MAX_HTML_BYTES:
                    raise UserValueError("import.share_too_big",
                                         "分享页面太大了，无法导入。")
            except ValueError:
                pass
            raw = resp.read(MAX_HTML_BYTES + 1)
            if len(raw) > MAX_HTML_BYTES:
                raise UserValueError("import.share_too_big",
                                     "分享页面太大了，无法导入。")
            return raw.decode("utf-8", "replace")
    except UserValueError:
        raise
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            exc.read(1024)
        except Exception:                       # noqa: BLE001
            pass
        if status in (404, 410):
            raise UserValueError(
                "import.share_not_found",
                "这个分享链接不存在，或者分享已被取消。") from None
        if status in (401, 403):
            raise UserValueError(
                "import.share_blocked",
                f"ChatGPT 拒绝了这次访问（HTTP {status}），可能被风控拦截了。",
                status=status) from None
        raise UserValueError(
            "import.share_http_error",
            f"ChatGPT 返回了错误（HTTP {status}）。", status=status) from None
    except (socket.timeout, TimeoutError):
        raise UserValueError("import.share_timeout",
                             "连接 ChatGPT 超时，请检查网络后再试。") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise UserValueError("import.share_timeout",
                                 "连接 ChatGPT 超时，请检查网络后再试。") from None
        raise UserValueError(
            "import.share_network",
            "连不上 ChatGPT，请检查网络（部分地区无法直接访问）。") from None
    except http.client.HTTPException:
        raise UserValueError(
            "import.share_network",
            "连不上 ChatGPT，请检查网络（部分地区无法直接访问）。") from None
    except OSError:
        raise UserValueError(
            "import.share_network",
            "连不上 ChatGPT，请检查网络（部分地区无法直接访问）。") from None


# ── turbo-stream 解码 ─────────────────────────────────────────────────


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _special_value(index: int):
    if index == _NEG_ZERO:
        return 0
    if index == _POS_INF:
        return float("inf")
    if index == _NEG_INF:
        return float("-inf")
    if index == _NAN:
        return float("nan")
    return None


def _scalar_key(value):
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "1" if value else ""
    if isinstance(value, (int, float)) and value == value and \
            value not in (float("inf"), float("-inf")):
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)
    return None


class _TurboStream:
    """React Router 单次请求流的解码器（turbo-stream 协议的 JSON 子集）。

    格式：第一行是扁平数组 ``values``，后面是若干 ``P<id>:<json>`` 延迟行。
    对象/数组里存的是**数组下标**，``{"_3": ...}`` 表示键名在
    ``values[3]``。负整数是特殊值（null / undefined / NaN 等）。
    与 ``ai-chat-share-export`` 的解码器保持同一套语义。
    """

    def __init__(self) -> None:
        self.values: list = []
        self.hydrated: dict[int, object] = {}
        self.in_progress: set[int] = set()
        self.promises: dict[int, int] = {}

    def decode(self, stream: str):
        root_found = False
        for raw_line in stream.split("\n"):
            line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
            if line == "":
                continue
            if not root_found:
                parsed = json.loads(line)
                if not isinstance(parsed, list) or not parsed:
                    raise ValueError("turbo-stream root is not a JSON array")
                self.values = parsed
                root_found = True
                continue
            m = re.match(r"^([PE])(\d+):(.*)$", line, re.S)
            if not m:
                continue
            try:
                payload = json.loads(m.group(3) or "")
            except ValueError:
                continue
            pid = int(m.group(2))
            if _is_int(payload):
                self.promises[pid] = payload
            elif isinstance(payload, list) and payload:
                start = len(self.values)
                self.values.extend(payload)
                self.promises[pid] = start
        if not root_found:
            raise ValueError("turbo-stream is empty")
        return self.hydrate(0)

    def hydrate(self, index):
        if not _is_int(index):
            return None
        if index < 0:
            return _special_value(index)
        if index >= len(self.values):
            return None
        if index in self.hydrated:
            return self.hydrated[index]
        if index in self.in_progress:
            return None
        raw = self.values[index]
        self.in_progress.add(index)
        try:
            if isinstance(raw, list):
                result = self._hydrate_array(raw)
            elif isinstance(raw, dict):
                result = [] if not raw else self._hydrate_object(raw)
            else:
                result = raw
        finally:
            self.in_progress.discard(index)
        self.hydrated[index] = result
        return result

    def _hydrate_object(self, raw):
        if isinstance(raw, list):
            entries = [(str(i), v) for i, v in enumerate(raw)]
        else:
            entries = list(raw.items())
        out = {}
        for key, value_index in entries:
            real_key = key
            ref = re.fullmatch(r"_(\d+)", str(key))
            if ref:
                idx = int(ref.group(1))
                if 0 <= idx < len(self.values):
                    text = _scalar_key(self.values[idx])
                    if text is not None:
                        real_key = text
            if _is_int(value_index):
                out[real_key] = self.hydrate(value_index)
            else:
                out[real_key] = value_index
        return out

    def _hydrate_array(self, raw):
        if not raw:
            return []
        if isinstance(raw[0], str):
            return self._hydrate_typed(raw)
        return [None if item == _HOLE else self.hydrate(item)
                for item in raw]

    def _hydrate_typed(self, raw):
        kind = raw[0]
        if kind in ("D", "B", "U", "Y"):
            return raw[1] if len(raw) > 1 else None
        if kind == "R":
            if len(raw) > 1:
                return f"/{raw[1]}/{raw[2] if len(raw) > 2 else ''}"
            return None
        if kind == "E":
            return {"message": raw[1] if len(raw) > 1 else ""}
        if kind == "M":
            out = {}
            i = 1
            while i + 1 < len(raw):
                key = self.hydrate(raw[i])
                text = _scalar_key(key)
                out[text if text is not None else str(i)] = self.hydrate(raw[i + 1])
                i += 2
            return out
        if kind == "S":
            return [self.hydrate(item) for item in raw[1:]]
        if kind == "N":
            inner = raw[1] if len(raw) > 1 else None
            if isinstance(inner, (list, dict)):
                return self._hydrate_object(inner)
            return self.hydrate(inner) if _is_int(inner) else []
        if kind == "P":
            pid = raw[1] if len(raw) > 1 else None
            if _is_int(pid) and pid in self.promises:
                return self.hydrate(self.promises[pid])
            return None
        if kind == "Z":
            if len(raw) > 1:
                return self.hydrate(raw[1])
            return None
        return None


def _decode_turbo_stream(stream: str):
    return _TurboStream().decode(stream)


def _decode_loader(loader: list):
    """老式「一个扁平 JSON 数组」载荷的解码器（chatgpt-share-parser 同款）。"""
    cache: dict[int, object] = {}

    def decode_key(raw_key: str) -> str:
        ref = re.fullmatch(r"_(\d+)", raw_key)
        if ref:
            idx = int(ref.group(1))
            if 0 <= idx < len(loader) and isinstance(loader[idx], str):
                return loader[idx]
        return raw_key

    def resolve(value):
        if _is_int(value):
            if value in cache:
                return cache[value]
            if value < 0 or value >= len(loader):
                return value
            cache[value] = None
            resolved = resolve(loader[value])
            cache[value] = resolved
            return resolved
        if isinstance(value, list):
            return [resolve(item) for item in value]
        if isinstance(value, dict):
            return {decode_key(k): resolve(v) for k, v in value.items()}
        return value

    decoded = {}
    index = 1
    while index < len(loader) - 1:
        key = loader[index]
        if isinstance(key, str) and key not in decoded:
            decoded[key] = resolve(loader[index + 1])
        index += 2
    return decoded


# ── 从 HTML 里取出 serverResponse ─────────────────────────────────────


def _scan_js_string(text: str, start: int):
    """从 ``start`` 位置的引号开始扫描一个 JS 字符串字面量。

    返回 ``(解码后的字符串, 结束引号之后的下标)``；扫不完整返回 ``None``。
    """
    quote = text[start] if 0 <= start < len(text) else ""
    if quote not in ("'", '"', "`"):
        return None
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == quote:
            literal = text[start:i + 1]
            if quote == '"':
                try:
                    value = json.loads(literal)
                    if isinstance(value, str):
                        return value, i + 1
                except ValueError:
                    pass
            inner = literal[1:-1]
            if quote == "'":
                inner = inner.replace("\\'", "'")
            try:
                value = json.loads('"' + inner.replace('"', '\\"') + '"')
                return value, i + 1
            except ValueError:
                return inner, i + 1
        i += 1
    return None


def _find_call_argument(text: str, start: int):
    """从 ``start`` 起截到与当前未闭合 ``(`` 配对的 ``)`` 之前的内容。"""
    quote = ""
    escaped = False
    depth = 1
    i = start
    while i < len(text):
        ch = text[i]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
        else:
            if ch in "\"'`":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return text[start:i].strip(), i + 1
        i += 1
    return None


def _extract_stream_chunks(html: str) -> tuple[str, list]:
    """取出所有 ``streamController.enqueue(…)`` 的内容。

    返回 ``(拼接后的流字符串, 逐个参数的原样列表)``。真实页面把流切成
    多个 enqueue 调用；个别旧页面直接把 JSON 数组塞进 enqueue。
    """
    needle = "streamController.enqueue("
    chunks: list[str] = []
    literals: list = []
    pos = 0
    while True:
        hit = html.find(needle, pos)
        if hit < 0:
            break
        j = hit + len(needle)
        pos = j
        while j < len(html) and html[j].isspace():
            j += 1
        if j >= len(html):
            break
        if html[j] in "\"'`":
            got = _scan_js_string(html, j)
            if got:
                value, end = got
                chunks.append(value)
                literals.append(value)
                pos = end
        else:
            got = _find_call_argument(html, j)
            if not got:
                break
            expr, end = got
            pos = end
            text = expr.strip()
            while text.startswith("(") and text.endswith(")"):
                text = text[1:-1].strip()
            if text[:1] in ("[", '"'):
                try:
                    literals.append(json.loads(text))
                except ValueError:
                    pass
    return "".join(chunks), literals


def _find_server_response(obj, depth: int = 0, seen: set | None = None):
    if depth > 12:
        return None
    if isinstance(obj, list):
        for item in obj:
            found = _find_server_response(item, depth + 1, seen)
            if found:
                return found
        return None
    if not isinstance(obj, dict):
        return None
    if seen is None:
        seen = set()
    if id(obj) in seen:
        return None
    seen.add(id(obj))
    sr = obj.get("serverResponse")
    if isinstance(sr, dict) and "type" in sr:
        return sr
    if isinstance(obj.get("mapping"), dict) and "title" in obj:
        return {"type": "data", "data": obj}
    for value in obj.values():
        found = _find_server_response(value, depth + 1, seen)
        if found:
            return found
    return None


def _json_script(html: str, script_id: str):
    """取 ``<script id="…" type="application/json">`` 里解析好的 JSON。"""
    match = re.search(
        r"""<script[^>]*\bid\s*=\s*["']"""
        + re.escape(script_id)
        + r"""["'][^>]*>(.*?)</script>""",
        html, re.S | re.I)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except ValueError:
        return None


def _octane_assistant_text(source, fallback_content) -> str:
    """Octane 助手消息的正文：``source.markdown`` → ``dil.fallbackMarkdown`` → ``content``。

    带搜索/交互组件（DIL）的回答 ``source.markdown`` 可能是**空串**，
    真正的可读正文在 ``source.dil.fallbackMarkdown`` 或顶层 ``content``。
    只认 ``source.markdown`` 会把整条回答吞掉（2026-12-28 用户实测踩到）。
    """
    src = source if isinstance(source, dict) else {}
    markdown = src.get("markdown")
    if isinstance(markdown, str) and markdown.strip():
        return markdown
    dil = src.get("dil")
    if isinstance(dil, dict):
        fallback = dil.get("fallbackMarkdown")
        if isinstance(fallback, str) and fallback.strip():
            return fallback
    content = fallback_content
    if isinstance(content, str) and content.strip():
        return content
    return ""


def _octane_export(html: str, share_id: str) -> dict | None:
    """新版「Octane」分享页（lightweight-web）→ 导出数据形状。

    真实页面里对话在前台 HTML 的两个 JSON script 中：

    * ``__WEB_MOBILE_DATA__`` → ``conversation.messages``
      每条 ``{id, role, content, source: {markdown}, publicGeneratedImages}``
    * ``octane-conversation-transcript`` → ``rows[].frame`` / ``rows[].source``
      （前者缺失时的兜底）

    生成图只有 ``fileId``，要经
    ``/backend-anon/share/<shareId>/file/<fileId>`` 换一次性下载地址；
    这里先写成普通的 ``asset:`` token，下载交给 ``_fetch_image``。
    """
    web = _json_script(html, "__WEB_MOBILE_DATA__")
    rows: list[dict] = []
    title = ""
    conv_id = ""
    if isinstance(web, dict):
        conv = web.get("conversation")
        if not isinstance(conv, dict):
            conv = web.get("conversationState")
        if isinstance(conv, dict) and isinstance(conv.get("messages"), list):
            title = str(conv.get("title") or "")
            shared = conv.get("sharedSource")
            if isinstance(shared, dict):
                conv_id = str(shared.get("id") or "")
            for msg in conv["messages"]:
                if not isinstance(msg, dict):
                    continue
                role = str(msg.get("role") or "").lower()
                source = msg.get("source")
                text = ""
                if role == "assistant":
                    text = _octane_assistant_text(source, msg.get("content"))
                else:
                    text = str(msg.get("content") or "")
                rows.append({
                    "id": str(msg.get("id") or ""),
                    "role": role,
                    "text": text,
                    "images": msg.get("publicGeneratedImages"),
                })
    if not rows:
        tr = _json_script(html, "octane-conversation-transcript")
        if isinstance(tr, dict) and isinstance(tr.get("rows"), list):
            for row in tr["rows"]:
                if not isinstance(row, dict):
                    continue
                frame = row.get("frame") if isinstance(row.get("frame"), dict) else {}
                source = row.get("source") if isinstance(row.get("source"), dict) else {}
                role = str(frame.get("role") or "").lower()
                text = (_octane_assistant_text(source, frame.get("text"))
                        if role == "assistant"
                        else str(frame.get("text") or ""))
                rows.append({
                    "id": str(row.get("key") or frame.get("id") or ""),
                    "role": role,
                    "text": text,
                    "images": frame.get("publicGeneratedImages"),
                })

    if not rows:
        return None
    if not title:
        frame = _json_script(html, "__OCTANE_APPLICATION_FRAME__")
        if isinstance(frame, dict):
            surface = frame.get("conversationSurface")
            if isinstance(surface, dict):
                title = str(surface.get("label") or surface.get("shareTitle") or "")
    if not conv_id:
        conv_id = f"share-{share_id}"

    root_id = "__share_root__"
    mapping: dict = {
        root_id: {"id": root_id, "parent": None, "children": [],
                  "message": None},
    }
    parent = root_id
    last = ""
    for index, row in enumerate(rows):
        role = {"user": "user", "assistant": "assistant"}.get(row["role"])
        text = (row["text"] or "").strip()
        tokens = []
        images = row.get("images")
        if isinstance(images, list):
            for item in images:
                if not isinstance(item, dict):
                    continue
                file = item.get("file") if isinstance(item.get("file"), dict) else {}
                file_id = str(file.get("fileId") or "")
                share_ref = str(file.get("publicShareId") or conv_id)
                if not file_id:
                    continue
                url = ("https://chatgpt.com/backend-anon/share/"
                       + urllib.parse.quote(share_ref, safe="")
                       + "/file/"
                       + urllib.parse.quote(file_id, safe=""))
                tokens.append(_asset_token(url))
        if tokens:
            text = "\n\n".join(x for x in [text, *tokens] if x)
        if role not in ("user", "assistant") or not text:
            continue
        node_id = row["id"] or f"{root_id}-m{index}"
        mapping[node_id] = {
            "id": node_id,
            "parent": parent,
            "children": [],
            "message": {
                "id": node_id,
                "author": {"role": role},
                "content": {"content_type": "text", "parts": [text]},
                "metadata": {},
                "recipient": "all",
            },
        }
        mapping[parent].setdefault("children", []).append(node_id)
        parent = node_id
        last = node_id
    if not last:
        return None
    return {
        "title": title,
        "conversation_id": conv_id,
        "mapping": mapping,
        "current_node": last,
    }


def locate_server_response(html: str):
    """三种载荷按新到旧依次尝试，返回 ``serverResponse`` 字典或 ``None``。"""
    stream, literals = _extract_stream_chunks(html)
    if stream.strip():
        try:
            root = _decode_turbo_stream(stream)
        except (ValueError, TypeError):
            root = None
        if isinstance(root, dict):
            loader_data = root.get("loaderData")
            if isinstance(loader_data, dict):
                for route in loader_data.values():
                    if isinstance(route, dict):
                        sr = route.get("serverResponse")
                        if isinstance(sr, dict):
                            return sr
            found = _find_server_response(root)
            if found:
                return found

    # 老式扁平 loader 数组。
    for literal in literals:
        loader = None
        if isinstance(literal, list):
            loader = literal
        elif isinstance(literal, str):
            text = literal.strip()
            if text.startswith("["):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, list):
                        loader = parsed
                except ValueError:
                    pass
        if not loader:
            continue
        try:
            decoded = _decode_loader(loader)
        except (ValueError, TypeError, RecursionError):
            continue
        found = _find_server_response(decoded)
        if found:
            return found

    # 更老的 ``__NEXT_DATA__``。
    match = re.search(
        r"""<script[^>]*\bid\s*=\s*["']__NEXT_DATA__["'][^>]*>(.*?)</script>""",
        html, re.S | re.I)
    if match:
        try:
            payload = json.loads(match.group(1))
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            props = payload.get("props")
            page = props.get("pageProps") if isinstance(props, dict) else None
            sr = page.get("serverResponse") if isinstance(page, dict) else None
            if isinstance(sr, dict):
                return sr
    return None


# ── 还原成「导出文件里的一段对话」 ─────────────────────────────────────


def _asset_token(url: str) -> str:
    return f"![图片](asset:{url})"


#: ``<AsyncImage>`` / ``<AsyncImageGroup>`` 在正文里的标签。
_GENUI_TAG_RE = re.compile(r"<AsyncImage(?:Group)?\b[^>]*?/?>", re.S | re.I)
#: 渲染时 src="asset:url" 会被 importer 换成 /media 路径（或删掉）。
_GENUI_ASSET_SRC_RE = re.compile(r'src="asset:([^"\s]+)"')


def _attr_text(value: str) -> str:
    """安全地塞进双引号 HTML 属性（GenUI 的参数解析不接受换行）。"""
    return (str(value or "").replace('"', "'").replace("<", " ")
            .replace(">", " ").replace("\n", " ").replace("\r", " ").strip())


def _genui_image_url(img) -> str:
    if not isinstance(img, dict):
        return ""
    for key in ("thumbnail_url", "content_url", "original_content_url"):
        url = img.get(key)
        if isinstance(url, str) and _HTTP_RE.match(url):
            return url
    return ""


def _inject_tag_attr(tag: str, attr: str) -> str:
    if tag.endswith("/>"):
        return tag[:-2].rstrip() + " " + attr + "/>"
    return tag[:-1].rstrip() + " " + attr + ">"


def _genui_replacement(entry: dict, images: list, original_tag: str) -> str:
    """把一条 ``genui_components`` 的解析结果写回标签。

    单图：保留原 ``<AsyncImage …/>`` 的属性，只加 ``src="asset:…"``。
    组图（AsyncImageGroup）：原标签是自闭合的，React 侧本来是"组件自己去
    拉图"；这里换成带子 ``<AsyncImage>`` 的成对标签，让 Recto 的 GenUI
    按网格渲染出 7 张图。
    """
    found: list[tuple[str, str]] = []
    for img in images:
        url = _genui_image_url(img)
        if url:
            title = str(img.get("title") or img.get("image_search_query")
                        or "") if isinstance(img, dict) else ""
            found.append((url, title))
    if not found:
        return original_tag
    if entry.get("type") == "async_image_group" or len(found) > 1:
        attrs = entry.get("genui_attributes")
        attrs = attrs if isinstance(attrs, dict) else {}
        aspect = str(attrs.get("aspectRatio") or "")
        children = []
        for url, title in found:
            bits = []
            if title:
                bits.append(f'query="{_attr_text(title)}"')
            if aspect:
                bits.append(f'aspectRatio="{_attr_text(aspect)}"')
            bits.append(f'src="asset:{url}"')
            children.append("<AsyncImage " + " ".join(bits) + "/>")
        attr = f' aspectRatio="{_attr_text(aspect)}"' if aspect else ""
        return ("<AsyncImageGroup" + attr + ">"
                + "".join(children) + "</AsyncImageGroup>")
    url, _title = found[0]
    return _inject_tag_attr(original_tag, f'src="asset:{url}"')


def _apply_genui_images(msg: dict) -> dict:
    """用 ``metadata.genui_components`` 把 ``<AsyncImage>`` 填上真实图片。

    ChatGPT 的搜图插图 / 生成图在正文字段里只有
    ``<AsyncImage query="…"/>``；实际图片在消息 metadata 的
    ``genui_components[].component_resolution_id`` 对应的
    ``model_dil_v2.appData.opGenui.componentResults`` 里
    （``state.images[].thumbnail_url / content_url``）。
    不补的话书里只有占位框。
    """
    metadata = msg.get("metadata")
    if not isinstance(metadata, dict):
        return msg
    comps = metadata.get("genui_components")
    if not isinstance(comps, list) or not comps:
        return msg
    dil = metadata.get("model_dil_v2")
    app = dil.get("appData") if isinstance(dil, dict) else None
    genui = app.get("opGenui") if isinstance(app, dict) else None
    results = genui.get("componentResults") if isinstance(genui, dict) else None
    if not isinstance(results, dict):
        return msg
    entries: list[tuple[dict, list]] = []
    for comp in comps:
        if not isinstance(comp, dict):
            continue
        if comp.get("type") not in ("async_image", "async_image_group"):
            continue
        rid = str(comp.get("component_resolution_id") or "")
        res = results.get(rid)
        state = res.get("state") if isinstance(res, dict) else None
        images = state.get("images") if isinstance(state, dict) else None
        if isinstance(images, list) and images:
            entries.append((comp, images))
    if not entries:
        return msg
    content = msg.get("content")
    if not isinstance(content, dict):
        return msg
    parts = content.get("parts")
    if not isinstance(parts, list):
        return msg

    edits_by_part: dict[int, list[tuple[int, int, str]]] = {}
    used = [False] * len(entries)

    def add_edit(pi: int, s: int, e: int, entry: dict,
                 images: list, tag: str) -> None:
        edits_by_part.setdefault(pi, []).append(
            (s, e, _genui_replacement(entry, images, tag)))

    # 1) 优先按 metadata 里的 start_index/end_index 精确替换。
    for pi, part in enumerate(parts):
        if not isinstance(part, str) or "<AsyncImage" not in part:
            continue
        for idx, (entry, images) in enumerate(entries):
            if used[idx]:
                continue
            s, e = entry.get("start_index"), entry.get("end_index")
            if (isinstance(s, int) and isinstance(e, int)
                    and 0 <= s < e <= len(part)
                    and part[s:e].startswith("<AsyncImage")):
                add_edit(pi, s, e, entry, images, part[s:e])
                used[idx] = True

    # 2) 索引对不上的（多 part / 位置漂移）按标签出现顺序兜底匹配。
    pending = [i for i, done in enumerate(used) if not done]
    if pending:
        for pi, part in enumerate(parts):
            if not pending:
                break
            if not isinstance(part, str) or "<AsyncImage" not in part:
                continue
            covered = [(s, e) for s, e, _ in edits_by_part.get(pi, [])]
            for match in _GENUI_TAG_RE.finditer(part):
                if not pending:
                    break
                if any(s <= match.start() < e for s, e in covered):
                    continue
                tag = match.group(0)
                is_group = tag.lower().startswith("<asyncimagegroup")
                for pos, idx in enumerate(pending):
                    if (entries[idx][0].get("type")
                            == "async_image_group") != is_group:
                        continue
                    add_edit(pi, match.start(), match.end(),
                             entries[idx][0], entries[idx][1], tag)
                    pending.pop(pos)
                    break

    if not edits_by_part:
        return msg
    new_parts = list(parts)
    for pi, edits in edits_by_part.items():
        text = parts[pi]
        for s, e, replacement in sorted(edits, reverse=True):
            text = text[:s] + replacement + text[e:]
        new_parts[pi] = text
    out = dict(msg)
    new_content = dict(content)
    new_content["parts"] = new_parts
    out["content"] = new_content
    return out


def _share_file_url(pointer: str, metadata: dict, share_id: str) -> str:
    """把 ``file-service://file-…`` 指针换成匿名可下载的分享文件地址。

    分享后端 JSON 里的图片指针形如
    ``file-service://file-XXX?shared_conversation_id=<sid>``；
    ``https://chatgpt.com/backend-anon/share/<sid>/file/<file>`` 会回一个
    JSON 的 ``download_url``（由 ``_fetch_image`` 再取真正字节）。
    """
    text = str(pointer or "").strip()
    if not text or _HTTP_RE.match(text):
        return text
    if not text.lower().startswith(("file-service://", "sediment://")):
        return text
    rest = text.split("://", 1)[1]
    path, _, query = rest.partition("?")
    fid = path.rstrip("/").rsplit("/", 1)[-1]
    if not fid:
        return text
    sid = ""
    if query:
        try:
            vals = urllib.parse.parse_qs(query).get("shared_conversation_id") or []
        except ValueError:
            vals = []
        if vals:
            sid = str(vals[0] or "")
    if not sid and isinstance(metadata, dict):
        sid = str(metadata.get("shared_conversation_id") or "")
    if not sid:
        sid = str(share_id or "")
    if not sid:
        return text
    return ("https://chatgpt.com/backend-anon/share/"
            + urllib.parse.quote(sid, safe="")
            + "/file/" + urllib.parse.quote(fid, safe=""))


def _prepare_message(msg: dict, share_id: str = "") -> dict:
    """把消息里的图片指针变成 importer 能识别、能下载的形状。

    * 已经写 ``https://…`` 的 ``image_asset_pointer`` 保持原样（importer
      的 ``_image_pointer`` 已放行 http 指针）。
    * 分享后端 JSON 的 ``file-service://…?shared_conversation_id=…`` 换成
      ``backend-anon/share/<sid>/file/<id>``。
    * 写 ``file-service://…`` 的，用 ``metadata.attachments`` 里的
      ``download_url`` / ``file_url`` 换成可下载地址。
    * 附件表里有图、正文 parts 里却没有对应图片的，补一个图片 token。
    """
    out = _apply_genui_images(dict(msg))
    metadata = out.get("metadata") if isinstance(out.get("metadata"), dict) else {}
    attachment_urls: list[str] = []
    by_key: dict[str, str] = {}
    atts = metadata.get("attachments")
    if isinstance(atts, list):
        for att in atts:
            if not isinstance(att, dict):
                continue
            url = att.get("download_url") or att.get("file_url") or ""
            mime = str(att.get("mime_type") or "").lower()
            name = str(att.get("name") or "")
            kind = str(att.get("file_type") or att.get("type") or "").lower()
            if not (mime.startswith("image/") or "image" in kind
                    or name.lower().endswith(_IMG_EXTS)):
                continue
            if not (isinstance(url, str) and _HTTP_RE.match(url)):
                att_id = str(att.get("id") or att.get("file_id") or "")
                url = _share_file_url("file-service://" + att_id,
                                      metadata, share_id) if att_id else ""
            if not (isinstance(url, str) and _HTTP_RE.match(url)):
                continue
            attachment_urls.append(url)
            for key in (att.get("id"), name, att.get("asset_pointer")):
                if isinstance(key, str) and key:
                    norm = importer._pointer_key(key)
                    if norm:
                        by_key[norm] = url

    content = out.get("content")
    if not isinstance(content, dict):
        if attachment_urls:
            out["content"] = {
                "content_type": "multimodal_text",
                "parts": [_asset_token(u) for u in dict.fromkeys(attachment_urls)],
            }
        return out

    new_content = dict(content)
    parts = content.get("parts")
    if not isinstance(parts, list):
        parts = [parts] if isinstance(parts, str) else []
    new_parts: list = []
    used_urls: set[str] = set()
    for part in parts:
        if isinstance(part, dict):
            item = dict(part)
            ctype = str(item.get("content_type") or item.get("type") or "")
            if ctype in ("image_asset_pointer", "image"):
                pointer = item.get("asset_pointer")
                if not isinstance(pointer, str):
                    pointer = item.get("image_asset_pointer")
                if isinstance(pointer, str):
                    resolved = by_key.get(importer._pointer_key(pointer)) or ""
                    if not resolved:
                        resolved = _share_file_url(pointer, metadata,
                                                   share_id)
                    if _HTTP_RE.match(resolved):
                        item["asset_pointer"] = resolved
                        used_urls.add(resolved)
            new_parts.append(item)
        else:
            new_parts.append(part)
    for url in attachment_urls:
        if url not in used_urls:
            new_parts.append(_asset_token(url))
            used_urls.add(url)
    if new_parts or parts:
        new_content["parts"] = new_parts
        out["content"] = new_content
    return out


def _prepare_mapping(mapping: dict, share_id: str = "") -> dict:
    out = {}
    for node_id, node in mapping.items():
        if not isinstance(node, dict):
            out[node_id] = node
            continue
        new_node = dict(node)
        msg = node.get("message")
        if isinstance(msg, dict):
            author = msg.get("author")
            role = str(author.get("role") or "").lower() \
                if isinstance(author, dict) else ""
            channel = msg.get("channel")
            # 新版模型会在 current 分支里留下 commentary/analysis 的中间
            # 进度消息（"I'll research…"）；公开分享页不展示它们，跳过。
            if (role == "assistant" and isinstance(channel, str)
                    and channel.strip()
                    and channel.strip().lower() != "final"):
                new_node["message"] = None
            else:
                new_node["message"] = _prepare_message(msg, share_id)
        out[node_id] = new_node
    return out


def _mapping_from_linear(linear) -> tuple[dict, str]:
    """只有 ``linear_conversation`` 没有 ``mapping`` 时，现场拼一棵链。"""
    if not isinstance(linear, list):
        return {}, ""
    root_id = "__share_root__"
    mapping: dict = {
        root_id: {"id": root_id, "parent": None, "children": [],
                  "message": None},
    }
    last = root_id
    for entry in linear:
        if not isinstance(entry, dict):
            continue
        node_id = str(entry.get("id") or "")
        if not node_id or not isinstance(entry.get("message"), dict):
            continue
        node = dict(entry)
        node.setdefault("parent", last)
        node["children"] = []
        mapping[node_id] = node
        mapping[last].setdefault("children", []).append(node_id)
        last = node_id
    if last == root_id:
        return {}, ""
    return mapping, last


def to_export(data: dict, share_id: str) -> dict:
    """``serverResponse.data`` → ChatGPT 导出里单段对话的形状。"""
    mapping = data.get("mapping")
    linear = data.get("linear_conversation")
    last_linear = ""
    if isinstance(linear, list):
        for entry in reversed(linear):
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                last_linear = entry["id"]
                break
    if not isinstance(mapping, dict) or not mapping:
        mapping, last_linear = _mapping_from_linear(linear)
    if not mapping:
        raise UserValueError(
            "import.share_parse_failed",
            "分享页面里没有找到对话消息（页面格式可能变了）。")

    mapping = _prepare_mapping(mapping, share_id)
    current = str(data.get("current_node") or "")
    if current not in mapping:
        current = last_linear if last_linear in mapping else ""
    # 身份：优先用原会话 id（backing_conversation_id）。分享接口里的
    # ``conversation_id`` 是**分享 ID**（每次重新分享都会变），拿它当
    # source_id 会让同一场对话的 zip / 书签 / 不同分享链互相对不上。
    # 后端 JSON 另给了 ``backing_conversation_id``，实测同一对话的两个
    # 不同分享链都指向同一个值 —— 和官方导出的 ``id``、书签 /c/<uuid>
    # 里的 UUID 是同一个原会话 id。拿不到时才退回分享 id。
    conv_id = str(
        data.get("backing_conversation_id")
        or data.get("conversation_id")
        or data.get("id") or "")
    if not conv_id:
        conv_id = f"share-{share_id}"
    return {
        "id": conv_id,
        "conversation_id": conv_id,
        "title": str(data.get("title") or ""),
        "mapping": mapping,
        "current_node": current,
    }


def parse_html(html: str, share_id: str = "") -> dict:
    sr = locate_server_response(html)
    if sr is None:
        octane = _octane_export(html, share_id)
        if octane is not None:
            return octane
        raise UserValueError(
            "import.share_parse_failed",
            "没有在分享页面里找到对话内容（ChatGPT 可能改了页面格式）。")
    if sr.get("type") == "error":
        err = sr.get("error")
        raise UserValueError(
            "import.share_not_found",
            "这个分享链接不存在或已失效。"
            + (f"（{err}）" if isinstance(err, str) and err else ""))
    data = sr.get("data")
    if not isinstance(data, dict):
        raise UserValueError(
            "import.share_parse_failed",
            "分享页面里的对话数据不完整。")
    return data


def load_share(url: str) -> dict:
    """下载 + 解码一条分享链接，返回 ``{provider, url, share_id, export, data}``。

    ChatGPT：先走匿名可读的分享 JSON 接口（最完整）；拿不到就回退到抓
    HTML（Octane / turbo-stream / __NEXT_DATA__）。
    其它平台：按域名分发给 ``shareother`` 的适配器（Claude / DeepSeek /
    Gemini / 豆包），输出同样的 export 形状。
    """
    from . import shareother
    if not shareother.is_chatgpt_url(url):
        return shareother.load_any(url)
    canonical, share_id = parse_share_url(url)
    data = fetch_share_json(share_id)
    export = None
    if data is not None:
        try:
            export = to_export(data, share_id)
        except UserValueError:
            export = None
    if export is None:
        html = fetch_html(canonical)
        data = parse_html(html, share_id)
        export = to_export(data, share_id)
    return {"provider": "chatgpt", "url": canonical, "share_id": share_id,
            "export": export, "data": data}


def export_bytes(export: dict) -> bytes:
    return json.dumps(export, ensure_ascii=False).encode("utf-8")


# ── 图片下载 ──────────────────────────────────────────────────────────


def _scan_asset_tokens(text: str) -> list[str]:
    urls: list[str] = []
    for pattern in (importer._ASSET_TOKEN_RE, _GENUI_ASSET_SRC_RE):
        for match in pattern.finditer(text):
            pointer = match.group(1)
            if _HTTP_RE.match(pointer):
                urls.append(pointer)
    return urls


def _message_image_urls(msg: dict) -> list[str]:
    urls: list[str] = []
    content = msg.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, dict):
                pointer = importer._image_pointer(part)
                if pointer and _HTTP_RE.match(pointer):
                    urls.append(pointer)
            elif isinstance(part, str):
                urls.extend(_scan_asset_tokens(part))
    if isinstance(content, dict):
        for key in ("text",):
            text = content.get(key)
            if isinstance(text, str):
                urls.extend(_scan_asset_tokens(text))
    return urls


def collect_image_urls(export: dict) -> list[str]:
    seen: set[str] = set()
    urls: list[str] = []
    mapping = export.get("mapping") or {}
    for node in mapping.values():
        if not isinstance(node, dict):
            continue
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue
        for url in _message_image_urls(msg):
            if url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def _fetch_image(url: str, timeout: float) -> bytes | None:
    """下载一张图片；SSRF 校验复用 remoteimg，失败返回 None。

    新版分享页的生成图地址 ``/backend-anon/share/<sid>/file/<fid>``
    先回 ``{"status":"success","download_url":…}`` 的 JSON，再拿一次性
    签名地址去取真正的图片字节。
    """
    if not remoteimg._is_public_url(url):
        return None

    def get(target: str) -> tuple[bytes, str] | None:
        for attempt in range(3):
            req = urllib.request.Request(target, headers={
                "User-Agent": _UA,
                "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8",
            })
            try:
                with remoteimg._OPENER.open(req, timeout=timeout) as resp:
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    data = resp.read(media.MAX_IMAGE_BYTES + 1)
                    if len(data) > media.MAX_IMAGE_BYTES:
                        return None
                    return data, ctype
            except (urllib.error.URLError, OSError, ValueError,
                    http.client.HTTPException):
                if attempt < 2:
                    time.sleep(0.25 * (attempt + 1))
                    continue
                return None
        return None

    got = get(url)
    if not got:
        return None
    data, ctype = got
    if "json" in ctype or data[:1] == b"{":
        try:
            payload = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        download = payload.get("download_url") if isinstance(payload, dict) else ""
        if not (isinstance(download, str) and _HTTP_RE.match(download)):
            return None
        got = get(download)
        if not got:
            return None
        data, _ctype = got
    return data


def download_assets(export: dict, *, unlimited: bool = False,
                    existing_dir: Path | str | None = None,
                    stats: dict | None = None) -> dict[str, dict]:
    """把分享里的远程图片下载成 importer 的 ``assets`` 表。

    键用 ``importer._pointer_key(url)``，正文里的 ``asset:`` token 换成
    ``/media/...`` 时按同一个函数归一，能对上。下载失败/超预算的直接跳过，
    正文里保留缺图占位。

    ``unlimited=True``（用户确认「继续导入」后）：不设张数 / 总时长上限，
    只保留单个文件大小和 512MB 兜底；``existing_dir`` 指向这本书的
    ``media/<sid>``，已经在盘上的图直接复用不重下（``{"existing": 文件名}``，
    importer 落盘时会认）。``stats`` 回填数量/耗时，供前端估算剩余时间。
    """
    urls = collect_image_urls(export)
    assets: dict[str, dict] = {}
    total = 0
    done = 0
    existing_n = 0
    start = time.monotonic()
    target_dir = Path(existing_dir) if existing_dir else None
    for url in urls:
        key = importer._pointer_key(url)
        if not key:
            continue
        if target_dir is not None and target_dir.is_dir():
            found = None
            for candidate in target_dir.glob(f"import-{key[:16]}.*"):
                if candidate.is_file():
                    found = candidate
                    break
            if found is not None:
                assets[key] = {"data": b"", "mime": "",
                               "name": "", "existing": found.name}
                existing_n += 1
                continue
        if unlimited:
            if total >= UNLIMITED_IMAGE_TOTAL_BYTES:
                break
        else:
            if done >= MAX_IMAGES or total >= IMAGE_TOTAL_BYTES:
                break
            if time.monotonic() - start > IMAGE_BUDGET_SECONDS:
                break
        data = _fetch_image(url, IMAGE_TIMEOUT)
        if not data:
            continue
        mime = media.sniff_image_mime(data)
        if mime not in media.IMAGE_MIMES:
            continue
        limit = (UNLIMITED_IMAGE_TOTAL_BYTES if unlimited
                 else IMAGE_TOTAL_BYTES)
        if total + len(data) > limit:
            break
        assets[key] = {"data": data, "mime": mime, "name": ""}
        total += len(data)
        done += 1
    if stats is not None:
        stats.update({
            "total_urls": len(urls),
            "available": len(assets),
            "fetched": done,
            "existing": existing_n,
            "remaining": max(0, len(urls) - len(assets)),
            "seconds": time.monotonic() - start,
        })
    return assets
