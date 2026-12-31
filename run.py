"""启动器 —— 起一个本地服务，然后打开浏览器。

    D:\\Myapps\\Python.3.14.6\\python.exe run.py

为什么第一版用浏览器而不是桌面窗口
----------------------------------
**零第三方依赖。** 本机 PATH 上的 ``python`` 是 Inkscape 自带的、没有 pip；
真正的 Python 是 3.14.6，而这个版本太新，pywebview / pythonnet 未必有安装包。
用标准库 ``http.server`` 就完全没有这个问题 —— 今天就能跑。

而且**这一步不浪费**：界面层是 HTML/CSS/JS，
将来套桌面外壳（pywebview / Electron）时，web/ 里一行都不用改。

⚠ 注意：本机不要敲裸的 ``py`` 或 ``python3`` —— Windows 的 shim 会自动
   下载安装 Python 3.15，把环境搅乱。
"""

from __future__ import annotations

import json
import mimetypes
import os
import secrets
import select
import socket
import sys
import threading
import uuid
import zipfile
from functools import partial
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

#: 路径与日志必须在 api / chat **之前**就位：
#: api 在 import 时会通过 store 算出默认书库路径，之后再改就来不及了。
from book import paths  # noqa: E402

paths.setup_frozen_logging()     # frozen 下接管 stdout/stderr，先于一切输出
paths.prepare_data()             # 迁移旧书库（仅 frozen）并建好数据根

from book import (__version__, api, chat, claude_backup,  # noqa: E402
                  live_files, live_media, runtime, session_backup,
                  startup_window)
from book import license as license_mod  # noqa: E402
from book import plan as plan_mod  # noqa: E402
from book import vision as vision_mod  # noqa: E402
from book.errors import UserValueError  # noqa: E402
from book.errors import payload as error_payload  # noqa: E402
from book.importer import MAX_RAW_BYTES  # noqa: E402
from book.sources.live import check_sid  # noqa: E402

#: 程序资源跟 exe 走（只读）；用户数据落到数据根（可写）。
WEB = paths.bundle_root() / "web"
MEDIA = paths.library_root() / "media"

#: 默认端口。实际值由 ``ACB_PORT`` 或占用情况决定（见 main）。
PORT = runtime.DEFAULT_PORT

#: 允许把书签脚本的结果 POST 进来的站点。写入白名单而不是任意来源：
#: 本地服务对 ``https://evil.example`` 开 CORS，等于把"往书库塞书"的能力
#: 交给所有网页；token 只是第二道锁，不该当唯一防线。
_PASTE_ORIGINS = (
    "doubao.com", "kimi.com", "moonshot.cn", "deepseek.com",
    "chatgpt.com", "chat.openai.com", "claude.ai",
    "yuanbao.tencent.com", "tongyi.aliyun.com", "chat.qwen.ai",
)


def paste_token() -> str:
    """书签脚本用的本地口令，首次使用时生成后存在数据目录。

    为什么不每次启动换一个：书签是用户手动加进浏览器的，token 一变书签
    就失效，而用户不知道该怎么改。存在磁盘上换来的是「加一次，一直能用」。
    它不是密码学意义上的秘密（本机进程都能读），防的是**别的网站**。
    """
    path = paths.library_root() / ".paste-token"
    try:
        tok = path.read_text(encoding="ascii").strip()
        if len(tok) >= 20:
            return tok
    except OSError:
        pass
    tok = secrets.token_urlsafe(24)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(tok, encoding="ascii")
    except OSError:
        pass
    return tok


def import_diag(path: Path) -> str:
    """失败时给用户一行「你的文件长什么样」，随错误一起返回，供一键复制。

    为什么放在报错里
    ----------------
    用户反馈「导入失败」时，我们最缺的不是错误码，而是**他手里的文件结构**：
    单层 zip？2026 新格式的分片 zip（里面还套着一层 zip）？还是裸 json？
    这些东西用户描述不清、我们也没法猜 —— 而它恰好是判断兼容性的全部依据。

    所以失败时顺手把结构摘要成一行，跟着 ``error`` / ``code`` 一起下发。
    前端把它塞进「复制错误信息」的按钮里，用户一贴，我们就能对上号。

    只读文件名和大小，**不解压、不读内容**：几百 MB 的导出也是毫秒级。
    整段包在 try/except 里 —— 排障信息自己出错，绝不能盖掉真正的错误。
    """
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            head = fh.read(4)
    except OSError:
        return ""

    parts = ["size=%d" % size]
    if head[:2] == b"PK":
        parts.append("container=zip")
        try:
            with zipfile.ZipFile(path) as zf:
                infos = zf.infolist()
                shown = [
                    "%s(%d)" % (i.filename, i.file_size) for i in infos[:30]
                ]
                tail = (" +%d more" % (len(infos) - 30)) if len(infos) > 30 else ""
                parts.append("entries=%d: %s%s" % (len(infos), ", ".join(shown), tail))
        except Exception as exc:      # 不是合法 zip / 加密 / 读不动
            parts.append("zip_error=%s" % type(exc).__name__)
    elif head[:1] in (b"{", b"["):
        parts.append("container=json")
    else:
        parts.append("container=unknown head=%s" % head.hex())
    return " ".join(parts)


class Handler(SimpleHTTPRequestHandler):
    """静态文件走 SimpleHTTPRequestHandler，/api/* 走这里。"""

    #: 本次请求是否已经发出流式响应头。一旦为 True，就**不能再**发 JSON
    #: （状态行和头已经发出去了，再发会被当成响应体拼进流里）。
    _stream_started = False

    def __init__(self, *args, directory: str | None = None, **kwargs):
        super().__init__(*args, directory=directory, **kwargs)

    # 安静一点：默认每个请求都打一行，刷屏
    def log_message(self, fmt, *args):
        # frozen（console=False）下 sys.stderr 可能是 None，直接写会崩。
        if "/api/" in (self.path or "") and sys.stderr is not None:
            sys.stderr.write("  api %s\n" % (self.path,))

    def end_headers(self):
        """所有响应都加 no-store。

        这是个本地开发工具，**改了 JS/CSS 立刻就该生效**。而浏览器对 ES 模块
        的缓存很顽固，改完还得记得硬刷新 —— 我因此误判过好几次
        （以为是代码写错了，其实是旧文件还在跑）。开发期不值得为这点性能
        冒这个险。
        """
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _send_json(self, payload, status: int = 200,
                   headers: dict | None = None) -> None:
        # 流式对话发头之后，错误只能是一条 NDJSON 的 error 事件。
        assert not self._stream_started, "流已开始，不能再发 JSON 响应"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    # ── 搜索：逐条 NDJSON ─────────────────────────────────────────
    @staticmethod
    def _search_event(ev) -> dict:
        """把 api.search_events 的元组事件转成可以序列化的 JSON 对象。

        带上书的展示信息（标题/分组/是否未归置），前端才能**边收边建组**，
        不用等最后一帧才知道“这条属于哪本书”。
        """
        kind = ev[0]
        if kind == "hit":
            info, hit = ev[1], ev[2]
            return {
                "type": "hit",
                "book_id": info.get("book_id") or "",
                "book_title": info.get("book_title") or "",
                "group_id": info.get("group_id") or "",
                "group_title": info.get("group_title") or "",
                "unplaced": bool(info.get("unplaced")),
                "n": len(info.get("hits") or []),
                "hit": hit,
            }
        groups, total = ev[1], ev[2]
        return {
            "type": "done",
            "total": total,
            "groups": [{
                "book_id": g.get("book_id") or "",
                "book_title": g.get("book_title") or "",
                "group_id": g.get("group_id") or "",
                "group_title": g.get("group_title") or "",
                "unplaced": bool(g.get("unplaced")),
                "n": len(g.get("hits") or []),
            } for g in groups],
        }

    def _send_search_stream(self, q: str, lang: str = "zh",
                            scope: str = "") -> None:
        """``GET /api/search/stream`` —— 一条命中一行 JSON，写完立刻 flush。

        和对话流共用 ``_write_event`` 的形状（NDJSON、无 Content-Length、
        Connection: close）。**先取第一个事件再发头**：布局/读盘阶段出错时
        还能回一个正常的 JSON 错误，而不是一个空流。
        """
        gen = api.search_events(q, lang=lang,
                                scope=api.parse_search_scope(scope))
        try:
            first = next(gen)
        except StopIteration:
            return self._send_json({"q": q, "groups": [], "total": 0})
        except Exception as e:
            return self._send_error(e, 500, "search.failed")

        self._stream_started = True
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()

        try:
            self._write_event(self._search_event(first))
            for ev in gen:
                self._write_event(self._search_event(ev))
        except (BrokenPipeError, ConnectionResetError):
            return                     # 用户改了搜索词/关了页面：安静收场
        except Exception as e:
            # 头发出去之后只能走事件流；一行 error，前端保留已收到的结果。
            try:
                self._write_event({"type": "error",
                                   "error": str(e) or type(e).__name__,
                                   "code": "search.failed"})
            except OSError:
                pass

    def _paste_origin(self) -> str:
        """请求来源是否在白名单里；是则返回 Origin，否则空串。"""
        origin = self.headers.get("Origin", "") or ""
        host = (urlparse(origin).hostname or "").lower()
        if not host:
            return ""
        for domain in _PASTE_ORIGINS:
            if host == domain or host.endswith("." + domain):
                return origin
        return ""

    # ── 本地接口的统一安全闸门 ────────────────────────────────────
    #
    # 以前是"哪个端点危险，就在那个端点上加一道检查"。退出、授权码都单独
    # 校验过自定义头，但标注 / 编辑 / AI / 设置这些写接口没有统一要求，
    # 留下的是**同一类**缺口，只是还没被利用。这里集中做三件事：
    #
    #   ① Host 必须是 loopback —— 防 DNS rebinding。
    #      攻击页面的 URL 是 evil.example，DNS 解析到 127.0.0.1 后浏览器
    #      仍然发送 `Host: evil.example`。只绑 127.0.0.1 拦不住它。
    #   ② 写请求的 Origin 必须是本应用 —— 防跨站表单 / fetch。
    #      同源请求没有 Origin（老客户端、curl、测试）放行。
    #   ③ 写请求必须是 application/json —— 跨站表单发不出这个 MIME，
    #      会触发 CORS 预检；除书签导入外我们不应答预检，于是被挡在门外。
    #
    # 书签导入是唯一允许的跨源写接口，它另有 X-Recto-Token 和域名白名单。

    _LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

    def _host_ok(self) -> bool:
        raw = (self.headers.get("Host") or "").strip()
        if not raw:
            return False
        try:
            parsed = urlsplit("//" + raw)
            host = (parsed.hostname or "").lower()
            port = parsed.port or 80
        except ValueError:
            return False
        if host not in self._LOOPBACK_HOSTS:
            return False
        return port == int(self.server.server_address[1])

    def _origin_ok(self, path: str) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True                     # 非浏览器 / 同源旧客户端
        if path == "/api/import/paste" and self._paste_origin():
            return True                     # 书签另有 token + 域名白名单
        try:
            parsed = urlsplit(origin)
            host = (parsed.hostname or "").lower()
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            return False
        return (parsed.scheme in ("http", "https")
                and host in self._LOOPBACK_HOSTS
                and port == int(self.server.server_address[1]))

    @staticmethod
    def _is_json_content_type(header: str) -> bool:
        return (header or "").split(";")[0].strip().lower() == "application/json"

    def _guard_api(self, path: str, *, write: bool) -> bool:
        """返回 False 时已经发好 403/415，调用方直接 return。"""
        if not (path.startswith("/api/") or path.startswith("/media/")):
            return True
        if not self._host_ok():
            self._send_json({
                "error": "请求的 Host 不是本机回环地址",
                "code": "http.forbidden_host",
            }, status=403)
            return False
        if not write:
            return True
        if not self._origin_ok(path):
            self._send_json({
                "error": "跨站请求不能调用本地接口",
                "code": "http.forbidden_origin",
            }, status=403)
            return False
        # 原始文件上传和退出接口没有 JSON 请求体，单独放行。
        if path not in ("/api/import", "/api/import/preview", "/api/app/quit"):
            if not self._is_json_content_type(self.headers.get("Content-Type", "")):
                self._send_json({
                    "error": "写接口只接受 application/json",
                    "code": "http.unsupported_media_type",
                }, status=415)
                return False
        return True

    def do_OPTIONS(self):  # noqa: N802
        """只给书签导入开预检；其它端点保持"不支持 OPTIONS"。

        这是有意的：``_app_quit`` 等接口靠"跨站发不出自定义头"当 CSRF
        防线（见 :meth:`_app_quit`）。全局放开 OPTIONS 会把那条防线一起拆掉。
        """
        path = urlparse(self.path).path
        if not self._host_ok():
            return self._send_json({
                "error": "请求的 Host 不是本机回环地址",
                "code": "http.forbidden_host",
            }, status=403)
        if path != "/api/import/paste":
            return self.send_error(501, "OPTIONS not supported")
        origin = self._paste_origin()
        self.send_response(204)
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers", "content-type, x-recto-token")
        self.send_header("Access-Control-Max-Age", "600")
        # Chrome 的 Private Network Access：公网页面访问 127.0.0.1 时，
        # 预检会多问一句，不回这个头就静默失败。
        if self.headers.get("Access-Control-Request-Private-Network") == "true":
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def _send_error(self, exc, status: int, fallback_code: str = "") -> None:
        """错误响应统一出口：始终带 ``error``，尽量带 ``code`` / ``params``。

        前端只认 ``code`` 翻译；没有 code 的旧异常仍显示原来的句子。
        """
        self._send_json(error_payload(exc, fallback_code), status=status)

    @staticmethod
    def _accept_lang(header: str) -> str:
        """``Accept-Language`` → zh / en。只认"首选语言是不是中文"。

        不做 q 值排序：浏览器已经按偏好顺序排好，第一个有语言标签的项就是
        用户最想要的那个。其余语言（法、日……）都落到英文。
        """
        for part in (header or "").split(","):
            tag = part.split(";")[0].strip().lower()
            if not tag or tag == "*":
                continue
            return "zh" if tag.startswith("zh") else "en"
        return "zh"

    def _request_lang(self) -> str:
        """当前请求的界面语言：cookie 优先，其次 Accept-Language，默认 zh。

        语言选择在浏览器 localStorage 里，服务端读不到；``i18n.js`` 每次
        启动/切换时会把它镜像进 ``acb.lang`` cookie。**默认 zh** 是刻意的：
        没有 cookie 的老客户端、脚本和测试行为都不变。
        """
        try:
            jar = SimpleCookie(self.headers.get("Cookie", "") or "")
            morsel = jar.get("acb.lang")
        except Exception:                   # noqa: BLE001 —— 坏 cookie 不该 500
            morsel = None
        if morsel is not None:
            value = (morsel.value or "").strip().lower()
            if value in ("zh", "en"):
                return value
        return self._accept_lang(self.headers.get("Accept-Language", ""))

    # ── 应用自身：状态 / 退出 ────────────────────────────────────

    def _app_status(self, lang: str) -> dict:
        """给排障、第二实例和设置面板看的应用信息。

        刻意**不**调用 ``library_payload()``：它要扫全库（首启时还可能
        预热中），而 status 必须随时秒回。教程 id 用纯函数算，很便宜。
        """
        port = int(self.server.server_address[1])
        return {
            "app": runtime.APP_ID,
            "version": __version__,
            "frozen": paths.is_frozen(),
            "data_home": str(paths.data_home()),
            "library": str(paths.library_root()),
            "first_run": bool(paths.FIRST_RUN),
            "tutorial": {
                "session_id": api.tutorial_session_id(lang),
                "book_id": api.tutorial_book_id(lang),
            },
            "pid": os.getpid(),
            "port": port,
            #: 生成「存进 Recto」书签用（见 web/js/bookmark.js）。
            #: 同源页面读得到，跨站读不到 —— 没开 CORS 就够。
            "paste_token": paste_token(),
            "url": "http://127.0.0.1:%d/" % port,
            "started_at": runtime.STARTED_AT,
            "lang": lang,
        }

    def _app_quit(self) -> None:
        """``POST /api/app/quit`` —— 先回 200，再关服务。

        自定义头 ``X-ACB-Action: quit`` 是 CSRF 防线：跨站表单**无法**
        设置自定义头，带头的 fetch 又会触发 CORS 预检，而本服务不实现
        OPTIONS。没有这一条，任意网页都能用一个隐藏表单关掉用户的程序。

        ``shutdown()`` 必须换线程：它要等 ``serve_forever()`` 退出，
        在本请求线程里调用会自己等自己。
        """
        if self.headers.get("X-ACB-Action") != "quit":
            return self._send_json(
                {"error": "缺少 X-ACB-Action: quit", "code": "app.quit_forbidden"},
                status=403)
        self._send_json({"ok": True})
        threading.Thread(target=self.server.shutdown, name="app-quit",
                         daemon=True).start()

    def _send_media(self, rel: str) -> None:
        """发 library/media 下的图片。

        不能直接用 SimpleHTTPRequestHandler 的 directory —— 它被钉在 web/，
        而图片是用户数据、属于 library/。这里显式做一次**目录穿越检查**：
        解析后的真实路径必须仍在 MEDIA 里面。
        """
        target = (MEDIA / rel).resolve()
        try:
            target.relative_to(MEDIA.resolve())
        except ValueError:
            return self._send_json({"error": "不允许的路径", "code": "media.forbidden"},
                                   status=403)
        if not target.is_file():
            return self._send_json({"error": "没有这张图", "code": "media.missing"},
                                   status=404)

        data = target.read_bytes()
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        # 图片类型只能按扩展名决定，绝不让浏览器自己嗅探出 text/html。
        self.send_header("X-Content-Type-Options", "nosniff")
        # 非图片附件一律当下载（「打开原文件」用它）：强制 attachment，
        # 防止将来某个扩展名被浏览器当成页面执行。文件名可能含中文，
        # 用 RFC 5987 的 filename* 传一份，再给个 ASCII 兜底名。
        if not ctype.startswith("image/"):
            name = target.name
            fallback = "".join(
                ch if ord(ch) < 128 and ch not in '"\\' else "_" for ch in name)
            self.send_header(
                "Content-Disposition",
                'attachment; filename="%s"; filename*=UTF-8\'\'%s'
                % (fallback, quote(name)))
        self.end_headers()
        self.wfile.write(data)

    # ── 书内对话（live） ─────────────────────────────────────────

    @staticmethod
    def _live_record_blocks(sid: str, rec: dict) -> list[dict]:
        """一条刚落盘的记录 → 前端增量渲染用的阅读单元列表。

        和整本渲染保持同一个形状（文字 :0、图片 :1..N，图片在正文流里
        以 ``kind=image`` 出现），所以 ``reader.js`` 不用为增量渲染
        再写一套分支。
        """
        text = rec.get("text") or ""
        shots = rec.get("images") or []
        blocks: list[dict] = []
        if str(text).strip():
            bid = f"{rec['id']}:0"
            blocks.append({
                "block_id": bid,
                "view_block_id": f"{sid[:8]}:{bid}",
                "kind": "text", "role": "human",
                "placement": "prose", "card": "",
                "text": text, "caption": "",
            })
        for n, im in enumerate(shots):
            if not isinstance(im, dict):
                continue
            bid = f"{rec['id']}:{n + 1}"
            blocks.append({
                "block_id": bid,
                "view_block_id": f"{sid[:8]}:{bid}",
                "kind": "image", "role": "human",
                "placement": "card", "card": "image",
                "image_url": f"/media/{sid}/{im['file']}",
                "image_mime": im.get("mime") or "",
                # 纯图消息用文件名当图注 —— 和整本渲染的规则一致。
                "caption": "" if str(text).strip()
                else str(im.get("name") or ""),
                "text": "",
            })
        # 文件接在图片后面 —— 编号规则必须和 live.py 的 _parse 完全一致，
        # 否则增量渲染（刚发完）和重新打开时同一份附件的 block_id 会不同。
        start = len(shots) + 1
        docs = [d for d in (rec.get("files") or []) if isinstance(d, dict)]
        for n, doc in enumerate(docs):
            bid = f"{rec['id']}:{start + n}"
            blocks.append({
                "block_id": bid,
                "view_block_id": f"{sid[:8]}:{bid}",
                "kind": "file", "role": "human",
                "placement": "card", "card": "attachment",
                "file_url": f"/media/{sid}/{doc['file']}",
                "file_name": doc.get("name") or "",
                "file_mime": doc.get("mime") or "",
                "file_size": doc.get("size") or 0,
                "file_text_id": doc.get("text_file") or "",
                "file_chars": doc.get("chars") or 0,
                "file_pages": doc.get("pages") or 0,
                "file_note": doc.get("note") or "",
                "file_truncated": bool(doc.get("truncated")),
                "caption": "" if str(text).strip()
                else str(doc.get("name") or ""),
                "text": "",
            })
        # PDF 页面渲染图排在文件之后，仍然用 image 块（和 live.py 一致）
        next_index = start + len(docs)
        for doc in docs:
            for page in doc.get("page_images") or []:
                if not isinstance(page, dict):
                    continue
                bid = f"{rec['id']}:{next_index}"
                blocks.append({
                    "block_id": bid,
                    "view_block_id": f"{sid[:8]}:{bid}",
                    "kind": "image", "role": "human",
                    "placement": "card", "card": "image",
                    "image_url": f"/media/{sid}/{page['file']}",
                    "image_mime": "image/png",
                    "image_page": page.get("page") or 0,
                    "caption": "", "text": "",
                })
                next_index += 1
        return blocks

    @classmethod
    def _live_turn_payload(cls, live, sid: str, rec: dict) -> dict:
        """刚追加的一轮用户消息 → 前端增量渲染需要的结构。

        chapter 的 ``start_index`` 是**这条消息第一个块**在单元表里的位置。
        一条消息可能有 1 段文字 + N 张图，所以不能再写死 ``len(blocks) - 1``。
        """
        session = live.read_session(sid)
        blocks = cls._live_record_blocks(sid, rec)

        # 人话轮数按**消息 id** 去重：图片块同样是 role=human，
        # 按块数会把发了 3 张图的一轮算成 4 轮。
        human_ids: list[str] = []
        for b in session.blocks:
            if b.role != "human":
                continue
            mid = b.block_id.rsplit(":", 1)[0]
            if not human_ids or human_ids[-1] != mid:
                human_ids.append(mid)

        text = rec.get("text") or ""
        title = chat.chapter_title(text)
        if not title:
            for im in rec.get("images") or []:
                name = str((im or {}).get("name") or "").strip()
                if name:
                    title = chat.chapter_title(name)
                    break
        if not title:
            for doc in rec.get("files") or []:
                name = str((doc or {}).get("name") or "").strip()
                if name:
                    title = chat.chapter_title(name)
                    break

        first_id = blocks[0]["block_id"] if blocks else f"{rec['id']}:0"
        return {
            "session_id": sid,
            "book_id": api.live_book_id(sid),
            "message": {
                "block_id": first_id,
                "view_block_id": f"{sid[:8]}:{first_id}",
                "text": text,
                "role": rec.get("role") or "human",
                "images": [b for b in blocks if b["kind"] == "image"],
                "files": [b for b in blocks if b["kind"] == "file"],
            },
            "blocks": blocks,
            "chapter": {
                "index": max(0, len(human_ids) - 1),
                "title": title,
                "start_index": len(session.blocks) - len(blocks),
                "block_id": first_id,
            },
        }

    def _client_gone(self) -> bool:
        """对端是否已经关闭（FIN）。

        为什么不能只靠 ``BrokenPipeError``：本机 TCP 的发送缓冲会先
        「接受」写进已关闭 socket 的数据，报错可能拖到下一次写 ——
        而一次回答只剩两三个事件时，根本等不到下一次。不主动探一下，
        用户点了停止、关掉页面，回答仍会被完整写进书里。

        ``MSG_PEEK`` 不消费数据；HTTP/1.0 + Connection: close 下，
        请求体早已读完，这里不会抢走任何东西。
        """
        try:
            ready, _, _ = select.select([self.connection], [], [], 0)
            if not ready:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def _write_event(self, event: dict) -> None:
        """NDJSON：一行一个 JSON，写完立刻 flush。

        不设 Content-Length、保持 HTTP/1.0 —— 让浏览器按行读，
        而不是等整个回答结束才一口气吐出来。
        """
        data = json.dumps(event, ensure_ascii=False) + "\n"
        self.wfile.write(data.encode("utf-8"))
        self.wfile.flush()
        if self._client_gone():
            raise ConnectionResetError("客户端已断开")

    def _send_live_reply(self, sid: str, lang: str = "zh",
                         replan: bool = False) -> None:
        """流式生成回答。

        **先取第一个事件再发头**：配置缺失、401、连接失败都发生在
        ``next(gen)`` 里，此时还能回一个正常的 502 JSON。
        一旦发了头，就只剩 NDJSON 的 error 事件这一条路。
        """
        try:
            gen = chat.stream_reply(
                sid, source=api.live_source(), lang=lang,
                media_root=MEDIA,
                vision_status=api.vision_status().get("status"),
                replan=replan,
            )
            first = next(gen)
        except StopIteration:
            return self._send_json(
                {"error": "AI 没有返回任何内容", "code": "chat.no_content"},
                status=502)
        except chat.ChatBusy as e:
            return self._send_error(e, 409)
        except FileNotFoundError as e:
            return self._send_error(e, 404, "live.not_found")
        except Exception as e:      # 配置 / 鉴权 / 网络 —— 计划里统一 502
            # 未授权不是"上游 AI 失败"，别用 502 误导用户去查网络。
            # 图片相关的 4xx 同理：那是用户的输入/设置问题，不是服务器坏了。
            code = str(getattr(e, "err_code", "") or "")
            if code.startswith("license."):
                status = 403
            elif code.startswith("live."):
                status = 400
            else:
                status = 502
            return self._send_error(e, status, "live.reply_failed")

        self._stream_started = True
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()

        try:
            self._write_event(first)
            for event in gen:
                self._write_event(event)
        except (BrokenPipeError, ConnectionResetError):
            pass                    # 客户端关了页面：停止生成，不落盘
        except Exception as e:
            try:
                self._write_event({"type": "error",
                                   **error_payload(e, "live.stream_failed")})
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            # close() 会触发 stream_reply 的 finally：释放 busy，
            # 并关闭上游 urllib 响应。
            gen.close()

    @staticmethod
    def _live_body(body: dict) -> tuple[str, list[dict], list[dict]]:
        """校验请求体，返回 ``(text, 已校验的图片, 已解析的文件)``。

        校验和解析都必须在**落盘之前**完成：宁可整条消息 400，也不要先写
        几张图/几个文件再发现第四个坏了。
        """
        text = body.get("text")
        if text is None:
            text = ""
        if not isinstance(text, str):
            raise UserValueError("live.bad_text", "消息文字必须是字符串")

        cap = api.vision_status()
        no_vision = cap.get("status") == vision_mod.STATUS_NO

        prepared = live_media.validate_images(body.get("images"))
        # 模型不能看图时别渲染 PDF 页面：那些图只能给模型看，存着白占空间。
        docs = live_files.validate_files(body.get("files"),
                                         allow_pages=not no_vision)
        if not text.strip() and not prepared and not docs:
            raise UserValueError("live.empty_message", "消息不能为空")

        if prepared and no_vision:
            model = cap.get("model") or ""
            label = ("「%s」" % model) if model else "当前模型"
            raise UserValueError(
                "live.vision_unsupported",
                "%s不支持图片输入。请在设置里换成支持视觉的模型"
                "（例如 deepseek-flash）。" % label,
                model=model,
            )
        return text, prepared, docs

    @staticmethod
    def _live_save(live, sid: str, text: str, prepared: list[dict],
                   docs: list[dict] | None = None) -> dict:
        """先写附件、再写 JSONL；JSONL 失败就把附件删掉。

        顺序不能反：记录里引用的文件必须已经在盘上，否则书页会短暂
        出现一个 404。反过来，先写附件后写记录失败时，孤立文件不会有人
        引用，清理掉即可。
        """
        msg_id = uuid.uuid4().hex
        written = (live_media.save_images(MEDIA, sid, msg_id, prepared)
                   if prepared else [])
        written_files: list[dict] = []
        try:
            if docs:
                written_files = live_files.save_files(MEDIA, sid, msg_id, docs)
            return live.append_message(sid, "human", text, id=msg_id,
                                       images=written, files=written_files)
        except BaseException:
            live_media.delete_images(MEDIA, sid, written)
            live_files.delete_files(MEDIA, sid, written_files)
            raise

    def _live_new(self, body: dict) -> None:
        try:
            text, prepared, docs = self._live_body(body)
        except UserValueError as e:
            return self._send_error(e, 400)

        mode = body.get("mode") or ""
        if mode not in ("", "chat", "tutor"):
            return self._send_error(UserValueError(
                "live.bad_mode", "未知的对话模式"), 400)
        tutor = mode == "tutor"

        live = api.live_source()
        sid = live.create_session()         # 懒创建：第一条消息才落盘
        try:
            with chat.busy(sid):
                rec = self._live_save(live, sid, text, prepared, docs)
                if tutor:
                    # 计划写失败就退化成普通对话。消息已经保存，不能因为
                    # 计划文件的问题让用户重发一遍。
                    try:
                        plan_mod.create(sid, root=live.root)
                        plan_mod.append_intake(sid, text, root=live.root)
                    except OSError:
                        pass
        except chat.ChatBusy as e:
            return self._send_error(e, 409)
        except UserValueError as e:
            return self._send_error(e, 400)
        except OSError as e:
            return self._send_json(
                {"error": f"保存失败：{e}", "code": "live.save_failed",
                 "params": {"detail": str(e)}}, status=500)
        return self._send_json(self._live_turn_payload(live, sid, rec))

    def _live_message(self, sid: str, body: dict) -> None:
        live = api.live_source()
        if not live.exists(sid):
            # 追加模式会**创建**文件 —— 拼错一个 sid 就凭空多一本书。
            # 在解析/落盘之前就拦住，不留下任何图片文件。
            return self._send_json(
                {"error": "找不到这个对话", "code": "live.not_found"},
                status=404)
        try:
            text, prepared, docs = self._live_body(body)
        except UserValueError as e:
            return self._send_error(e, 400)

        try:
            with chat.busy(sid):
                rec = self._live_save(live, sid, text, prepared, docs)
                # 辅导会话的前 3 条用户消息原样带进上下文；普通会话没有
                # plan 文件，这一步会直接跳过。
                if plan_mod.exists(sid, root=live.root):
                    try:
                        plan_mod.append_intake(sid, text, root=live.root)
                    except OSError:
                        pass
        except chat.ChatBusy as e:
            return self._send_error(e, 409)
        except UserValueError as e:
            return self._send_error(e, 400)
        except OSError as e:
            return self._send_json(
                {"error": f"保存失败：{e}", "code": "live.save_failed",
                 "params": {"detail": str(e)}}, status=500)
        return self._send_json(self._live_turn_payload(live, sid, rec))

    def _live_plan(self, sid: str, body: dict) -> None:
        """``POST /api/live/<sid>/plan`` —— 第一版只支持勾选 / 取消。

        不碰书的内容层：计划在 ``<sid>.plan.json`` 里，书页一个字节都不变。
        写入用 ``plan.set_done`` 的进程锁 + 临时文件替换，两个标签页同时
        勾选也不会写出半截 JSON。
        """
        live = api.live_source()
        if not live.exists(sid):
            return self._send_json(
                {"error": "找不到这个对话", "code": "live.not_found"},
                status=404)

        plan = plan_mod.read(sid, root=live.root)
        if plan is None:
            return self._send_json(
                {"error": "这个对话不是辅导模式", "code": "live.not_tutor"},
                status=404)

        item_id = body.get("item_id")
        if not isinstance(item_id, str) or not item_id.strip():
            return self._send_error(UserValueError(
                "live.bad_plan_item", "请指定要勾选的步骤"), 400)
        done = body.get("done")
        if not isinstance(done, bool):
            return self._send_error(UserValueError(
                "live.bad_plan_done", "done 必须是 true 或 false"), 400)

        updated = plan_mod.set_done(sid, item_id, done, root=live.root)
        if updated is None:
            return self._send_json(
                {"error": "计划里没有这一步", "code": "live.plan_item_missing"},
                status=404)
        return self._send_json({"plan": updated})

    def do_GET(self):  # noqa: N802  （http.server 规定的名字）
        path = urlparse(self.path).path
        lang = self._request_lang()

        if not self._guard_api(path, write=False):
            return

        try:
            if path.startswith("/media/"):
                return self._send_media(path[len("/media/"):])

            # 应用状态：第二实例探测、设置面板、冻结版验证脚本都靠它。
            if path == "/api/app/status":
                return self._send_json(self._app_status(lang))

            # 检查更新：只在设置面板里点按钮时访问外网。
            if path == "/api/app/check-update":
                return self._send_json(api.check_update())

            if path == "/api/library":
                return self._send_json(api.library_payload(lang))

            # AI 服务设置：只回显脱敏后的 key
            if path == "/api/settings":
                return self._send_json(api.settings_payload(lang=lang))

            # Claude Code 会话的本地存档：自动备份状态 / 已备份数量。
            if path == "/api/claude-backup":
                return self._send_json(api.claude_backup_status())

            # 授权状态：只有展示用的字段，绝不回传授权码或签名。
            if path == "/api/license":
                return self._send_json(license_mod.status())

            if path == "/api/annotations/catalog":
                query = parse_qs(urlparse(self.path).query)
                scope = (query.get("scope") or ["shelf"])[0]
                target = (query.get("target") or [""])[0]
                try:
                    return self._send_json(
                        api.annotations_catalog(scope, target, lang=lang))
                except UserValueError as e:
                    return self._send_json(e.as_payload(), status=400)

            if path == "/api/annotations":
                # 带 version：前端保存时回传，后端据此做乐观锁。
                return self._send_json(api.annotations_payload(lang))

            if path == "/api/search":
                qs = parse_qs(urlparse(self.path).query)
                q = qs.get("q", [""])[0]
                scope = qs.get("scope", [""])[0]
                return self._send_json(api.search(
                    q, lang=lang, scope=api.parse_search_scope(scope)))

            # 书架结构搜索：分组 / 书名 / 章节名。
            if path == "/api/shelf/search":
                qs = parse_qs(urlparse(self.path).query)
                q = qs.get("q", [""])[0]
                return self._send_json(api.shelf_search(q, lang=lang))

            # 搜索范围筛选用：分组 → 书 → 章节（只有 id 和标题）。
            if path == "/api/search/scope":
                return self._send_json(api.search_scope_payload(lang))

            # 逐条返回：搜出一条就写出一条，不让界面等全库扫完。
            if path == "/api/search/stream":
                qs = parse_qs(urlparse(self.path).query)
                q = qs.get("q", [""])[0]
                scope = qs.get("scope", [""])[0]
                return self._send_search_stream(q, lang, scope)

            if path == "/api/prices":
                return self._send_json(api.prices_payload())

            if path == "/api/sessions":
                return self._send_json({"sessions": api.list_sessions()})

            # 阅读统一走「书」：一个 id 可能是 AI 布局里的书、旧复合书、
            # 或一整场会话（旧深链）。`/api/session/<sid>` 保持整场会话语义。
            if path.startswith("/api/book/"):
                bid = unquote(path[len("/api/book/"):])
                return self._send_json(api.book_payload(bid, lang))

            if path.startswith("/api/session/"):
                sid = unquote(path.rsplit("/", 1)[-1])
                return self._send_json(api.session_payload(sid, lang))

            # 辅导模式的学习计划。GET 只读；写操作（勾选）走 POST。
            # 普通对话没有 plan.json，同样返回 {"plan": null} —— 前端据此
            # 不渲染面板，而不是把 404 当成错误弹出来。
            if path.startswith("/api/live/"):
                parts = path[len("/api/live/"):].split("/")
                if len(parts) == 2 and parts[1] == "plan":
                    sid = unquote(parts[0])
                    try:
                        check_sid(sid)
                    except ValueError as e:
                        return self._send_error(e, 400, "live.bad_sid")
                    live = api.live_source()
                    if not live.exists(sid):
                        return self._send_json(
                            {"error": "找不到这个对话",
                             "code": "live.not_found"}, status=404)
                    return self._send_json(
                        {"plan": plan_mod.read(sid, root=live.root)})

            if path in ("/", ""):
                self.path = "/index.html"

            return super().do_GET()

        except FileNotFoundError as e:
            # 路径里带着用户点开的那本书 / 那场会话：直接说「找不到这本书：xxx」，
            # 比通用的「文件不存在」有用，英文界面也能拿到 {book} 参数去插值。
            out = error_payload(e, "book.missing_file")
            if path.startswith(("/api/book/", "/api/session/")):
                out["code"] = "book.not_found"
                out.setdefault("params", {})["book"] = unquote(
                    path.rstrip("/").rsplit("/", 1)[-1])
            return self._send_json(out, status=404)
        except Exception as e:  # 开发期：把错误原样吐给前端，别吞掉
            import traceback
            traceback.print_exc()
            detail = f"{type(e).__name__}: {e}"
            out = error_payload(e, "http.internal")
            out.setdefault("params", {})["detail"] = detail
            if not getattr(e, "err_code", ""):
                out["error"] = detail
            return self._send_json(out, status=500)

    def _receive_upload(self):
        """把原始请求体分块写进临时文件。

        返回 ``(tmp, name)``；出现错误时已经发好响应并返回 ``None``。
        调用方负责在 ``finally`` 里删临时文件。

        为什么不走 JSON 体：一份 ChatGPT 导出可以上百 MB，
        ``json.loads`` 一个把文件包成 base64 的请求体会直接把内存翻倍。
        浏览器把 ``File`` 对象直接当 body 发，服务端分块落临时文件，
        内存占用与文件大小无关。

        临时文件名以 ``.incoming-`` 开头 —— ``ImportedSource`` 只认
        32 位十六进制名，永远不会把它当成一本书。
        """
        name = (parse_qs(urlparse(self.path).query).get("name") or [""])[0]
        name = name.replace("\\", "/").rsplit("/", 1)[-1][:255].strip()
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            # 空上传和「传到一半断了」是两件事：共用一个错误码的话，英文界面
            # 会对着一个空文件说「上传中断，文件不完整」。
            self._send_error(
                UserValueError("import.empty_upload", "上传内容为空"),
                400, "import.empty_upload")
            return None
        if n > MAX_RAW_BYTES:
            self._send_json(
                {"error": "文件太大，无法导入", "code": "import.too_big",
                 "params": {"size": n, "limit": MAX_RAW_BYTES}},
                status=413)
            return None

        imports_root = paths.library_root() / "imports"
        imports_root.mkdir(parents=True, exist_ok=True)
        tmp = imports_root / f".incoming-{uuid.uuid4().hex}.part"
        try:
            got = 0
            with tmp.open("wb") as fh:
                while got < n:
                    chunk = self.rfile.read(min(1024 * 1024, n - got))
                    if not chunk:
                        break
                    fh.write(chunk)
                    got += len(chunk)
                fh.flush()
                os.fsync(fh.fileno())
            if got != n:
                raise UserValueError(
                    "import.incomplete",
                    f"上传中断：只收到 {got}/{n} 字节")
        except UserValueError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            self._send_error(exc, 400, "import.failed")
            return None
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            self._send_json(
                {"error": f"写入临时文件失败：{exc}",
                 "code": "import.write_failed"}, status=500)
            return None
        return tmp, name

    @staticmethod
    def _parse_picks(text: str) -> list[int]:
        """``"0-2,5"`` → ``[0,1,2,5]``。看不懂的片段直接忽略。"""
        picks: list[int] = []
        for part in (text or "").split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                left, _, right = part.partition("-")
                try:
                    lo, hi = int(left), int(right)
                except ValueError:
                    continue
                if lo > hi:
                    lo, hi = hi, lo
                picks.extend(range(lo, min(hi, lo + 10000) + 1))
            else:
                try:
                    picks.append(int(part))
                except ValueError:
                    continue
        return picks

    def _import_upload(self, preview: bool = False) -> None:
        """``POST /api/import``（写入）/ ``/api/import/preview``（只看）。

        提交时可以带 ``pick=0-2,5``（只导入勾选的对话）。**一段对话
        写一本书**；续聊更新由 ``source_id`` 自动匹配单对话旧书。
        预览**不落盘**。
        """
        got = self._receive_upload()
        if got is None:
            return
        tmp, name = got
        query = parse_qs(urlparse(self.path).query)
        try:
            if preview:
                return self._send_json(api.import_preview(
                    tmp, name, lang=self._request_lang()))
            picks = None
            if "pick" in query:
                picks = self._parse_picks(query.get("pick", [""])[0])
            return self._send_json(api.import_export(
                tmp, name, picks=picks, lang=self._request_lang()))
        except UserValueError as exc:
            status = 413 if exc.err_code == "import.too_big" else 400
            out = error_payload(exc, "import.failed")
            # 临时文件在 finally 里就删了，诊断必须在这里做。
            diag = import_diag(tmp)
            if diag:
                out["diag"] = diag
            return self._send_json(out, status=status)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _paste_import(self, body) -> None:
        """``POST /api/import/paste`` —— 浏览器书签脚本送来的结构化消息。

        两道闸：来源必须在白名单里（CORS 只会放行这些域名），
        且必须带对 token。跨站页面即使猜中路径，也拿不到 token。
        """
        cors: dict[str, str] = {}
        origin = self._paste_origin()
        if origin:
            cors["Access-Control-Allow-Origin"] = origin
            cors["Vary"] = "Origin"
        token = (self.headers.get("X-Recto-Token") or "").strip()
        if token != paste_token():
            return self._send_json(
                {"error": "书签口令不对，请重新从设置里拖一次书签",
                 "code": "import.paste_forbidden"}, status=403, headers=cors)
        if not isinstance(body, dict):
            return self._send_json(
                {"error": "请求体必须是 JSON 对象",
                 "code": "import.paste_bad_payload"}, status=400, headers=cors)
        try:
            result = api.import_paste(body, lang=self._request_lang())
        except UserValueError as exc:
            return self._send_json(exc.as_payload(), status=400, headers=cors)
        return self._send_json(result, headers=cors)

    def _share_import(self, body, *, preview: bool) -> None:
        """``POST /api/import/share`` / ``…/share/preview`` —— 抓 ChatGPT 分享链接。

        请求体是 JSON ``{url, picks?}``（和上传接口不同，不是原始字节）。
        抓页面在服务端做：页面里的图片也要由服务端下载落地。
        """
        if not isinstance(body, dict):
            return self._send_json(
                {"error": "请求体必须是 JSON 对象",
                 "code": "import.share_bad_payload"}, status=400)
        try:
            if preview:
                return self._send_json(api.import_share_preview(
                    body, lang=self._request_lang()))
            picks = body.get("picks")
            if picks is not None and not isinstance(picks, list):
                return self._send_json(
                    {"error": "picks 必须是数组",
                     "code": "import.share_bad_payload"}, status=400)
            return self._send_json(api.import_share(
                body, lang=self._request_lang()))
        except UserValueError as exc:
            return self._send_json(exc.as_payload(), status=400)

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        self._stream_started = False
        # 在读请求体、写任何文件之前先过统一闸门。
        if not self._guard_api(path, write=True):
            return
        try:
            # 退出不需要请求体，也必须在 JSON 解析之前 —— 前端不保证发 {}。
            if path == "/api/app/quit":
                return self._app_quit()

            # 上传必须在 JSON 解析**之前**分叉：这里读的是原始字节。
            if path == "/api/import/preview":
                return self._import_upload(preview=True)
            if path == "/api/import":
                return self._import_upload()

            n = int(self.headers.get("Content-Length") or 0)

            # 书内对话的请求体里可能带 base64 图片/文件 —— 在**读进内存之前**
            # 按 Content-Length 拦住。文件的上限比图片高，取两者较大的那个。
            limit = max(live_media.MAX_REQUEST_BYTES,
                        live_files.MAX_FILES_REQUEST_BYTES)
            if path.startswith("/api/live/") and n > limit:
                return self._send_json(
                    {"error": "这一条消息太大了（附件太多或太大）",
                     "code": "live.body_too_big",
                     "params": {"size": n, "limit": limit}},
                    status=413)
            if path == "/api/import/image" and n > 10 * 1024 * 1024:
                return self._send_json(
                    {"error": "补图请求太大了。",
                     "code": "import.image_too_big",
                     "params": {"size": n, "limit": 10 * 1024 * 1024}},
                    status=413)

            raw = self.rfile.read(n) if n else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                return self._send_json(
                    {"error": "请求体不是合法的 UTF-8 JSON",
                     "code": "http.bad_json"}, status=400)

            # AI 的回答语言跟着界面走。POST 端点也要解析 —— 只给 GET 解析
            # 的话，英文界面里的 Ask AI / 书内对话仍会拿到中文提示词。
            lang = self._request_lang()

            # 设置保存与连接测试。body 里可能有 API key —— 不要写日志。
            if path == "/api/settings":
                try:
                    return self._send_json(api.save_settings(body))
                except api.SettingsError as e:
                    return self._send_json(e.as_payload(), status=400)

            # ── Claude Code 会话存档 ─────────────────────────────
            if path == "/api/claude-backup":
                auto = body.get("auto_backup") if isinstance(body, dict) else None
                try:
                    return self._send_json(api.set_claude_backup(auto))
                except UserValueError as e:
                    return self._send_json(e.as_payload(), status=400)

            if path == "/api/claude-backup/run":
                return self._send_json(api.run_claude_backup())

            if path == "/api/claude-backup/pin":
                ids = body.get("session_ids") if isinstance(body, dict) else None
                try:
                    return self._send_json(api.pin_claude_backup(ids))
                except UserValueError as e:
                    return self._send_json(e.as_payload(), status=400)

            if path == "/api/settings/test":
                # 预期失败（key 错、地址错、超时）也返回 200 + ok:false，
                # 让前端把错误原文显示出来，而不是当成服务器崩溃。
                return self._send_json(api.test_settings(body))

            if path == "/api/prices/refresh":
                # 联网下载公开价目，可能慢（几十秒）。失败同样是 200 +
                # ok:false —— 这是"这次没刷新成"，不是服务器坏了。
                return self._send_json(api.refresh_prices())

            # ── 授权码 ────────────────────────────────────────────
            # 激活 / 移除都要求自定义头，理由和 /api/app/quit 一样：
            # 跨站表单无法设置自定义头。没有它，任意网页都能悄悄把用户
            # 已经激活的授权覆盖成另一张码（或清掉）。
            if path == "/api/license/activate":
                if self.headers.get("X-ACB-Action") != "license":
                    return self._send_json(
                        {"error": "缺少 X-ACB-Action: license",
                         "code": "license.forbidden"}, status=403)
                code = body.get("code") if isinstance(body, dict) else None
                if not isinstance(code, str):
                    return self._send_json(
                        {"error": "需要 {code: \"<授权码>\"}",
                         "code": "license.bad_format"}, status=400)
                try:
                    return self._send_json(
                        {"ok": True, "license": license_mod.activate(code)})
                except UserValueError as e:
                    # 码无效/过期/格式错：200 + ok:false，和「测试连接」「刷新
                    # 价目」一致 —— 坏的是用户输入，不是服务器。带上当前
                    # 真实状态：已激活的用户贴错码时，旧授权不应被说成没了。
                    return self._send_json(
                        {"ok": False, "license": license_mod.status(),
                         **e.as_payload()})

            if path == "/api/license/deactivate":
                if self.headers.get("X-ACB-Action") != "license":
                    return self._send_json(
                        {"error": "缺少 X-ACB-Action: license",
                         "code": "license.forbidden"}, status=403)
                try:
                    return self._send_json(
                        {"ok": True, "license": license_mod.deactivate()})
                except UserValueError as e:
                    return self._send_json(e.as_payload(), status=400)

            if path == "/api/annotations":
                items = body.get("annotations")
                book = (body.get("book") or "").strip()
                if not isinstance(items, list):
                    return self._send_json(
                        {"error": "需要 {annotations: [...]}",
                         "code": "ann.bad_payload"}, status=400)
                # `book` 必填：后端按书合并。少了它就只能整批覆盖，
                # 而那正是 2026-10-17 把其他书标注抹掉的写法。
                if not book:
                    return self._send_json(
                        {"error": "需要 book（按书合并，避免覆盖其他书的标注）",
                         "code": "ann.need_book"},
                        status=400)
                try:
                    return self._send_json(api.put_annotations(
                        items, book, body.get("base_version") or ""))
                except api.AnnotationConflict as e:
                    # 409：别人已经写过了。前端应当重拉 → 重放，而不是覆盖。
                    return self._send_json(
                        {"error": "标注已被其他窗口修改", "code": "ann.conflict",
                         "version": e.version},
                        status=409)
                except ValueError as e:
                    # 典型：book 是 `b-…` 视图 id。绝不把标注存到视图上。
                    return self._send_error(e, 400, "ann.invalid")

            # 书签脚本 / 粘贴导入：消息已经切好，直接落成书。
            # 跨源请求带自定义头 X-Recto-Token，所以浏览器会先发 OPTIONS。
            if path == "/api/import/paste":
                return self._paste_import(body)

            # ChatGPT 公开分享链接导入（预览不落盘 / 写入落成书）。
            if path in ("/api/import/share/preview", "/api/import/share"):
                return self._share_import(body, preview=path.endswith("/preview"))

            # 给导入书里的 AsyncImage 补一张本地图片。
            if path == "/api/import/image":
                try:
                    return self._send_json(api.set_imported_image(
                        str(body.get("block_id") or ""),
                        occurrence=body.get("occurrence"),
                        query=str(body.get("query") or ""),
                        data_b64=str(body.get("data") or "")))
                except UserValueError as exc:
                    if exc.err_code == "import.image_too_big":
                        status = 413
                    elif exc.err_code == "import.write_failed":
                        status = 500
                    else:
                        status = 400
                    return self._send_json(exc.as_payload(), status=status)

            # 删除导入的书：只删应用内副本，不碰原始导出文件与标注。
            if path == "/api/import/delete":
                try:
                    return self._send_json(api.delete_import(
                        str(body.get("session_id") or "")))
                except ValueError as e:
                    return self._send_error(e, 400, "import.not_found")

            # 改名 / 删除（只写 overrides.json，不碰源会话与标注）
            if path == "/api/edit":
                result = api.edit(body, lang=lang)
                return self._send_json(result, status=400 if result.get("error") else 200)

            if path == "/api/ai/ask":
                return self._send_json(api.ai_ask(
                    body.get("text", ""),
                    body.get("messages") or [],
                    body.get("question", ""),
                    body.get("context", ""),
                    lang=lang,
                    images=body.get("images") or [],
                ))

            # AI 重新分章：每场单独 try/except，逐场失败放在 results 里，
            # 所以接口本身仍返回 200（部分成功也是成功）。
            if path == "/api/ai/rechapter":
                try:
                    result = api.ai_rechapter(
                        str(body.get("book_id") or ""),
                        str(body.get("session_id") or ""),
                        lang=lang,
                        rename_title=bool(body.get("rename_title")))
                except (ValueError, OSError) as e:
                    if isinstance(e, FileNotFoundError):
                        # 书 id 打错时别把它塞进 {detail} —— 那是一句中文，
                        # 英文界面会变成「Re-chaptering failed: 找不到会话 …」。
                        out = {"error": str(e), "code": "book.not_found",
                               "params": {"book": str(
                                   body.get("book_id")
                                   or body.get("session_id") or "")}}
                    else:
                        out = error_payload(e, "rechapter.failed")
                        out.setdefault("params", {})["detail"] = str(e)
                    return self._send_json(out, status=400)
                return self._send_json(result)

            # AI 归置：只决定「书在哪个分组」。
            #   /api/ai/organize        → 调一次 AI，返回建议（不落盘）
            #   /api/ai/organize/apply  → 应用用户复核过的建议（不调 AI）
            if path == "/api/ai/organize":
                try:
                    result = api.ai_organize_plan(
                        str(body.get("group_id") or ""), lang=lang,
                        # 不带 = 沿用上次保存的分类维度 / 新建开关。
                        dimension=body.get("dimension"),
                        allow_new=body.get("allow_new"))
                except (ValueError, OSError) as e:
                    out = error_payload(e, "organize.failed")
                    out.setdefault("params", {})["detail"] = str(e)
                    return self._send_json(out, status=400)
                return self._send_json(result)

            if path == "/api/ai/organize/apply":
                try:
                    result = api.ai_organize_apply(
                        str(body.get("group_id") or ""),
                        body.get("assignments") or [],
                        lang=lang)
                except (ValueError, OSError) as e:
                    out = error_payload(e, "organize.failed")
                    out.setdefault("params", {})["detail"] = str(e)
                    return self._send_json(out, status=400)
                return self._send_json(result)

            # ── 书内对话 ──────────────────────────────────────────
            # 懒创建：第一条消息才生成会话 id 并落盘。
            if path == "/api/live/new":
                return self._live_new(body)

            if path.startswith("/api/live/"):
                rest = path[len("/api/live/"):]
                parts = rest.split("/")
                if len(parts) == 2 and parts[1] in ("message", "reply", "plan"):
                    sid = unquote(parts[0])
                    try:
                        check_sid(sid)
                    except ValueError as e:
                        return self._send_error(e, 400, "live.bad_sid")
                    if parts[1] == "reply":
                        replan = (body.get("replan", False)
                                  if isinstance(body, dict) else False)
                        if not isinstance(replan, bool):
                            return self._send_error(UserValueError(
                                "live.bad_replan",
                                "replan 必须是 true 或 false"), 400)
                        return self._send_live_reply(sid, lang, replan=replan)
                    if parts[1] == "plan":
                        return self._live_plan(sid, body)
                    return self._live_message(sid, body)

            return self._send_json(
                {"error": "没有这个接口", "code": "http.unknown_endpoint"}, status=404)

        except Exception as e:
            import traceback
            traceback.print_exc()
            if self._stream_started:
                # 头已经发出去了，不能再拼一个 JSON 响应。能做的就是断开，
                # 让前端按「流意外结束」处理。
                return
            detail = f"{type(e).__name__}: {e}"
            out = error_payload(e, "http.internal")
            out.setdefault("params", {})["detail"] = detail
            if not getattr(e, "err_code", ""):
                out["error"] = detail
            return self._send_json(out, status=500)


def _warm_library() -> None:
    """启动时先把书架算好。

    第一次 `/api/library` 要为 80 MB 会话记录做一次解析（本机约 0.6 秒），
    这段时间浏览器自己启动也正好在忙。所以在开窗口的**同时**预热，
    等预热结束后才调 `webbrowser.open` —— 用户看到的第一个书架就是热的。

    失败不能挡住开窗口：预热只是优化，真出错了让页面自己去请求并显示错误。
    """
    try:
        api.library_payload()
    except Exception:
        import traceback
        traceback.print_exc()


class _Server(ThreadingHTTPServer):
    """本应用的 HTTP 服务。

    为什么关掉 SO_REUSEADDR
    ----------------------
    Windows 的 SO_REUSEADDR 语义和 Unix 不同：它允许**两个进程绑同一个
    端口**（Unix 上只允许复用 TIME_WAIT）。python 的 HTTPServer 默认打开
    它，于是「8765 被占用」根本不会抛 OSError —— 第二个实例会静默绑上
    同一个端口，请求随机落到其中一个进程，两个进程各写各的 runtime.json。
    socketserver 在 __init__ 里就 setsockopt 了，所以必须在**子类属性**上
    关掉，而不是事后改。

    SO_EXCLUSIVEADDRUSE 再补一层：防止别人用 SO_REUSEADDR 抢走我们的
    端口（Windows 上的端口劫持就是这么来的）。
    """

    allow_reuse_address = False

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(
                socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class _AlreadyRunning(Exception):
    """端口上已经是本应用（多半是没有互斥量的旧版本）。"""

    def __init__(self, url: str) -> None:
        super().__init__(url)
        self.url = url


def _bind(handler, preferred: int):
    """先试首选端口；被别的程序占了就退回系统分配的空闲端口。

    返回 ``(server, port)``。**只有**确认端口上是本应用时才抛
    ``_AlreadyRunning`` —— 探测失败不等于"被我们占了"，那种情况
    必须换端口启动，而不是假装已有实例。
    """
    try:
        return _Server(("127.0.0.1", preferred), handler), preferred
    except OSError as e:
        info = runtime.probe(preferred)
        if info:
            raise _AlreadyRunning(
                str(info.get("url") or "http://127.0.0.1:%d/" % preferred)) from e
        print(f"端口 {preferred} 被其他程序占用，改用空闲端口。")
        server = _Server(("127.0.0.1", 0), handler)
        return server, int(server.server_address[1])


def main() -> int:
    preferred = runtime.preferred_port()

    # ── 单实例 ───────────────────────────────────────────────────
    # 互斥量比 HTTP 服务先就位，所以第二个实例可能落在"进程活着、
    # 端口还没监听"的几毫秒窗口里 —— wait_for_running 会等一会儿。
    if not runtime.acquire_single_instance():
        url = runtime.wait_for_running(preferred)
        if url:
            print(f"已经在运行：{url}")
            runtime.open_browser(url)
            return 0
        msg = (f"另一个「Recto」进程正在运行，但端口 {preferred} 没有响应。\n"
               "请先在任务管理器里结束它，然后重新启动。")
        print(msg)
        runtime.fatal_dialog("Recto", msg)
        return 1

    handler = partial(Handler, directory=str(WEB))
    try:
        server, port = _bind(handler, preferred)
    except _AlreadyRunning as e:
        print(f"已经在运行：{e.url}")
        runtime.open_browser(e.url)
        return 0

    url = f"http://127.0.0.1:{port}/"
    runtime.write_runtime(port, url)

    warm = threading.Thread(target=_warm_library, name="warm-library", daemon=True)
    warm.start()

    # AI 会话存档：默认开启。后台跑，不挡首屏；状态文件里
    # configured=false 时前端还会问用户一次。Claude 用原来的专用存档，
    # Kimi / Gemini / DeepSeek 走通用的 session_backup。
    def _auto_backup_all() -> None:
        # 等书架预热完再扫描/复制会话文件：备份会和预热同时读几百 MB 的
        # 会话目录，两个线程抢磁盘只会把用户等的首屏拖慢。备份本身就在
        # 后台，晚几秒开始不影响任何界面。
        try:
            warm.join()
        except RuntimeError:
            pass
        try:
            claude_backup.auto_run()
        finally:
            try:
                if claude_backup.effective_auto():
                    session_backup.run_incremental()
            except OSError:
                pass

    backup = threading.Thread(target=_auto_backup_all,
                              name="session-backup", daemon=True)
    backup.start()

    print("─" * 52)
    print("  Recto")
    print(f"  {url}")
    print("  Ctrl+C 停止")
    print("─" * 52)

    try:
        if startup_window.enabled():
            # 冻结版：窗口必须在主线程（Windows 上 Tk 的硬性要求），所以
            # 服务得挪到后台线程 —— 完整线程模型见 startup_window 模块文档。
            startup_window.run(server, url, warm)
        else:
            def open_when_ready() -> None:
                warm.join()          # 预热完成后才开窗口（通常只等几百毫秒）
                runtime.open_browser(url)

            timer = threading.Timer(0.6, open_when_ready)
            timer.daemon = True          # Ctrl+C 时不要为一个定时器拖着不退出
            timer.start()
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print("\n已停止。")
    finally:
        server.server_close()
        runtime.clear_runtime()      # 只删自己写的那份
        runtime.release_single_instance()
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:           # noqa: BLE001 —— 启动期崩溃要能被看见
        import traceback
        traceback.print_exc()
        # 启动期还读不到界面语言（语言存在浏览器的 localStorage 里），
        # 所以这句弹窗文案中英并列，两种用户都能看懂。
        runtime.fatal_dialog(
            "Recto 启动失败 / Recto failed to start",
            f"{type(e).__name__}: {e}\n\n"
            f"详细信息见日志 / See the log for details:\n"
            f"{paths.data_home() / 'logs' / 'app.log'}")
        code = 1
    raise SystemExit(code)
