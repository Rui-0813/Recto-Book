"""ChatGPT 以外的 AI 分享链接适配器：Claude / DeepSeek / Gemini / 豆包。

为什么要和 ChatGPT 分开
-----------------------
ChatGPT 的 `book/sharelink.py` 已经有一整套（JSON 接口 + HTML 的
Octane / turbo-stream 解析、搜图插图、DIL 兜底）；其它平台的数据源各不
相同，但**输出统一**：都转成 ChatGPT 导出文件里「一段对话」的形状
（`{id, conversation_id, title, mapping, current_node}`），后面交给
`sharelink.to_export` / `importer` 走同一条管线（分书、判重、续聊更新、
块 ID、批注全部不用改）。

各家实测（2026-12-28）：
- Claude：`GET claude.ai/api/chat_snapshots/<id>?rendering_mode=messages…`
  公开可读，返回 `snapshot_name` + `chat_messages`（content 是块数组）。
- DeepSeek：`GET chat.deepseek.com/api/v0/share/content?share_id=<id>`
  公开可读，返回 `data.biz_data.messages`（fragments：REQUEST / RESPONSE，
  思考 THINK 和工具 TOOL_* 跳过）。
- Gemini：分享页 HTML 的 ``<script data-bg3-relay-preload>`` 里是
  JSON 流，`sharedConversation.content.conversation.turns[]` 有
  `request.query.text` 和 `response.modelResponses[].textResponse.text`。
- 豆包：`www.doubao.com/thread/<id>` 的 SSR HTML 里，最后一个
  ``data-fn-args`` 属性带着 `share_info` 与 `message_snapshot.message_list`
  （HTML 实体转义过的 JSON），正文在 `block_type=10000` 的 text_block。
"""

from __future__ import annotations

from html.parser import HTMLParser
import html as htmlmod
import http.client
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

from . import remoteimg
from .errors import UserValueError
from . import sharelink

TIMEOUT = 30.0
MAX_BYTES = 64 * 1024 * 1024
_UA = sharelink._UA

#: 页面/接口返回的标题是这些占位词时，交给 importer 用第一句人话当书名。
_GENERIC_TITLES = {
    "", "shared conversation", "shared chat", "chat", "conversation",
    "分享的对话", "共享对话", "对话分享", "chatgpt", "claude", "gemini",
    "deepseek", "doubao", "kimi",
}

_PROVIDER_NAMES = {
    "chatgpt": "ChatGPT",
    "claude": "Claude",
    "gemini": "Gemini",
    "deepseek": "DeepSeek",
    "doubao": "豆包",
}


# ── 通用 HTTP / 结构工具 ──────────────────────────────────────────────


def _fetch_text(url: str, *, referer: str = "",
                accept: str = "application/json, text/plain, */*",
                timeout: float = TIMEOUT,
                max_bytes: int = MAX_BYTES,
                data: bytes | None = None,
                extra_headers: dict | None = None) -> str:
    if not remoteimg._is_public_url(url):
        raise UserValueError("import.share_bad_url", "这不是有效的分享链接。")
    headers = {"User-Agent": _UA, "Accept": accept}
    if referer:
        headers["Referer"] = referer
    if extra_headers:
        headers.update(extra_headers)
    last_exc: BaseException | None = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with remoteimg._OPENER.open(req, timeout=timeout) as resp:
                declared = resp.headers.get("Content-Length") or ""
                try:
                    if int(declared) > max_bytes:
                        raise UserValueError("import.share_too_big",
                                             "分享内容太大了，无法导入。")
                except ValueError:
                    pass
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise UserValueError("import.share_too_big",
                                         "分享内容太大了，无法导入。")
                charset = resp.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, "replace")
        except UserValueError:
            raise
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                exc.read(1024)
            except Exception:                   # noqa: BLE001
                pass
            if status in (404, 410):
                raise UserValueError(
                    "import.share_not_found",
                    "这个分享链接不存在，或者分享已被取消。") from None
            if status in (401, 403):
                raise UserValueError(
                    "import.share_blocked",
                    f"这个平台拒绝了访问（HTTP {status}），可能需要登录或触发了风控。",
                    status=status) from None
            raise UserValueError(
                "import.share_http_error",
                f"分享页面返回了错误（HTTP {status}）。", status=status) from None
        except (socket.timeout, TimeoutError) as exc:
            last_exc = exc
        except urllib.error.URLError as exc:
            last_exc = exc
        except (OSError, http.client.HTTPException) as exc:
            # IncompleteRead / 远端提前断开：代理链路上偶发，重试两次
            last_exc = exc
        if attempt < 2:
            time.sleep(0.35 * (attempt + 1))
            continue
        break
    if isinstance(last_exc, (socket.timeout, TimeoutError)) or (
            isinstance(last_exc, urllib.error.URLError)
            and isinstance(last_exc.reason, (socket.timeout, TimeoutError))):
        raise UserValueError("import.share_timeout",
                             "连接超时，请检查网络后再试。") from None
    raise UserValueError(
        "import.share_network",
        "连不上这个网站，请检查网络后再试。") from None


def _parse_json(text: str, what: str):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        raise UserValueError(
            "import.share_parse_failed",
            f"没有在分享页面里找到{what}（页面格式可能变了）。") from None


def _clean_title(title) -> str:
    s = re.sub(r"\s+", " ", str(title or "")).strip()
    return "" if s.lower() in _GENERIC_TITLES else s


def _ts(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def _derive_title(messages: list[dict]) -> str:
    """没有真标题时，用第一句人话（去掉图片 token）当书名。"""
    def clean(text: str) -> str:
        s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", str(text or ""))
        return re.sub(r"\s+", " ", s).strip()
    for msg in messages:
        if msg.get("role") == "human":
            s = clean(msg.get("text"))
            if s:
                return s[:40]
    for msg in messages:
        s = clean(msg.get("text"))
        if s:
            return s[:40]
    return ""


def _export_from_messages(messages: list[dict], *, title: str,
                          source_id: str, share_id: str) -> dict:
    """``[{id, role: human|assistant, text, ts}]`` → 导出形状的 export。

    构造一棵线性的 mapping 树，交给 ``sharelink.to_export`` 做统一的
    ``_prepare_mapping``（图片 token、channel 过滤等）—— 后面 importer
    的 ``_chatgpt_path`` 走同一条路。
    """
    if not str(title or "").strip():
        title = _derive_title(messages)
    root_id = "__share_root__"
    mapping: dict = {
        root_id: {"id": root_id, "parent": None, "children": [],
                  "message": None},
    }
    parent = root_id
    last = ""
    used: set[str] = set()
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        if role not in ("human", "assistant"):
            continue
        text = str(msg.get("text") or "").strip()
        if not text:
            continue
        node_id = str(msg.get("id") or f"m{idx}")
        if node_id in used:
            node_id = f"{node_id}-{idx}"
        used.add(node_id)
        message = {
            "id": node_id,
            "author": {"role": "user" if role == "human" else "assistant"},
            "content": {"content_type": "text", "parts": [text]},
            "metadata": {},
            "recipient": "all",
        }
        ts = _ts(msg.get("ts"))
        if ts != "":
            message["create_time"] = ts
        mapping[node_id] = {
            "id": node_id, "parent": parent, "children": [],
            "message": message,
        }
        mapping[parent].setdefault("children", []).append(node_id)
        parent = node_id
        last = node_id
    if not last:
        raise UserValueError(
            "import.share_parse_failed",
            "分享页面里没有找到可导入的对话消息（页面格式可能变了）。")
    data = {
        "title": str(title or ""),
        "conversation_id": str(source_id or share_id or ""),
        "mapping": mapping,
        "current_node": last,
    }
    export = sharelink.to_export(data, share_id)
    return export


# ── URL 识别 ──────────────────────────────────────────────────────────


def provider_of(url: str) -> str:
    """按域名识别平台；ChatGPT 交给 sharelink 自己处理。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = (urllib.parse.urlsplit(raw).hostname or "").lower()
    except ValueError:
        return ""
    if host in sharelink._ALLOWED_HOSTS:
        return "chatgpt"
    if host in ("claude.ai", "www.claude.ai"):
        return "claude"
    if host == "gemini.google.com":
        return "gemini"
    if host == "chat.deepseek.com":
        return "deepseek"
    if host in ("www.doubao.com", "doubao.com", "m.doubao.com"):
        return "doubao"
    return ""


def is_chatgpt_url(url: str) -> bool:
    return provider_of(url) == "chatgpt"


def parse_provider_url(raw_url: str) -> tuple[str, str, str]:
    """返回 ``(provider, 规范化链接, share_id)``；不支持/不合法就报错。"""
    raw = str(raw_url or "").strip()
    if not raw:
        raise UserValueError("import.share_bad_url", "请粘贴分享链接。")
    if len(raw) > 2048:
        raise UserValueError("import.share_bad_url", "这个链接太长了，不像分享链接。")
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urllib.parse.urlsplit(raw)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        raise UserValueError("import.share_bad_url", "这个链接的格式不对。") from None
    if (parts.scheme.lower() not in ("http", "https")
            or parts.username or parts.password
            or port not in (None, 80, 443)):
        raise UserValueError("import.share_bad_url", "这个链接的格式不对。")

    provider = provider_of(raw)
    if provider == "chatgpt":
        return ("chatgpt",) + sharelink.parse_share_url(raw)
    if not provider:
        raise UserValueError(
            "import.share_unsupported",
            "暂不支持这个链接。目前支持 ChatGPT、Claude、Gemini、DeepSeek、"
            "豆包的公开分享链接。")
    path = parts.path or "/"
    if provider == "claude":
        m = re.match(r"^/share/([0-9a-fA-F-]{8,64})/?$", path)
        if not m or not re.search(r"[0-9a-f]{8}", m.group(1), re.I):
            raise UserValueError("import.share_bad_url",
                                 "这不是 Claude 的分享链接（应为 claude.ai/share/…）。")
        sid = m.group(1).lower()
        return provider, f"https://claude.ai/share/{sid}", sid
    if provider == "gemini":
        m = re.match(r"^/share/([A-Za-z0-9_-]{6,64})/?$", path)
        if not m:
            raise UserValueError("import.share_bad_url",
                                 "这不是 Gemini 的分享链接（应为 gemini.google.com/share/…）。")
        sid = m.group(1)
        return provider, f"https://gemini.google.com/share/{sid}", sid
    if provider == "deepseek":
        m = re.match(r"^/share/([A-Za-z0-9_-]{6,64})/?$", path)
        if not m:
            raise UserValueError("import.share_bad_url",
                                 "这不是 DeepSeek 的分享链接（应为 chat.deepseek.com/share/…）。")
        sid = m.group(1)
        return provider, f"https://chat.deepseek.com/share/{sid}", sid
    if provider == "doubao":
        m = re.match(r"^/thread/([A-Za-z0-9_-]{6,64})/?$", path)
        if not m:
            raise UserValueError("import.share_bad_url",
                                 "这不是豆包的分享链接（应为 doubao.com/thread/…）。")
        sid = m.group(1)
        return provider, f"https://www.doubao.com/thread/{sid}", sid
    raise UserValueError(
        "import.share_unsupported",
        "暂不支持这个链接。目前支持 ChatGPT、Claude、Gemini、DeepSeek、"
        "豆包的公开分享链接。")


# ── Claude ────────────────────────────────────────────────────────────


def _claude_messages(snapshot: dict) -> list[dict]:
    out: list[dict] = []
    for idx, m in enumerate(snapshot.get("chat_messages") or []):
        if not isinstance(m, dict):
            continue
        role = {"human": "human", "user": "human",
                "assistant": "assistant"}.get(str(m.get("sender") or "").lower())
        if not role:
            continue
        parts: list[str] = []
        content = m.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str) and text.strip():
                        parts.append(text.strip())
                # tool_use / tool_result / thinking 等不是读者要看的正文，跳过
        if not parts:
            fallback = m.get("text")
            if isinstance(fallback, str) and fallback.strip():
                parts.append(fallback.strip())
        text = "\n\n".join(parts).strip()
        if not text:
            continue
        out.append({
            "id": str(m.get("uuid") or f"c{idx}"),
            "role": role,
            "text": text,
            "ts": m.get("created_at") or "",
        })
    return out


def _load_claude(canonical: str, share_id: str) -> dict:
    url = ("https://claude.ai/api/chat_snapshots/"
           + urllib.parse.quote(share_id, safe="")
           + "?rendering_mode=messages&render_all_tools=true"
             "&renders_source_card=true&renders_tally_table_bars=true")
    raw = _fetch_text(url, referer=canonical)
    snap = _parse_json(raw, "对话内容")
    if not isinstance(snap, dict):
        raise UserValueError("import.share_parse_failed",
                             "Claude 分享数据格式不对。")
    title = _clean_title(snap.get("snapshot_name"))
    source_id = str(snap.get("conversation_uuid") or snap.get("uuid")
                    or share_id)
    messages = _claude_messages(snap)
    export = _export_from_messages(messages, title=title,
                                   source_id=source_id, share_id=share_id)
    return {"provider": "claude", "url": canonical, "share_id": share_id,
            "export": export, "data": snap}


# ── DeepSeek ──────────────────────────────────────────────────────────


def _deepseek_image_url(file_obj: dict) -> str:
    """DeepSeek 分享里的图片：``signed_path`` 是带一次性签名的 ``/file?…``。

    实际文件域是 ``files.deepseeksvc.com/api``（前端 `cm()` 函数拼的），
    并且必须带 ``ty=p``（预览图，实测返回 webp；缺了会 400）。
    """
    signed = str(file_obj.get("signed_path") or "").strip()
    if not signed:
        return ""
    if signed.lower().startswith(("http://", "https://")):
        url = signed
    elif signed.startswith("/"):
        url = "https://files.deepseeksvc.com/api" + signed
    else:
        return ""
    if "ty=" not in url:
        url += ("&" if "?" in url else "?") + "ty=p"
    return url


def _deepseek_messages(biz: dict) -> list[dict]:
    out: list[dict] = []
    for idx, m in enumerate(biz.get("messages") or []):
        if not isinstance(m, dict):
            continue
        raw_role = str(m.get("role") or "").upper()
        role = {"USER": "human", "HUMAN": "human",
                "ASSISTANT": "assistant"}.get(raw_role)
        if not role:
            continue
        want = "REQUEST" if role == "human" else "RESPONSE"
        parts: list[str] = []
        for frag in m.get("fragments") or []:
            if not isinstance(frag, dict):
                continue
            ftype = str(frag.get("type") or "").upper()
            if role == "human" and ftype == "FILE":
                # 用户上传的图片在 FILE fragment 的 files[] 里（is_image）。
                for file_obj in frag.get("files") or []:
                    if not isinstance(file_obj, dict):
                        continue
                    if not file_obj.get("is_image"):
                        continue
                    url = _deepseek_image_url(file_obj)
                    if url:
                        parts.append(f"![图片](asset:{url})")
                continue
            if ftype != want:
                continue
            content = frag.get("content")
            if isinstance(content, str) and content.strip():
                parts.append(content.strip())
        text = "\n\n".join(parts).strip()
        if not text:
            continue
        out.append({
            "id": str(m.get("message_id") or f"d{idx}"),
            "role": role,
            "text": text,
            "ts": m.get("inserted_at") or "",
        })
    return out


def _load_deepseek(canonical: str, share_id: str) -> dict:
    url = ("https://chat.deepseek.com/api/v0/share/content?share_id="
           + urllib.parse.quote(share_id, safe=""))
    raw = _fetch_text(url, referer=canonical)
    payload = _parse_json(raw, "对话内容")
    if not isinstance(payload, dict):
        raise UserValueError("import.share_parse_failed",
                             "DeepSeek 分享数据格式不对。")
    code = payload.get("code")
    if isinstance(code, int) and code != 0:
        raise UserValueError("import.share_not_found",
                             "这个分享链接不存在或已失效。")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    biz = data.get("biz_data") if isinstance(data.get("biz_data"), dict) else {}
    title = _clean_title(biz.get("title"))
    messages = _deepseek_messages(biz)
    export = _export_from_messages(messages, title=title,
                                   source_id=share_id, share_id=share_id)
    return {"provider": "deepseek", "url": canonical, "share_id": share_id,
            "export": export, "data": payload}


# ── Gemini ────────────────────────────────────────────────────────────


_PRELOAD_RE = re.compile(
    r"<script\b[^>]*\bdata-bg3-relay-preload\b[^>]*>(.*?)</script>",
    re.S | re.I)


def _find_shared_conversation(obj, depth: int = 0):
    if depth > 10:
        return None
    if isinstance(obj, dict):
        content = obj.get("content")
        if isinstance(content, dict):
            conv = content.get("conversation")
            if isinstance(conv, dict) and isinstance(conv.get("turns"), list):
                return obj
        for value in obj.values():
            hit = _find_shared_conversation(value, depth + 1)
            if hit is not None:
                return hit
    elif isinstance(obj, list):
        for value in obj:
            hit = _find_shared_conversation(value, depth + 1)
            if hit is not None:
                return hit
    return None


def _gemini_snapshot(html: str) -> dict | None:
    stream = ""
    for match in _PRELOAD_RE.finditer(html):
        try:
            payload = json.loads(match.group(1))
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        for event in payload.get("events") or []:
            if isinstance(event, dict) and event.get("kind") == "chunk":
                chunk = event.get("chunk")
                if isinstance(chunk, str):
                    stream += chunk
    if not stream.strip():
        return None
    try:
        root = json.loads(stream)
    except ValueError:
        return None
    return _find_shared_conversation(root)


def _collect_ast_text(node, out: list[str], depth: int = 0) -> None:
    if depth > 12:
        return
    if isinstance(node, dict):
        text = node.get("text")
        if isinstance(text, str) and text.strip():
            out.append(text.strip())
            return
        for key, value in node.items():
            if key == "text":
                continue
            if isinstance(value, (dict, list)):
                _collect_ast_text(value, out, depth + 1)
    elif isinstance(node, list):
        for item in node:
            _collect_ast_text(item, out, depth + 1)


def _gemini_assistant_text(resp) -> str:
    if not isinstance(resp, dict):
        return ""
    responses = resp.get("modelResponses")
    chosen = None
    if isinstance(responses, list) and responses:
        wanted = resp.get("selectedResponseId")
        for item in responses:
            if isinstance(item, dict) and item.get("responseId") == wanted:
                chosen = item
                break
        if chosen is None:
            chosen = next((x for x in responses if isinstance(x, dict)), None)
    if isinstance(chosen, dict):
        tr = chosen.get("textResponse")
        if isinstance(tr, dict) and isinstance(tr.get("text"), str) \
                and tr["text"].strip():
            return tr["text"].strip()
        md = chosen.get("markdownResponse")
        if isinstance(md, str) and md.strip():
            return md.strip()
        if isinstance(md, dict) and isinstance(md.get("text"), str) \
                and md["text"].strip():
            return md["text"].strip()
    # 兜底：从结构化 AST 里把文字节点拼回来
    parts: list[str] = []
    _collect_ast_text(resp.get("selectedParsedResponse"), parts)
    return "\n\n".join(parts).strip()


_GEMINI_IMAGE_RE = re.compile(
    r"^https://lh\d+\.googleusercontent\.com/gg/")


def _gemini_images(obj) -> list[str]:
    """递归收集 Gemini 响应里的生成图/上传图 URL（googleusercontent /gg/）。"""
    raw: list[str] = []

    def walk(node, depth: int = 0) -> None:
        if depth > 30:
            return
        if isinstance(node, str):
            s = node.strip()
            if _GEMINI_IMAGE_RE.match(s):
                raw.append(s)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)
        elif isinstance(node, dict):
            for item in node.values():
                walk(item, depth + 1)

    walk(obj)
    uniq = list(dict.fromkeys(raw))
    # 有原图时丢掉带 =s512 之类的缩略图变体
    if any(not re.search(r"=s\d+$", u) for u in uniq):
        uniq = [u for u in uniq if not re.search(r"=s\d+$", u)]
    return uniq


def _gemini_with_images(text: str, images: list[str]) -> str:
    parts = [str(text or "").strip()]
    parts.extend(f"![图片](asset:{u})" for u in images)
    return "\n\n".join(p for p in parts if p).strip()


def _gemini_messages(snap: dict) -> list[dict]:
    out: list[dict] = []
    turns = (((snap.get("content") or {}).get("conversation") or {})
             .get("turns") or [])
    for idx, turn in enumerate(turns):
        if not isinstance(turn, dict):
            continue
        ts = turn.get("timestamp") or ""
        request = turn.get("request") or {}
        query = request.get("query") if isinstance(request, dict) else {}
        user_text = query.get("text") if isinstance(query, dict) else ""
        user_text = _gemini_with_images(
            user_text if isinstance(user_text, str) else "",
            _gemini_images(request))
        if user_text:
            out.append({"id": f"g{idx}u", "role": "human",
                        "text": user_text, "ts": ts})
        response = turn.get("response")
        answer = _gemini_with_images(
            _gemini_assistant_text(response), _gemini_images(response))
        if answer:
            out.append({"id": f"g{idx}a", "role": "assistant",
                        "text": answer, "ts": ts})
    return out


def _find_gemini_rpc_entry(obj):
    if isinstance(obj, list):
        if len(obj) >= 3 and obj[0] == "wrb.fr" and obj[1] == "ujx1Bf":
            return obj
        for item in obj:
            hit = _find_gemini_rpc_entry(item)
            if hit is not None:
                return hit
    return None


def _gemini_rpc_payload(share_id: str):
    """老式 Gemini 分享页（没有 data-bg3-relay-preload）走公开 batchexecute
    RPC ``ujx1Bf`` 取会话；这个 RPC 不需要 cookie / XSRF token。"""
    url = ("https://gemini.google.com/_/BardChatUi/data/batchexecute"
           "?rpcids=ujx1Bf&source-path="
           + urllib.parse.quote(f"/share/{share_id}", safe="") + "&rt=c")
    inner = json.dumps([None, share_id, [4]], separators=(",", ":"))
    freq = json.dumps([[["ujx1Bf", inner, None, "generic"]]],
                      separators=(",", ":"))
    body = urllib.parse.urlencode({"f.req": freq}).encode("utf-8")
    text = _fetch_text(
        url, referer="https://gemini.google.com/", accept="*/*", data=body,
        extra_headers={
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "X-Same-Domain": "1",
        })
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("["):
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        entry = _find_gemini_rpc_entry(parsed)
        if entry is None:
            continue
        inner_raw = entry[2]
        if inner_raw is None:
            return None
        try:
            payload = (json.loads(inner_raw)
                       if isinstance(inner_raw, str) else inner_raw)
        except ValueError:
            return None
        if isinstance(payload, list) and payload:
            root = payload[0]
            if isinstance(root, list) and len(root) > 1:
                return root
    return None


def _gemini_rpc_turns(root: list) -> tuple[str, list[dict]]:
    title = ""
    if len(root) > 2 and isinstance(root[2], list) and len(root[2]) > 1 \
            and isinstance(root[2][1], str):
        title = root[2][1]
    turns = root[1] if isinstance(root[1], list) else []
    out: list[dict] = []
    for idx, turn in enumerate(turns):
        if not isinstance(turn, list):
            continue
        ts = ""
        if len(turn) > 4 and isinstance(turn[4], list) and turn[4] \
                and isinstance(turn[4][0], (int, float)):
            ts = turn[4][0]
        # 用户提问：turn[2][0] 是 [text, …] 或字符串
        prompt_parts: list[str] = []
        if len(turn) > 2 and isinstance(turn[2], list) and turn[2]:
            first = turn[2][0]
            if isinstance(first, str):
                prompt_parts.append(first)
            elif isinstance(first, list):
                prompt_parts.extend(x for x in first if isinstance(x, str))
        prompt = _gemini_with_images(
            "\n\n".join(p.strip() for p in prompt_parts if p.strip()),
            _gemini_images(turn[2] if len(turn) > 2 else None))
        if prompt:
            out.append({"id": f"g{idx}u", "role": "human",
                        "text": prompt, "ts": ts})
        # 助手回答：turn[3][0] 是候选列表，每项 [response_id, [text…], …]
        if len(turn) > 3 and isinstance(turn[3], list) and turn[3]:
            cands = turn[3][0]
            chosen = None
            if isinstance(cands, list) and cands:
                wanted = ""
                if isinstance(turn[1], list) and len(turn[1]) > 2:
                    # turn[1] = [conv_id, turn_id, selected_response_id?]
                    for item in reversed(turn[1]):
                        if isinstance(item, str) and item.startswith("rc_"):
                            wanted = item
                            break
                if wanted:
                    chosen = next((c for c in cands if isinstance(c, list)
                                   and c and c[0] == wanted), None)
                if chosen is None:
                    chosen = next((c for c in cands if isinstance(c, list)),
                                  None)
            answer_text = ""
            if isinstance(chosen, list) and len(chosen) > 1:
                body = chosen[1]
                if isinstance(body, str):
                    answer_text = body
                elif isinstance(body, list):
                    answer_text = "\n\n".join(
                        x.strip() for x in body
                        if isinstance(x, str) and x.strip())
            images = _gemini_images(turn[3] if len(turn) > 3 else None)
            answer = _gemini_with_images(answer_text, images)
            if answer:
                out.append({"id": f"g{idx}a", "role": "assistant",
                            "text": answer, "ts": ts})
    return title, out


def _load_gemini(canonical: str, share_id: str) -> dict:
    html = _fetch_text(
        canonical, accept="text/html,application/xhtml+xml,*/*;q=0.8")
    snap = _gemini_snapshot(html)
    if snap:
        meta = snap.get("landingPageMetadata")
        title = _clean_title(meta.get("title") if isinstance(meta, dict) else "")
        messages = _gemini_messages(snap)
        data = snap
    else:
        root = _gemini_rpc_payload(share_id)
        if not root:
            raise UserValueError(
                "import.share_parse_failed",
                "没有在 Gemini 分享页面里找到对话内容（页面格式可能变了）。")
        title, messages = _gemini_rpc_turns(root)
        title = _clean_title(title)
        data = {"rpc": root}
    export = _export_from_messages(messages, title=title,
                                   source_id=share_id, share_id=share_id)
    return {"provider": "gemini", "url": canonical, "share_id": share_id,
            "export": export, "data": data}


# ── 豆包 ──────────────────────────────────────────────────────────────


class _FnArgsCollector(HTMLParser):
    """收集 ``<script data-fn-args="…">`` 的属性值（已做 HTML 实体还原）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.args: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "script":
            return
        for key, value in attrs:
            if str(key).lower() == "data-fn-args" and isinstance(value, str):
                self.args.append(value)


def _find_dict_with_key(obj, key: str, depth: int = 0):
    """递归找含 ``key`` 的 dict；遇到 JSON 字符串（豆包把 loader 数据
    再编码成字符串塞进 routerDataFnArgs）会展开一层继续找。"""
    if depth > 14:
        return None
    if isinstance(obj, dict):
        if key in obj:
            return obj
        for value in obj.values():
            hit = _find_dict_with_key(value, key, depth + 1)
            if hit is not None:
                return hit
    elif isinstance(obj, list):
        for value in obj:
            hit = _find_dict_with_key(value, key, depth + 1)
            if hit is not None:
                return hit
    elif isinstance(obj, str):
        s = obj.strip()
        if key in s and s[:1] in ("{", "["):
            try:
                parsed = json.loads(s)
            except (ValueError, TypeError):
                return None
            return _find_dict_with_key(parsed, key, depth + 1)
    return None


def _doubao_snapshot(html: str) -> tuple[dict, dict] | None:
    collector = _FnArgsCollector()
    try:
        collector.feed(html)
    except Exception:                           # noqa: BLE001
        return None
    for raw in collector.args:
        if "message_snapshot" not in raw and "message_list" not in raw:
            continue
        try:
            arg = json.loads(htmlmod.unescape(raw))
        except (ValueError, TypeError):
            continue
        # 两种常见形状：
        #   [route, key, {data: {share_info, message_snapshot}}]
        #   [route, [{key:"shareInfo", routerDataFnArgs:["{…json…}"]}]]
        holder = _find_dict_with_key(arg, "message_snapshot")
        if holder is None:
            direct = _find_dict_with_key(arg, "message_list")
            if direct is not None:
                holder = {"message_snapshot": direct}
        if holder is None:
            continue
        snap = holder.get("message_snapshot")
        if isinstance(snap, list):
            snap = {"message_list": snap}
        if not isinstance(snap, dict):
            continue
        share_holder = _find_dict_with_key(holder, "share_info")
        share_info = (share_holder.get("share_info")
                      if isinstance(share_holder, dict) else {})
        if not isinstance(share_info, dict):
            share_info = {}
        inner = holder.get("data") if isinstance(holder.get("data"), dict) else {}
        if isinstance(inner.get("share_info"), dict):
            share_info = inner["share_info"]
        if not share_info:
            share_info = (share_holder if isinstance(share_holder, dict)
                          and "share_name" in share_holder else {})
        return snap, share_info
    return None


def _doubao_block_text(block) -> str:
    if not isinstance(block, dict):
        return ""
    texts: list[str] = []
    images: list[str] = []
    for candidate in (block.get("content"), block.get("content_v2")):
        value = candidate
        if isinstance(value, str):
            text = value.strip()
            if text and text[:1] not in ("{", "["):
                # 有些版本直接把纯文本放在 content
                if text not in texts:
                    texts.append(text)
                continue
            try:
                value = json.loads(text)
            except (ValueError, TypeError):
                continue
        if not isinstance(value, dict):
            continue
        tb = value.get("text_block")
        if isinstance(tb, dict) and isinstance(tb.get("text"), str) \
                and tb["text"].strip():
            if tb["text"] not in texts:
                texts.append(tb["text"])
        elif isinstance(value.get("text"), str) and value["text"].strip():
            if value["text"] not in texts:
                texts.append(value["text"])
        # 用户上传的图片：block_type 10052 等，attachments[].image.*.url
        attachments = value.get("attachments")
        if isinstance(attachments, list):
            for att in attachments:
                if not isinstance(att, dict):
                    continue
                image = att.get("image")
                if not isinstance(image, dict):
                    continue
                url = ""
                for key in ("image_ori", "image_preview", "image_thumb"):
                    inner = image.get(key)
                    if isinstance(inner, dict) and isinstance(inner.get("url"), str):
                        url = inner["url"]
                        break
                if not url and isinstance(image.get("url"), str):
                    url = image["url"]
                if url and sharelink._HTTP_RE.match(url):
                    token = f"![图片](asset:{url})"
                    if token not in images:
                        images.append(token)
    parts = [x.strip() for x in texts if x and x.strip()]
    parts.extend(images)
    if parts:
        return "\n\n".join(parts)
    block_type = block.get("block_type")
    if block_type in (10052, 2074):
        return "[图片]"
    if block_type == 10050:
        return "[视频]"
    return ""


def _doubao_message_text(m: dict) -> str:
    raw = m.get("content")
    blocks = None
    if isinstance(raw, str):
        try:
            blocks = json.loads(raw)
        except (ValueError, TypeError):
            blocks = None
    elif isinstance(raw, list):
        blocks = raw
    if not isinstance(blocks, list):
        cb = m.get("content_block")
        if isinstance(cb, str):
            try:
                blocks = json.loads(cb)
            except (ValueError, TypeError):
                blocks = None
        elif isinstance(cb, list):
            blocks = cb
    if not isinstance(blocks, list):
        return ""
    parts = []
    for block in blocks:
        piece = _doubao_block_text(block)
        if piece and piece.strip():
            parts.append(piece.strip())
    return "\n\n".join(parts).strip()


def _doubao_messages(snap: dict) -> list[dict]:
    out: list[dict] = []
    items = [m for m in (snap.get("message_list") or [])
             if isinstance(m, dict)]
    # 按 index 稳定排序（没有 index 的保持原顺序）
    indexed = [(m.get("index"), i, m) for i, m in enumerate(items)]

    def sort_key(item):
        idx, pos, _m = item
        return (idx if isinstance(idx, (int, float)) else pos + 1000000, pos)

    for _idx, _pos, m in sorted(indexed, key=sort_key):
        user_type = m.get("user_type")
        if user_type == 1:
            role = "human"
        elif user_type == 2:
            role = "assistant"
        else:
            raw_role = str(m.get("role") or "").lower()
            role = {"user": "human", "human": "human",
                    "assistant": "assistant", "bot": "assistant"}.get(raw_role)
        if role not in ("human", "assistant"):
            continue
        text = _doubao_message_text(m)
        if not text:
            continue
        out.append({
            "id": str(m.get("message_id") or f"db{len(out)}"),
            "role": role,
            "text": text,
            "ts": m.get("create_time") or "",
        })
    return out


def _load_doubao(canonical: str, share_id: str) -> dict:
    html = _fetch_text(
        canonical, accept="text/html,application/xhtml+xml,*/*;q=0.8")
    parsed = _doubao_snapshot(html)
    if not parsed:
        raise UserValueError(
            "import.share_parse_failed",
            "没有在豆包分享页面里找到对话内容（可能是懒加载分享或页面格式变了）。")
    snap, share_info = parsed
    title = _clean_title(share_info.get("share_name"))
    messages = _doubao_messages(snap)
    export = _export_from_messages(messages, title=title,
                                   source_id=share_id, share_id=share_id)
    return {"provider": "doubao", "url": canonical, "share_id": share_id,
            "export": export, "data": {"snapshot": snap,
                                       "share_info": share_info}}


# ── 对外入口 ──────────────────────────────────────────────────────────


def load_any(raw_url: str) -> dict:
    """识别平台并加载分享内容；返回形状与 ``sharelink.load_share`` 一致。"""
    provider, canonical, share_id = parse_provider_url(raw_url)
    if provider == "chatgpt":
        return sharelink.load_share(canonical)
    if provider == "claude":
        return _load_claude(canonical, share_id)
    if provider == "deepseek":
        return _load_deepseek(canonical, share_id)
    if provider == "gemini":
        return _load_gemini(canonical, share_id)
    if provider == "doubao":
        return _load_doubao(canonical, share_id)
    raise UserValueError(
        "import.share_unsupported",
        "暂不支持这个链接。目前支持 ChatGPT、Claude、Gemini、DeepSeek、"
        "豆包的公开分享链接。")
