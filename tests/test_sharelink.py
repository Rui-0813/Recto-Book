"""ChatGPT 分享链接导入的测试 —— 不联网、不碰真实书库。

覆盖：
    1. URL 校验（分享链接 / 老域名 / 私有 /c/ 链接 / 其它站点）
    2. 现代 turbo-stream 页面解析（含多段 enqueue、图片、附件、隐藏消息）
    3. 老式 __NEXT_DATA__ 页面解析
    4. 预览不落盘；导入落盘成书；重复导入 duplicate；续聊更新
    5. 图片下载落地成 /media/...；下载失败退回缺图占位
    6. HTTP 端点 /api/import/share/preview 与 /api/import/share

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_sharelink.py
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

import run  # noqa: E402
from book import api, importer, sharelink  # noqa: E402
from book.errors import UserValueError  # noqa: E402
from book.sources.imported import ImportedSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def expect_error(code: str, label: str, fn) -> None:
    try:
        fn()
    except UserValueError as exc:
        check(exc.err_code == code, label, f"code={exc.err_code}")
    except Exception as exc:                       # noqa: BLE001
        check(False, label, f"{type(exc).__name__}: {exc}")
    else:
        check(False, label, "没有抛错")


# ── 测试夹具 ──────────────────────────────────────────────────────────

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
IMG_URL = "https://files.oaiusercontent.com/file-img-abc?se=2026&sig=xyz"
TOOL_IMG_URL = "https://files.oaiusercontent.com/file-tool-img?se=2026&sig=uvw"


def turbo_encode(root) -> list:
    """把 JSON 结构编码成 turbo-stream 的扁平 values 数组（测试夹具用）。"""
    values: list = []

    def add(value):
        idx = len(values)
        values.append(None)
        if isinstance(value, dict):
            values[idx] = {str(k): add(v) for k, v in value.items()}
        elif isinstance(value, list):
            values[idx] = [add(item) for item in value]
        else:
            values[idx] = value
        return idx

    add(root)
    return values


def modern_html(data: dict, chunks: int = 2) -> str:
    root = {"loaderData": {
        "routes/share.$shareId.($action)": {
            "serverResponse": {"type": "data", "data": data},
            "sharedConversationId": "shared-1",
        },
    }}
    stream = json.dumps(turbo_encode(root), ensure_ascii=False)
    step = max(1, len(stream) // max(1, chunks))
    parts = [stream[i:i + step] for i in range(0, len(stream), step)]
    calls = "".join(
        "window.__reactRouterContext.streamController.enqueue("
        + json.dumps(part, ensure_ascii=False) + ");"
        for part in parts)
    return ("<!doctype html><html><head><title>ChatGPT</title></head>"
            f"<body><div id=\"__next\"></div><script>{calls}</script>"
            "</body></html>")


def make_msg(role: str, parts, ts: float, *, ctype: str = "text",
             hidden: bool = False, attachments=None) -> dict:
    metadata = {"is_visually_hidden_from_conversation": hidden}
    if attachments is not None:
        metadata["attachments"] = attachments
    return {
        "id": f"m-{role}-{ts}",
        "author": {"role": role, "name": None},
        "create_time": ts,
        "content": {"content_type": ctype, "parts": parts},
        "metadata": metadata,
        "recipient": "all",
        "channel": "final",
    }


def sample_data(extra_tail: bool = False) -> dict:
    mapping = {
        "root": {"id": "root", "parent": None, "children": ["u1"],
                 "message": None},
        "u1": {"id": "u1", "parent": "root", "children": ["a1"],
               "message": make_msg("user", ["什么是 Recto？"], 100.5)},
        "a1": {"id": "a1", "parent": "u1", "children": ["h1"],
               "message": make_msg(
                   "assistant",
                   ["\ue200cite\ue202turn0search0\ue201这是回答。\ue203重点\ue204"],
                   101.5)},
        "h1": {"id": "h1", "parent": "a1", "children": ["u2"],
               "message": make_msg("assistant", ["内部隐藏内容"], 102.5,
                                   hidden=True)},
        "u2": {"id": "u2", "parent": "h1", "children": ["t1"],
               "message": make_msg(
                   "user", [
                       "看这张图",
                       {"content_type": "image_asset_pointer",
                        "asset_pointer": "file-service://file-abc"},
                   ], 103.5, ctype="multimodal_text",
                   attachments=[{
                       "id": "file-abc", "mime_type": "image/png",
                       "name": "cat.png", "download_url": IMG_URL,
                   }])},
        "t1": {"id": "t1", "parent": "u2", "children": ["a2"],
               "message": make_msg(
                   "tool", [{"content_type": "image_asset_pointer",
                             "asset_pointer": TOOL_IMG_URL}], 104.5,
                   ctype="multimodal_text")},
        "a2": {"id": "a2", "parent": "t1", "children": [],
               "message": make_msg("assistant", ["图里是猫。"], 105.5)},
    }
    if extra_tail:
        mapping["a2"]["children"] = ["u3"]
        mapping["u3"] = {"id": "u3", "parent": "a2", "children": [],
                         "message": make_msg("user", ["追加的一问"], 106.5)}
        mapping["a2"]["message"] = make_msg("assistant", ["图里是猫。"], 105.5)
    return {
        "title": "分享测试对话",
        "conversation_id": "11111111-2222-3333-4444-555555555555",
        "current_node": "u3" if extra_tail else "a2",
        "mapping": mapping,
    }


def legacy_html(data: dict) -> str:
    payload = {"props": {"pageProps": {
        "serverResponse": {"type": "data", "data": data},
    }}}
    return ("<html><body><script id=\"__NEXT_DATA__\" "
            "type=\"application/json\">"
            + json.dumps(payload, ensure_ascii=False)
            + "</script></body></html>")


# ── 测试 ──────────────────────────────────────────────────────────────


def test_urls() -> None:
    print("── 1. 分享链接校验 ────────────────────────────────")
    url, sid = sharelink.parse_share_url(
        "https://chatgpt.com/share/11111111-2222-3333-4444-555555555555?utm=x")
    check(url == "https://chatgpt.com/share/11111111-2222-3333-4444-555555555555"
          and sid.startswith("11111111"), "去掉查询参数、规范成 chatgpt.com")
    url2, _ = sharelink.parse_share_url(
        "chatgpt.com/share/11111111-2222-3333-4444-555555555555")
    check(url2.startswith("https://chatgpt.com/share/"), "不带 https:// 也能认")
    url3, _ = sharelink.parse_share_url(
        "https://chat.openai.com/share/11111111-2222-3333-4444-555555555555/")
    check(url3.startswith("https://chatgpt.com/share/"), "老域名与尾斜杠归一")
    url4, _ = sharelink.parse_share_url(
        "https://chatgpt.com/share/e/11111111-2222-3333-4444-555555555555")
    check("/share/e/" in url4, "/share/e/ 形式也接受")
    expect_error("import.share_private", "私有 /c/ 链接明确提示",
                 lambda: sharelink.parse_share_url(
                     "https://chatgpt.com/c/11111111-2222"))
    expect_error("import.share_bad_url", "其它网站被拒绝",
                 lambda: sharelink.parse_share_url(
                     "https://evil.example/share/11111111-2222"))
    expect_error("import.share_bad_url", "非分享路径被拒绝",
                 lambda: sharelink.parse_share_url(
                     "https://chatgpt.com/"))
    expect_error("import.share_bad_url", "空链接被拒绝",
                 lambda: sharelink.parse_share_url("   "))


def test_modern() -> None:
    print("\n── 2. 现代 turbo-stream 页面 ──────────────────────")
    html = modern_html(sample_data())
    data = sharelink.parse_html(html)
    export = sharelink.to_export(data, "share-1")
    check(export["title"] == "分享测试对话", "标题正确")
    check(export["conversation_id"]
          == "11111111-2222-3333-4444-555555555555", "会话 id 保留")

    parsed = importer.parse_export(sharelink.export_bytes(export),
                                   "share-test.json", with_assets=True)
    conv = parsed["conversations"][0]
    msgs = conv["messages"]
    roles = [m["role"] for m in msgs]
    check(roles == ["human", "assistant", "human", "assistant"],
          "隐藏消息被跳过、工具消息不单独成条", str(roles))
    check(msgs[1]["text"] == "这是回答。重点",
          "引用控制字符被清理", repr(msgs[1]["text"]))
    check(msgs[2]["text"].startswith("看这张图")
          and f"![图片](asset:{IMG_URL})" in msgs[2]["text"],
          "附件 URL 映射到正文图片 token", msgs[2]["text"])
    check(f"![图片](asset:{TOOL_IMG_URL})" in msgs[3]["text"],
          "工具节点图片挂到下一句助手消息", msgs[3]["text"])
    check(conv["source_id"] == export["conversation_id"],
          "source_id 用会话 id（能和导出包互相识别）")


def test_legacy() -> None:
    print("\n── 3. 老式 __NEXT_DATA__ 页面 ─────────────────────")
    html = legacy_html(sample_data())
    data = sharelink.parse_html(html)
    export = sharelink.to_export(data, "share-2")
    parsed = importer.parse_export(sharelink.export_bytes(export),
                                   "share-legacy.json")
    check(len(parsed["conversations"]) == 1
          and len(parsed["conversations"][0]["messages"]) == 4,
          "老页面同样解出 4 条消息")
    expect_error("import.share_parse_failed", "没有数据的页面报解析失败",
                 lambda: sharelink.parse_html("<html><body>nope</body></html>"))


def octane_html() -> str:
    share_id = "aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb"
    conv = {
        "title": "Octane 分享",
        "sharedSource": {"id": share_id, "kind": "conversation"},
        "messages": [
            {"id": "u1", "role": "user", "content": "画一张猫"},
            {
                "id": "a1", "role": "assistant", "content": "",
                "publicGeneratedImages": [{
                    "partIndex": 0, "width": 1024, "height": 1024,
                    "file": {"fileId": "file-cat01",
                             "messageId": "a1",
                             "publicShareId": share_id},
                }],
            },
            {"id": "a2", "role": "assistant",
             "content": "Here is a cat.",
             "source": {"markdown": "Here is a cat."}},
        ],
    }
    web = {"conversation": conv}
    return ("<html><body><script id=\"__WEB_MOBILE_DATA__\" "
            "type=\"application/json\">"
            + json.dumps(web, ensure_ascii=False)
            + "</script></body></html>")


def test_octane() -> None:
    print("\n── 3b. 新版 Octane 页面 ───────────────────────────")
    share_id = "aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb"
    html = octane_html()
    data = sharelink.parse_html(html, share_id)
    export = sharelink.to_export(data, share_id)
    parsed = importer.parse_export(sharelink.export_bytes(export),
                                   "share-octane.json")
    conv = parsed["conversations"][0]
    msgs = conv["messages"]
    check(parsed["title"] == "Octane 分享"
          and conv["source_id"] == share_id,
          "Octane 标题与会话 id 正确")
    check([m["role"] for m in msgs] == ["human", "assistant", "assistant"],
          "Octane 保留用户/助手消息", str([m["role"] for m in msgs]))
    img_url = ("https://chatgpt.com/backend-anon/share/" + share_id
               + "/file/file-cat01")
    check(any(f"![图片](asset:{img_url})" in m["text"] for m in msgs),
          "Octane 生成图转成 asset token", msgs[1]["text"])
    check(sharelink.collect_image_urls(export) == [img_url],
          "生成图地址被收进图片清单")

    # 只有 transcript rows 时也能兜底。
    rows = {"rows": [
        {"key": "r0", "frame": {"role": "user", "text": "问"},
         "source": {}},
        {"key": "r1", "frame": {"role": "assistant"},
         "source": {"markdown": "答"}},
    ]}
    tr_html = ("<html><body><script id=\"octane-conversation-transcript\" "
               "type=\"application/json\">"
               + json.dumps(rows, ensure_ascii=False)
               + "</script></body></html>")
    tr = sharelink.parse_html(tr_html, share_id)
    tr_parsed = importer.parse_export(
        sharelink.export_bytes(sharelink.to_export(tr, share_id)), "x.json")
    check(tr_parsed["conversations"][0]["messages"][1]["text"] == "答",
          "transcript rows 兜底解析")

    # 带搜索/交互组件（DIL）的回答：source.markdown 是空串，正文在
    # fallbackMarkdown / content 里 —— 2026-12-28 真实链接踩到的坑。
    rich = {"conversation": {
        "title": "富回答",
        "sharedSource": {"id": share_id, "kind": "conversation"},
        "messages": [
            {"id": "u1", "role": "user", "content": "总结一下"},
            {"id": "a1", "role": "assistant", "content": "",
             "source": {"markdown": "", "dil": {
                 "fallbackMarkdown": "这是带组件的回答正文"}}},
            {"id": "a2", "role": "assistant", "content": "顶层 content 正文",
             "source": {"markdown": ""}},
        ],
    }}
    rich_html = ("<html><body><script id=\"__WEB_MOBILE_DATA__\" "
                 "type=\"application/json\">"
                 + json.dumps(rich, ensure_ascii=False)
                 + "</script></body></html>")
    rich_data = sharelink.parse_html(rich_html, share_id)
    rich_parsed = importer.parse_export(
        sharelink.export_bytes(sharelink.to_export(rich_data, share_id)),
        "r.json")
    rich_msgs = rich_parsed["conversations"][0]["messages"]
    check(len(rich_msgs) == 3
          and rich_msgs[1]["text"] == "这是带组件的回答正文"
          and rich_msgs[2]["text"] == "顶层 content 正文",
          "source.markdown 为空时回退 fallbackMarkdown / content",
          str([m["text"] for m in rich_msgs]))


def test_fetch_json() -> None:
    print("\n── 3d. 分享 JSON 接口：两个前缀互为兜底 ───────────")
    old = sharelink._OPENER
    calls = []

    class Resp:
        headers = {}

        def __init__(self, body: bytes):
            self.body = body

        def read(self, n: int):
            out, self.body = self.body[:n], self.body[n:]
            return out

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, req, timeout=0):
            calls.append(req.full_url)
            if "backend-anon" in req.full_url:
                raise urllib.error.URLError("nope")
            return Resp(json.dumps({"title": "t", "mapping": {}},
                                   ensure_ascii=False).encode("utf-8"))

    try:
        sharelink._OPENER = Opener()
        got = sharelink.fetch_share_json("abcd1234-0000")
        check(got is not None and got.get("title") == "t"
              and len(calls) == 2
              and "backend-anon" in calls[0] and "backend-api" in calls[1],
              "第一个前缀失败时自动试第二个", str(calls))

        class Broken(Opener):
            def open(self, req, timeout=0):
                return Resp(b"<html>not json</html>")

        sharelink._OPENER = Broken()
        check(sharelink.fetch_share_json("abcd1234-0000") is None,
              "返回非 JSON 时返回 None（交给 HTML 兜底）")
    finally:
        sharelink._OPENER = old


def test_api_json() -> None:
    print("\n── 3c. 分享后端 JSON（最完整路径）──────────────────")
    share_id = "11111111-2222-3333-4444-555555555555"
    mapping = {
        "root": {"id": "root", "parent": None, "children": ["u1"],
                 "message": None},
        "u1": {"id": "u1", "parent": "root", "children": ["c1"],
               "message": make_msg("user", ["画张猫图"], 10.0)},
        "c1": {"id": "c1", "parent": "u1", "children": ["t1"],
               "message": {**make_msg("assistant", ["I'll research…"], 11.0),
                           "channel": "commentary"}},
        "t1": {"id": "t1", "parent": "c1", "children": ["a1"],
               "message": make_msg(
                   "tool", [{"content_type": "image_asset_pointer",
                             "asset_pointer": (
                                 "file-service://file-cat01"
                                 "?shared_conversation_id=" + share_id)}],
                   12.0, ctype="multimodal_text")},
        "a1": {"id": "a1", "parent": "t1", "children": [],
               "message": {**make_msg("assistant", ["这是猫。<FileCite/>"], 13.0),
                           "channel": "final"}},
    }
    data = {"title": "JSON 分享", "conversation_id": share_id,
            "current_node": "a1", "mapping": mapping}
    export = sharelink.to_export(data, share_id)
    parsed = importer.parse_export(sharelink.export_bytes(export), "s.json")
    msgs = parsed["conversations"][0]["messages"]
    img_url = ("https://chatgpt.com/backend-anon/share/" + share_id
               + "/file/file-cat01")
    check([m["role"] for m in msgs] == ["human", "assistant"],
          "commentary 进度消息被跳过，只剩问答",
          str([(m["role"], m["text"][:20]) for m in msgs]))
    check(f"![图片](asset:{img_url})" in msgs[1]["text"],
          "file-service 指针改写成 backend-anon 分享文件地址",
          msgs[1]["text"])
    check(sharelink.collect_image_urls(export) == [img_url],
          "改写后的图片地址进入下载清单")
    check("<FileCite/>" in msgs[1]["text"],
          "富组件标记原样保留（交给 GenUI 渲染）")

    # 身份：同一场对话的两个不同分享链（conversation_id 不同、backing 相同）
    # 必须算出同一个 source_id，才能和 zip / 书签认成同一本书。
    backed = {**data, "conversation_id": "share-aaaa",
              "backing_conversation_id": "conv-original-uuid"}
    backed2 = {**data, "conversation_id": "share-bbbb",
               "backing_conversation_id": "conv-original-uuid"}
    src1 = sharelink.to_export(backed, "share-aaaa")["conversation_id"]
    src2 = sharelink.to_export(backed2, "share-bbbb")["conversation_id"]
    check(src1 == src2 == "conv-original-uuid",
          "分享身份用 backing_conversation_id（两条分享链同书）",
          f"{src1} / {src2}")


def test_genui_images() -> None:
    print("\n── 3e. AsyncImage / AsyncImageGroup 搜图插图 ────────")
    share_id = "11111111-2222-3333-4444-555555555555"
    single = '<AsyncImage query="cat" aspectRatio="1:1" maxWidth="104px"/>'
    group = ('<AsyncImageGroup query={["a", "b"]} aspectRatio="5:3" '
             'layout="carousel"/>')
    text = "开头\n" + single + "\n中间\n" + group + "\n结尾"
    s1 = text.index(single)
    s2 = text.index(group)
    img1 = "https://images.openai.com/static-rsc-4/IMG1?purpose=inline"
    img2 = "https://images.openai.com/static-rsc-4/IMG2?purpose=inline"
    img3 = "https://images.openai.com/static-rsc-4/IMG3?purpose=inline"
    comp_results = {
        "rid-1": {"state": {"images": [{"thumbnail_url": img1,
                                         "title": "Cat"}]}},
        "rid-2": {"state": {"images": [
            {"thumbnail_url": img2, "title": "A"},
            {"thumbnail_url": img3, "title": "B"},
        ]}},
    }
    metadata = {
        "genui_components": [
            {"type": "async_image", "start_index": s1,
             "end_index": s1 + len(single),
             "component_resolution_id": "rid-1",
             "genui_attributes": {"aspectRatio": "1:1"}},
            {"type": "async_image_group", "start_index": s2,
             "end_index": s2 + len(group),
             "component_resolution_id": "rid-2",
             "genui_attributes": {"aspectRatio": "5:3"}},
        ],
        "model_dil_v2": {"appData": {"opGenui": {
            "componentResults": comp_results}}},
    }
    msg = {
        "id": "a1", "author": {"role": "assistant"}, "recipient": "all",
        "content": {"content_type": "text", "parts": [text]},
        "metadata": metadata,
    }
    user = {
        "id": "u1", "author": {"role": "user"}, "recipient": "all",
        "content": {"content_type": "text", "parts": ["画图"]},
        "metadata": {},
    }
    data = {"title": "插图测试", "conversation_id": share_id,
            "current_node": "a1",
            "mapping": {
                "root": {"id": "root", "parent": None,
                         "children": ["u1"], "message": None},
                "u1": {"id": "u1", "parent": "root",
                       "children": ["a1"], "message": user},
                "a1": {"id": "a1", "parent": "u1",
                       "children": [], "message": msg},
            }}
    export = sharelink.to_export(data, share_id)
    parsed = importer.parse_export(sharelink.export_bytes(export), "s.json")
    out = parsed["conversations"][0]["messages"][1]["text"]
    check(f'src="asset:{img1}"' in out and 'query="cat"' in out,
          "单图 AsyncImage 注入真实图片 src", out[:160])
    check("<AsyncImageGroup" in out and "</AsyncImageGroup>" in out
          and out.count("<AsyncImage ") == 3,
          "自闭合 AsyncImageGroup 展开成带 2 张子图的成对标签")
    check(f'src="asset:{img2}"' in out and f'src="asset:{img3}"' in out,
          "组图两张图都写入 src")
    check(sharelink.collect_image_urls(export) == [img1, img2, img3],
          "插图地址全部进入下载清单")

    # 下载成功：src 换成本地 /media；失败：删掉 src 退回占位框。
    with tempfile.TemporaryDirectory(prefix="genui-img-") as tmp:
        assets = {
            importer._pointer_key(img1): {"data": PNG_1X1,
                                          "mime": "image/png", "name": ""},
        }
        rendered = importer._render_asset_text(out, assets, "sid1",
                                               tmp, "zh")
        check('src="/media/sid1/' in rendered
              and f'src="asset:{img1}"' not in rendered,
              "下载成功的图写成 /media 本地路径")
        check(f'src="asset:{img2}"' not in rendered
              and 'query="A"' in rendered,
              "没下到的图删掉 src、退回查询词占位框")
        missing = importer._render_asset_text(out, {}, "sid1", tmp, "zh")
        check("asset:" not in missing and missing.count("<AsyncImage ") == 3,
              "assets 全缺时删掉 src、退回占位框", missing[:160])


class Server:
    def __init__(self):
        handler = partial(QuietHandler, directory=str(run.WEB))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.host, self.port = self.httpd.server_address[:2]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    def post(self, path: str, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"http://{self.host}:{self.port}{path}", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, json.loads(raw.decode("utf-8")) if raw else {}

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class QuietHandler(run.Handler):
    def log_message(self, *args):
        pass


def test_import() -> None:
    print("\n── 4. 预览 / 导入 / 判重 / 续聊 ────────────────────")
    old_source = api._source
    old_library_root = run.paths.library_root
    old_fetch_html = sharelink.fetch_html
    old_fetch_json = sharelink.fetch_share_json
    old_fetch_image = sharelink._fetch_image
    try:
        with tempfile.TemporaryDirectory(prefix="sharelink-test-") as tmp:
            root = Path(tmp)
            imports_root = root / "imports"
            api._source = SourceRegistry([ImportedSource(imports_root)])
            api._cache.clear()
            api._library_cache = None
            run.paths.library_root = lambda: root

            state = {"data": sample_data(), "images": True}
            sharelink.fetch_share_json = lambda _sid: None
            sharelink.fetch_html = lambda _url: modern_html(state["data"])
            sharelink._fetch_image = (
                lambda _url, _timeout: PNG_1X1 if state["images"] else None)

            share_url = ("https://chatgpt.com/share/"
                         "11111111-2222-3333-4444-555555555555")

            preview = api.import_share_preview({"url": share_url})
            check(preview["ok"] and len(preview["conversations"]) == 1
                  and preview["conversations"][0]["messages"] == 4,
                  "预览返回 1 段 4 条消息", str(preview["conversations"]))
            check(not list(imports_root.glob("*.jsonl")),
                  "预览不落盘")

            out = api.import_share({"url": share_url})
            sid = out["session_id"]
            check(out["status"] == "created" and out["images"] == 2,
                  "首次导入新建，下载 2 张图",
                  f"status={out['status']} images={out['images']}")
            meta, msgs = importer._read_book(imports_root / f"{sid}.jsonl")
            check(meta["title"] == "分享测试对话", "书名来自分享标题")
            body = "\n".join(m["text"] for m in msgs)
            check(f"/media/{sid}/" in body and "asset:" not in body,
                  "正文图片换成 /media/ 本地路径", body)
            media_files = list((root / "media" / sid).glob("import-*"))
            check(len(media_files) == 2, "两张图片字节已落盘",
                  str([p.name for p in media_files]))

            again = api.import_share({"url": share_url})
            check(again["status"] == "duplicate"
                  and again["session_id"] == sid,
                  "重复导入同一链接 → duplicate 同一本")

            state["data"] = sample_data(extra_tail=True)
            updated = api.import_share({"url": share_url})
            check(updated["status"] == "updated"
                  and updated["session_id"] == sid,
                  "分享内容变长 → 原地更新同一本")
            _, new_msgs = importer._read_book(imports_root / f"{sid}.jsonl")
            check(len(new_msgs) == 5
                  and [m["id"] for m in new_msgs[:4]]
                  == [m["id"] for m in msgs[:4]],
                  "旧消息 ID 不变（锚点不丢）、新增一条")

            # 图片下载失败：不报错，正文退回缺图占位。
            state["data"] = sample_data()
            state["data"]["conversation_id"] = (
                "99999999-2222-3333-4444-555555555555")
            state["images"] = False
            fallback = api.import_share({"url": share_url}, lang="en")
            _, fb_msgs = importer._read_book(
                imports_root / f"{fallback['session_id']}.jsonl")
            fb_body = "\n".join(m["text"] for m in fb_msgs)
            check(fallback["images"] == 0
                  and "(this image is not included in the export)" in fb_body,
                  "图片下不下来时用缺图占位，不拖垮导入")

            # HTTP 端点。
            state["images"] = True
            srv = Server()
            try:
                code, body_http = srv.post("/api/import/share/preview",
                                           {"url": share_url})
                check(code == 200 and body_http.get("ok") is True,
                      "POST /api/import/share/preview 成功", str(code))
                code, err = srv.post("/api/import/share", {"url": "https://x/"})
                check(code == 400
                      and err.get("code") == "import.share_unsupported",
                      "不支持的站点返回 400 + 错误码", str(err))
            finally:
                srv.close()
    finally:
        sharelink.fetch_html = old_fetch_html
        sharelink.fetch_share_json = old_fetch_json
        sharelink._fetch_image = old_fetch_image
        api._source = old_source
        run.paths.library_root = old_library_root


def test_more_images() -> None:
    print("\n── 5. 超过预算：统计剩余图片 + 续导（不设时间上限）──────")
    sid = "33333333-4444-5555-6666-777777777777"
    img_urls = [f"https://img.example/p{i}.png" for i in (1, 2, 3)]
    parts = ["看图"] + [{"content_type": "image_asset_pointer",
                         "asset_pointer": u} for u in img_urls]
    data = {
        "title": "多图分享", "conversation_id": sid, "current_node": "a1",
        "mapping": {
            "root": {"id": "root", "parent": None, "children": ["u1"],
                     "message": None},
            "u1": {"id": "u1", "parent": "root", "children": ["a1"],
                   "message": make_msg("user", parts, 10.0,
                                       ctype="multimodal_text")},
            "a1": {"id": "a1", "parent": "u1", "children": [],
                   "message": make_msg("assistant", ["收到"], 11.0)},
        },
    }
    old_source = api._source
    old_library_root = run.paths.library_root
    old_fetch_json = sharelink.fetch_share_json
    old_fetch_image = sharelink._fetch_image
    old_max = sharelink.MAX_IMAGES
    old_budget = sharelink.IMAGE_BUDGET_SECONDS
    calls: list[str] = []
    try:
        with tempfile.TemporaryDirectory(prefix="sharelink-more-") as tmp:
            root = Path(tmp)
            imports_root = root / "imports"
            api._source = SourceRegistry([ImportedSource(imports_root)])
            api._cache.clear()
            api._library_cache = None
            run.paths.library_root = lambda: root
            sharelink.fetch_share_json = lambda _sid: data
            sharelink._fetch_image = lambda url, timeout: (
                calls.append(url) or PNG_1X1)
            sharelink.MAX_IMAGES = 2
            sharelink.IMAGE_BUDGET_SECONDS = 9999.0
            share_url = ("https://chatgpt.com/share/"
                         "33333333-4444-5555-6666-777777777777")

            first = api.import_share({"url": share_url})
            book_sid = first["session_id"]
            check(first["images"] == 2 and first["images_total"] == 3
                  and first["images_remaining"] == 1
                  and first["image_estimate_seconds"] >= 1,
                  "首次只导 2 张，报告总数/剩余/预计耗时",
                  str({k: first.get(k) for k in (
                      "images", "images_total", "images_remaining",
                      "image_estimate_seconds")}))
            _, msgs = importer._read_book(imports_root / f"{book_sid}.jsonl")
            first_text = "\n".join(m["text"] for m in msgs)
            check(first_text.count("/media/") == 2
                  and "图片没有包含在导出文件中" in first_text,
                  "前 2 张落地、第 3 张留缺图占位")
            media_dir = root / "media" / book_sid
            check(len(list(media_dir.glob("import-*"))) == 2,
                  "磁盘上先落 2 张")

            calls.clear()
            second = api.import_share({
                "url": share_url, "all_images": True,
                "session_id": book_sid,
            })
            check(second["session_id"] == book_sid
                  and second["status"] == "updated"
                  and second["images_total"] == 3
                  and second["images_remaining"] == 0
                  and second["images_all"] is True,
                  "续导原地更新同一本、剩余归零",
                  str({k: second.get(k) for k in (
                      "status", "images_total", "images_remaining")}))
            check(calls == [img_urls[2]],
                  "续导只下载缺的那 1 张（已落盘的复用）", str(calls))
            _, msgs2 = importer._read_book(imports_root / f"{book_sid}.jsonl")
            body2 = "\n".join(m["text"] for m in msgs2)
            check(body2.count("/media/") == 3
                  and "图片没有包含在导出文件中" not in body2,
                  "续导后 3 张全部写成本地图片")
            check(len(list(media_dir.glob("import-*"))) == 3,
                  "磁盘上最终 3 张")
    finally:
        sharelink.fetch_share_json = old_fetch_json
        sharelink._fetch_image = old_fetch_image
        sharelink.MAX_IMAGES = old_max
        sharelink.IMAGE_BUDGET_SECONDS = old_budget
        api._source = old_source
        run.paths.library_root = old_library_root


def main() -> int:
    test_urls()
    test_modern()
    test_legacy()
    test_octane()
    test_fetch_json()
    test_api_json()
    test_genui_images()
    test_import()
    test_more_images()
    print()
    if failures:
        print(f"失败 {len(failures)} 项：")
        for item in failures:
            print("  -", item)
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
