"""其它 AI 平台分享链接（Claude / Gemini / DeepSeek / 豆包）的解析测试。

不联网：拦截 ``shareother._fetch_text``，喂进各家真实接口形状的样本。
验证：域名识别 / 平台分发 / 各家 JSON 解析 / 输出统一 export / 错误码。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_share_providers.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import importer, sharelink, shareother  # noqa: E402
from book.errors import UserValueError  # noqa: E402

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


def load_with(text: str, url: str) -> dict:
    old = shareother._fetch_text
    shareother._fetch_text = lambda *a, **k: text
    try:
        return sharelink.load_share(url)
    finally:
        shareother._fetch_text = old


def parsed(info: dict) -> tuple[str, list[dict]]:
    p = importer.parse_export(sharelink.export_bytes(info["export"]), "s.json")
    return p["title"], p["conversations"][0]["messages"]


def test_urls() -> None:
    print("── 1. 平台识别与 URL 校验 ──────────────────────────")
    cases = [
        ("https://claude.ai/share/8618a28b-c22a-450a-88bc-42882ec96a55",
         "claude", "8618a28b-c22a-450a-88bc-42882ec96a55"),
        ("claude.ai/share/8618a28b-c22a-450a-88bc-42882ec96a55",
         "claude", "8618a28b-c22a-450a-88bc-42882ec96a55"),
        ("https://gemini.google.com/share/5c63c6fb77de",
         "gemini", "5c63c6fb77de"),
        ("https://chat.deepseek.com/share/mvtzm04thzbqyghfzw",
         "deepseek", "mvtzm04thzbqyghfzw"),
        ("https://www.doubao.com/thread/wbf48706c459d2a49",
         "doubao", "wbf48706c459d2a49"),
    ]
    for url, want_p, want_sid in cases:
        p, canonical, sid = shareother.parse_provider_url(url)
        check(p == want_p and sid == want_sid and canonical.startswith("https://"),
              f"{want_p} 链接识别", f"{p} {sid} {canonical}")
    expect_error("import.share_unsupported", "不认识的站点明确提示不支持",
                 lambda: shareother.parse_provider_url("https://example.com/share/x"))
    expect_error("import.share_bad_url", "Claude 非分享路径报错",
                 lambda: shareother.parse_provider_url("https://claude.ai/settings"))
    expect_error("import.share_bad_url", "豆包非 thread 路径报错",
                 lambda: shareother.parse_provider_url("https://www.doubao.com/chat/123"))


def test_claude() -> None:
    print("\n── 2. Claude ──────────────────────────────────────")
    snapshot = {
        "uuid": "8618a28b-c22a-450a-88bc-42882ec96a55",
        "conversation_uuid": "11111111-aaaa-bbbb-cccc-222222222222",
        "snapshot_name": "Claude 测试对话",
        "chat_messages": [
            {"uuid": "m1", "sender": "human", "created_at": "2025-03-30T17:15:30Z",
             "text": "", "content": [{"type": "text", "text": " 问题 "}]},
            {"uuid": "m2", "sender": "assistant", "created_at": "2025-03-30T17:15:35Z",
             "text": "", "content": [
                 {"type": "tool_use", "name": "x", "input": {}},
                 {"type": "text", "text": " 回答 "},
             ]},
        ],
    }
    info = load_with(json.dumps(snapshot, ensure_ascii=False),
                     "https://claude.ai/share/8618a28b-c22a-450a-88bc-42882ec96a55")
    title, msgs = parsed(info)
    check(info["provider"] == "claude" and title == "Claude 测试对话",
          "Claude 标题 / 平台", f"{info['provider']} {title}")
    check([m["role"] for m in msgs] == ["human", "assistant"]
          and msgs[0]["text"] == "问题" and msgs[1]["text"] == "回答",
          "Claude 取 text 块、跳过 tool_use", str([m["text"] for m in msgs]))
    check(info["export"]["conversation_id"]
          == "11111111-aaaa-bbbb-cccc-222222222222",
          "Claude 身份优先 conversation_uuid")


def test_deepseek() -> None:
    print("\n── 3. DeepSeek ────────────────────────────────────")
    payload = {
        "code": 0, "msg": "",
        "data": {"biz_code": 0, "biz_msg": "", "biz_data": {
            "title": "Shared Conversation",
            "messages": [
                {"message_id": 1, "role": "USER", "inserted_at": 1791950996.4,
                 "fragments": [
                     {"type": "FILE", "files": [{
                         "id": "file-a", "is_image": True,
                         "signed_path": "/file?file_id=a&state=sig",
                     }]},
                     {"type": "REQUEST", "content": "用户的问题"},
                 ]},
                {"message_id": 2, "role": "ASSISTANT", "inserted_at": 1791950997.5,
                 "fragments": [
                     {"type": "THINK", "content": "内部思考"},
                     {"type": "TOOL_SEARCH", "content": "搜索"},
                     {"type": "RESPONSE", "content": "第一段"},
                     {"type": "RESPONSE", "content": "第二段"},
                 ]},
            ],
        }},
    }
    info = load_with(json.dumps(payload, ensure_ascii=False),
                     "https://chat.deepseek.com/share/mvtzm04thzbqghfzw")
    title, msgs = parsed(info)
    check(info["provider"] == "deepseek" and title == "用户的问题",
          "DeepSeek 占位标题回退到第一句人话", f"{title!r}")
    img_url = "https://files.deepseeksvc.com/api/file?file_id=a&state=sig&ty=p"
    check([m["role"] for m in msgs] == ["human", "assistant"]
          and msgs[1]["text"] == "第一段\n\n第二段"
          and f"![图片](asset:{img_url})" in msgs[0]["text"]
          and "用户的问题" in msgs[0]["text"],
          "DeepSeek 取 RESPONSE、跳过 THINK/TOOL，FILE 图片转 asset token",
          str([m["text"] for m in msgs]))
    check(sharelink.collect_image_urls(info["export"]) == [img_url],
          "DeepSeek 图片走 files.deepseeksvc.com/api + ty=p")
    expect_error("import.share_not_found", "DeepSeek code≠0 报分享不存在",
                 lambda: _load_json_error())


def _load_json_error() -> None:
    old = shareother._fetch_text
    shareother._fetch_text = lambda *a, **k: json.dumps({"code": 1, "msg": "x"})
    try:
        sharelink.load_share("https://chat.deepseek.com/share/mvtzm04thzbqyghfzw")
    finally:
        shareother._fetch_text = old


def test_gemini() -> None:
    print("\n── 4. Gemini ──────────────────────────────────────")
    stream = json.dumps([{"data": {"viewer": {"rpcs": {
        "getSharedConversation": {"sharedConversation": {
            "externalUrlId": "5c63c6fb77de",
            "landingPageMetadata": {"title": "Gemini 测试"},
            "content": {"conversation": {"turns": [
                {"timestamp": "2026-05-02T01:31:21Z",
                 "request": {"query": {"text": "Alphabet 问题"}},
                 "response": {
                     "selectedResponseId": "r2",
                     "modelResponses": [
                         {"responseId": "r1", "textResponse": {"text": "旧版本"}},
                         {"responseId": "r2",
                          "textResponse": {"text": "# 回答\n正文"}},
                     ],
                 }},
                {"timestamp": "2026-05-02T01:35:00Z",
                 "request": {"query": {"text": "第二问"}},
                 "response": {"selectedResponseId": "r3",
                              "modelResponses": [{"responseId": "r3",
                                                  "textResponse": {"text": "第二答"}}]}},
            ]}},
        }},
    }}}}]  , ensure_ascii=False)
    mid = len(stream) // 2
    preload = [
        {"events": [{"id": "x", "kind": "chunk", "chunk": stream[:mid]},
                    {"id": "x", "kind": "complete"}]},
        {"events": [{"kind": "chunk", "chunk": stream[mid:]}]},
    ]
    html = "<html><body>" + "".join(
        '<script type="application/json" data-bg3-relay-preload>'
        + json.dumps(p, ensure_ascii=False) + "</script>" for p in preload
    ) + "</body></html>"
    info = load_with(html, "https://gemini.google.com/share/5c63c6fb77de")
    title, msgs = parsed(info)
    check(info["provider"] == "gemini" and title == "Gemini 测试",
          "Gemini 标题 / 平台", f"{title}")
    check([m["role"] for m in msgs]
          == ["human", "assistant", "human", "assistant"]
          and msgs[1]["text"] == "# 回答\n正文"
          and msgs[3]["text"] == "第二答",
          "Gemini 多轮 + 选用 selectedResponseId",
          str([(m["role"], m["text"][:10]) for m in msgs]))
    expect_error("import.share_parse_failed", "无数据的 Gemini 页面报解析失败",
                 lambda: load_with("<html>nope</html>",
                                   "https://gemini.google.com/share/5c63c6fb77de"))


def test_gemini_rpc() -> None:
    print("\n── 4b. Gemini 老式分享页（ujx1Bf RPC + 生成图）────────────────")
    img = "https://lh3.googleusercontent.com/gg/AATV_test_image"
    cand = ["rc_selected", ["故事正文"], None, img]
    root = [
        None,
        [[
            ["c_1", "r_1"],
            ["c_1", "r_1", "rc_selected"],
            [[ "讲个故事" ], 2, None, 0, "hash", 0],
            [[cand], [["rc_other", ["旧回答"]]]],
            [1761625968, 638669000],
        ]],
        [False, "Gemini RPC 标题"],
        "b3c73940a8ed",
        [1761648618, 116931000],
    ]
    payload = json.dumps([root], ensure_ascii=False)
    frame = json.dumps([[["wrb.fr", "ujx1Bf", payload]]], ensure_ascii=False)
    rpc_text = ")]}'\n\n" + str(len(frame)) + "\n" + frame + "\n"

    old = shareother._fetch_text

    def fake(url, **kwargs):
        if "batchexecute" in url:
            return rpc_text
        return "<html><body>Gemini SPA shell</body></html>"

    shareother._fetch_text = fake
    try:
        info = sharelink.load_share("https://gemini.google.com/share/b3c73940a8ed")
    finally:
        shareother._fetch_text = old
    title, msgs = parsed(info)
    check(title == "Gemini RPC 标题", "RPC 兜底拿到标题", title)
    check(len(msgs) == 2 and msgs[0]["text"] == "讲个故事"
          and msgs[1]["text"].startswith("故事正文")
          and f"![图片](asset:{img})" in msgs[1]["text"],
          "RPC 解析提问/正文 + 生成图转 asset token",
          str([(m["role"], m["text"][:40]) for m in msgs]))
    check(sharelink.collect_image_urls(info["export"]) == [img],
          "Gemini 图片地址进入下载清单")


def test_doubao() -> None:
    print("\n── 5. 豆包 ────────────────────────────────────────")
    inner = {
        "isMobileShareId": False,
        "data": {
            "share_info": {"share_id": "wbf48706c459d2a49",
                           "share_name": "豆包测试对话"},
            "message_snapshot": {"message_list": [
                {"message_id": "p1", "index": 1, "user_type": 1,
                 "content": json.dumps([{"block_type": 10000, "content": {
                     "text_block": {"text": "用户问"}}}], ensure_ascii=False)},
                {"message_id": "p2", "index": 2, "user_type": 2,
                 "content": json.dumps([{
                     "block_type": 10000,
                     "content": json.dumps({"text": "助手回答"},
                                           ensure_ascii=False),
                 }], ensure_ascii=False),
                 "content_block": [{"block_type": 10000,
                                    "content": '{"text":"助手回答"}',
                                    "content_v2": '{"text_block":{"text":"助手回答"}}'}]},
            ]},
        },
    }
    # 现网形状：routerDataFnArgs 里是一层 JSON 字符串
    fn_args = json.dumps(
        ["thread_(token)/page",
         [{"key": "shareInfo", "routerDataFnName": "p",
           "routerDataFnArgs": [json.dumps(inner, ensure_ascii=False)]}]],
        ensure_ascii=False)
    html = ("<html><body><script type=\"text/plain\" "
            "data-fn-args='" + fn_args.replace("&", "&amp;").replace("'", "&#39;")
            + "'></script></body></html>")
    info = load_with(html, "https://www.doubao.com/thread/wbf48706c459d2a49")
    title, msgs = parsed(info)
    check(info["provider"] == "doubao" and title == "豆包测试对话",
          "豆包标题 / 平台", f"{title}")
    check([m["role"] for m in msgs] == ["human", "assistant"]
          and msgs[0]["text"] == "用户问" and msgs[1]["text"] == "助手回答",
          "豆包 text_block 解析", str([m["text"] for m in msgs]))

    # 图片 block（10052）：用户只发图也要能导（否则没有 human 消息）
    img_payload = {"attachments": [{"image": {
        "image_ori": {"url": "https://p3-flow-imagex-sign.byteimg.com/x.jpeg?sign=1"}}}]}
    inner["data"]["message_snapshot"]["message_list"][0] = {
        "message_id": "p1", "index": 1, "user_type": 1,
        "content": json.dumps([{"block_type": 10052,
                                "content": json.dumps(img_payload)}]),
    }
    fn_args2 = json.dumps(["thread_(token)/page",
                           [{"key": "shareInfo",
                             "routerDataFnArgs": [json.dumps(inner,
                                                             ensure_ascii=False)]}]],
                          ensure_ascii=False)
    html2 = ("<html><body><script data-fn-args='" + fn_args2 + "'></script></body></html>")
    info2 = load_with(html2, "https://www.doubao.com/thread/wbf48706c459d2a49")
    _title, msgs2 = parsed(info2)
    img_url = "https://p3-flow-imagex-sign.byteimg.com/x.jpeg?sign=1"
    check("![图片](asset:" in msgs2[0]["text"] and img_url in msgs2[0]["text"]
          and sharelink.collect_image_urls(info2["export"]) == [img_url],
          "豆包用户发图：image block 转成 asset token", msgs2[0]["text"])

    # 旧版形状：[route, key, {data: {share_info, message_snapshot}}]
    bundle = inner["data"]
    fn_args3 = json.dumps(["thread_(token)/page", "shareInfo",
                           {"isMobileShareId": False, "data": bundle}],
                          ensure_ascii=False)
    html3 = ("<html><body><script data-fn-args='" + fn_args3
             + "'></script></body></html>")
    info3 = load_with(html3, "https://www.doubao.com/thread/wbf48706c459d2a49")
    _t3, msgs3 = parsed(info3)
    check(len(msgs3) == 2, "豆包旧版 data-fn-args 形状也兼容", str(len(msgs3)))
    expect_error("import.share_parse_failed", "无数据的豆包页面报解析失败",
                 lambda: load_with("<html>nope</html>",
                                   "https://www.doubao.com/thread/wbf48706c459d2a49"))


def main() -> int:
    test_urls()
    test_claude()
    test_deepseek()
    test_gemini()
    test_gemini_rpc()
    test_doubao()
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
