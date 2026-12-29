"""导出文件解析器的测试 —— 不联网、不碰真实书库。

覆盖五种形状：Claude 样本形、ChatGPT mapping 树（含分叉）、
``{"conversations": [...]}`` 包装、zip、以及各种坏文件。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_importer.py
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import importer  # noqa: E402
from book.errors import UserValueError  # noqa: E402
from book.sources.imported import ImportedSource  # noqa: E402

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


# ── 样本 ──────────────────────────────────────────────────────────────


def claude_export() -> list:
    return [
        {
            "name": "第一段",
            "chat_messages": [
                {"sender": "human", "text": "你好",
                 "content": [{"type": "text", "text": "你好"}]},
                {"sender": "assistant", "text": "你好！有什么可以帮的？",
                 "content": [{"type": "text", "text": "你好！有什么可以帮的？"}]},
                {"sender": "system", "text": "这条不是对话内容"},
                {"sender": "assistant", "text": "", "content": []},
                {"sender": "human", "text": "再看看",
                 "content": [{"type": "text", "text": "再看看"}],
                 "attachments": [{"extracted_content": "附件里的正文"}]},
            ],
        },
        {
            "name": "第二段",
            "chat_messages": [
                {"sender": "human", "text": "第二个问题"},
                {"sender": "assistant", "text": "第二个回答"},
            ],
        },
    ]


def chatgpt_export(current: str = "s1") -> list:
    """一棵带分叉的树：a2 与 a3 是同一问题的两个回答，当前只认 a3。"""
    def msg(role, parts, ts, ctype="text", hidden=False):
        return {
            "author": {"role": role, "name": None},
            "create_time": ts,
            "content": {"content_type": ctype, "parts": parts},
            "metadata": {"is_visually_hidden_from_conversation": hidden},
        }

    mapping = {
        "root": {"id": "root", "parent": None, "children": ["u1"],
                 "message": None},
        "u1": {"id": "u1", "parent": "root", "children": ["a1"],
               "message": msg("user", ["问题一"], 1000)},
        "a1": {"id": "a1", "parent": "u1", "children": ["u2"],
               "message": msg("assistant", ["回答一"], 1001)},
        "u2": {"id": "u2", "parent": "a1", "children": ["a2", "a3"],
               "message": msg("user", ["继续问"], 1002)},
        "a2": {"id": "a2", "parent": "u2", "children": [],
               "message": msg("assistant", ["分叉里的旧回答"], 1003)},
        "a3": {"id": "a3", "parent": "u2", "children": ["u3"],
               "message": msg("assistant", ["分叉里的新回答"], 1004)},
        "u3": {"id": "u3", "parent": "a3", "children": ["a4"],
               "message": msg("user", ["发张图"], 1005)},
        "a4": {"id": "a4", "parent": "u3", "children": ["t1"],
               "message": msg("assistant",
                              ["看这张", {"content_type": "image_asset_pointer"},
                               {"type": "text", "text": "图里是猫"}], 1006,
                              ctype="multimodal_text")},
        "t1": {"id": "t1", "parent": "a4", "children": ["h1"],
               "message": msg("assistant", ["内部推理"], 1007,
                              ctype="thoughts")},
        "h1": {"id": "h1", "parent": "t1", "children": ["s1"],
               "message": msg("assistant", ["隐藏消息"], 1008, hidden=True)},
        "s1": {"id": "s1", "parent": "h1", "children": [],
               "message": msg("system", ["系统提示"], 1009)},
    }
    return [{
        "title": "带分叉的对话",
        "conversation_id": "conv-chatgpt-1",
        "mapping": mapping,
        "current_node": current,
    }]


def zip_bytes(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, data)
    return buf.getvalue()


def zip_many(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def conv_variant(cid: str, title: str) -> dict:
    """同结构、不同 id/标题的一段对话（分片测试用）。"""
    conv = chatgpt_export()[0]
    conv["conversation_id"] = cid
    conv["title"] = title
    return conv


def linear_chatgpt(cid: str, title: str,
                   turns: list[tuple[str, str]]) -> dict:
    """一段线性 ChatGPT 对话：``turns = [(role, text), ...]``。

    续聊测试用 —— 只要同一 conversation_id、消息变长，就是「续聊」。
    """
    mapping = {"root": {"id": "root", "parent": None, "children": [],
                        "message": None}}
    parent = "root"
    for i, (role, text) in enumerate(turns):
        nid = f"n{i}"
        mapping[parent]["children"] = [nid]
        mapping[nid] = {
            "id": nid, "parent": parent, "children": [],
            "message": {
                "author": {"role": role}, "create_time": 1000 + i,
                "content": {"content_type": "text", "parts": [text]},
            },
        }
        parent = nid
    return {"conversation_id": cid, "title": title,
            "mapping": mapping, "current_node": parent}


def payload(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


# ── 1. Claude 形 ─────────────────────────────────────────────────────


def test_claude() -> None:
    print("── 1. Claude 形 ────────────────────────────────────")
    parsed = importer.parse_export(payload(claude_export()), "mine.json")
    check(parsed["format"] == "claude", "识别为 claude 形", parsed["format"])
    check(len(parsed["conversations"]) == 2, "两段对话")
    first = parsed["conversations"][0]
    check([m["role"] for m in first["messages"]] ==
          ["human", "assistant", "human"],
          "system 与空消息被丢掉", str([m["role"] for m in first["messages"]]))
    check("附件里的正文" in first["messages"][-1]["text"],
          "attachments.extracted_content 拼进正文")
    check(first["messages"][0]["ts"] == "", "缺时间戳 → 空串，不报错")
    check(parsed["title"] == "mine", "多段对话时书名用文件名", parsed["title"])

    # 单段对话：书名用它自己的标题
    one = importer.parse_export(payload(claude_export()[:1]), "x.json")
    check(one["title"] == "第一段", "单段对话用对话标题", one["title"])


def test_wrapper() -> None:
    print("── 2. {\"conversations\": [...]} 包装 ──────────────")
    data = {"conversations": claude_export()}
    parsed = importer.parse_export(payload(data), "export.json")
    check(len(parsed["conversations"]) == 2, "包装被解开")
    single = {"name": "单独一段", "chat_messages": [
        {"sender": "human", "text": "嗨"}]}
    parsed = importer.parse_export(payload(single), "one.json")
    check(parsed["title"] == "单独一段", "单个对话 dict 也能导入",
          parsed["title"])


# ── 3. ChatGPT mapping 形 ───────────────────────────────────────────


def test_chatgpt() -> None:
    print("── 3. ChatGPT mapping 形 ──────────────────────────")
    parsed = importer.parse_export(payload(chatgpt_export()), "c.json")
    check(parsed["format"] == "chatgpt", "识别为 chatgpt 形", parsed["format"])
    texts = [m["text"] for m in parsed["conversations"][0]["messages"]]
    check("分叉里的新回答" in texts, "只取 current_node 所在分支")
    check("分叉里的旧回答" not in texts, "另一条分叉被排除")
    check("内部推理" not in texts, "thoughts 被跳过")
    check("隐藏消息" not in texts, "is_visually_hidden_from_conversation 被跳过")
    check("系统提示" not in texts, "system 消息被跳过")
    check(any("[图片]" in t for t in texts), "multimodal 图片占位")

    # current_node 缺失：按最新叶子兜底
    broken = chatgpt_export(current="not-a-node")
    parsed = importer.parse_export(payload(broken), "c.json")
    texts = [m["text"] for m in parsed["conversations"][0]["messages"]]
    check("分叉里的新回答" in texts, "current_node 失效时取最新叶子")


def test_content_variants() -> None:
    print("── 3b. 正文容器变体：字符串 parts / fragments ─────")

    def node(nid, parent, role, content, ts, extra=None):
        msg = {"author": {"role": role}, "create_time": ts, "content": content}
        if extra:
            msg.update(extra)
        return {"id": nid, "parent": parent, "children": [], "message": msg}

    mapping = {
        "u1": node("u1", None, "user",
                   {"content_type": "text", "parts": "parts 写成字符串"}, 1),
        "a1": node("a1", "u1", "assistant",
                   {"content_type": "text", "fragments": [
                       {"type": "text", "text": "fragments 里的回答"},
                       {"type": "image_asset_pointer"},
                   ]}, 2),
        "u2": node("u2", "a1", "user",
                   {"content_type": "text", "parts": ["再问一句"]}, 3),
        # 变体的另一种摆法：fragments 直接挂在消息上，content 里没有正文。
        "a2": node("a2", "u2", "assistant",
                   {"content_type": "text"}, 4,
                   extra={"fragments": ["消息级 fragments"]}),
    }
    mapping["u1"]["children"] = ["a1"]
    mapping["a1"]["children"] = ["u2"]
    mapping["u2"]["children"] = ["a2"]
    conv = [{"title": "变体", "conversation_id": "conv-var",
             "mapping": mapping, "current_node": "a2"}]

    parsed = importer.parse_export(payload(conv), "v.json")
    texts = [m["text"] for m in parsed["conversations"][0]["messages"]]
    check(texts[0] == "parts 写成字符串", "parts 是字符串也能读", texts[0])
    check(texts[1].startswith("fragments 里的回答"),
          "content.fragments 兜底", texts[1])
    check("[图片]" in texts[1], "fragment 里的图片占位")
    check(texts[2] == "再问一句", "正常 parts 不受影响")
    check(texts[3] == "消息级 fragments", "消息级 fragments 兜底")
    check(parsed["message_count"] == 4, "一条都没静默丢掉",
          str(parsed["message_count"]))

    # 真实导出（sanand0/openai-conversations 公开样本）里的三种噪声：
    # ① 自定义指令消息 ② 发给搜索 / 画图插件的调用 ③ 私有区引用控制字符
    mapping = {
        "u1": node("u1", None, "user",
                   {"content_type": "user_editable_context",
                    "parts": ["用户的自定义指令"]}, 1),
        "u2": node("u2", "u1", "user",
                   {"content_type": "text", "parts": ["真正的提问"]}, 2),
        "a1": node("a1", "u2", "assistant",
                   {"content_type": "text",
                    "parts": ["\ue203可见答案\ue204 "
                              "\ue200cite\ue202turn0search1\ue201"]}, 3),
        "t1": node("t1", "a1", "assistant",
                   {"content_type": "code", "text": "search(\"关键词\")"}, 4,
                   extra={"recipient": "web"}),
    }
    for a, b in (("u1", "u2"), ("u2", "a1"), ("a1", "t1")):
        mapping[a]["children"] = [b]
    conv = [{"title": "真实噪声", "conversation_id": "conv-noise",
             "mapping": mapping, "current_node": "t1"}]
    parsed = importer.parse_export(payload(conv), "n.json")
    texts = [m["text"] for m in parsed["conversations"][0]["messages"]]
    check(texts == ["真正的提问", "可见答案"],
          "自定义指令与工具调用被跳过、引用字符被清掉",
          str(texts))
    check(not any(0xE200 <= ord(ch) <= 0xE204
                  for t in texts for ch in t),
          "正文里不残留私有区控制字符")


# ── 3c. ChatGPT 图片资产 ────────────────────────────────────────────


def test_assets() -> None:
    print("── 3c. ChatGPT 图片指针 / ZIP .dat 资产 ─────────────")
    png_id = "file-00000000aaaaaaaaaaaaaaaaaaaaaaaa"
    pdf_id = "file-00000000bbbbbbbbbbbbbbbbbbbbbbbb"
    miss_id = "file-00000000cccccccccccccccccccccccc"
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    pdf = b"%PDF-1.7\n" + b"\x00" * 64

    def node(nid, parent, role, parts, ts, name=None, recipient=None):
        msg = {
            "author": {"role": role, **({"name": name} if name else {})},
            "create_time": ts,
            "content": {"content_type": "multimodal_text", "parts": parts},
        }
        if recipient:
            msg["recipient"] = recipient
        return {"id": nid, "parent": parent, "children": [],
                "message": msg}

    mapping = {
        "u1": node("u1", None, "user", [
            {"content_type": "text", "text": "看看这张图"},
            {"content_type": "image_asset_pointer",
             "asset_pointer": f"sediment://{png_id.replace('-', '_')}"},
        ], 1),
        "a1": node("a1", "u1", "assistant", [
            {"content_type": "text", "text": "这是回答一"}], 2),
        "t1": node("t1", "a1", "tool", [
            {"content_type": "image_asset_pointer",
             "asset_pointer": f"sediment://{pdf_id.replace('-', '_')}"},
        ], 3, name="dalle.text2im", recipient="all"),
        "a2": node("a2", "t1", "assistant", [
            {"content_type": "text", "text": "这是回答二"}], 4),
        "u2": node("u2", "a2", "user", [
            {"content_type": "text", "text": "再来一张"},
            {"content_type": "image_asset_pointer",
             "asset_pointer": f"file-service://{miss_id}"},
        ], 5),
    }
    mapping["u1"]["children"] = ["a1"]
    mapping["a1"]["children"] = ["t1"]
    mapping["t1"]["children"] = ["a2"]
    mapping["a2"]["children"] = ["u2"]
    conv = [{
        "title": "图片样本", "conversation_id": "conv-img",
        "mapping": mapping, "current_node": "u2",
    }]
    library = [
        {"file_id": png_id.replace("-", "_"), "mime_type": "image/png",
         "file_name": "image.png"},
        {"file_id": pdf_id.replace("-", "_"), "mime_type": "application/pdf",
         "file_name": "paper.pdf"},
    ]
    raw = zip_many({
        "conversations.json": payload(conv),
        "library_files.json": json.dumps(library).encode(),
        f"{png_id.replace('-', '_')}.dat": png,
        f"{pdf_id.replace('-', '_')}.dat": pdf,
    })

    preview = importer.parse_export(raw, "img.zip")
    check(preview["assets"] == {}, "预览不读图片字节")

    parsed = importer.parse_export(raw, "img.zip", with_assets=True)
    check(len(parsed["assets"]) == 1, "ZIP 里只收图片，PDF 跳过",
          str(list(parsed["assets"])))
    texts = [m["text"] for m in parsed["conversations"][0]["messages"]]
    check(texts[0].count("asset:") == 1, "用户消息里的图片指针")
    check(texts[1].count("asset:") == 0, "普通回答没有图片")
    check(texts[2].count("asset:") == 1,
          "工具节点的图片挂到后一句可见回答", texts[2][-60:])
    check(texts[3].count("asset:") == 1, "缺失图片也保留指针")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "imports"
        media_root = Path(tmp) / "media"
        got = importer.import_bytes(
            raw, "img.zip", imports_root=root, media_root=media_root)
        book = got["books"][0]
        body = Path(book["path"]).read_text(encoding="utf-8")
        check("asset:" not in body, "写盘前 token 全部换掉")
        check(body.count("/media/") == 1,
              "只有找到字节的那张图落地", str(body.count("/media/")))
        check("图片没有包含在导出文件中" in body,
              "缺字节 / 非图片 → 本地化占位")
        files = list((media_root / book["session_id"]).glob("*.png"))
        check(len(files) == 1 and files[0].read_bytes() == png,
              "PNG 原样落到 media", str(files))

        again = importer.import_bytes(
            raw, "img.zip", imports_root=root, media_root=media_root)
        check(again["books"][0]["session_id"] == book["session_id"],
              "重导沿用同一个 sid")
        check(again["duplicate"] is True, "同内容重导判重")


def test_assets_placeholder_json() -> None:
    """JSON-only 导出没有 .dat：只留占位，不留坏链接。"""
    print("── 3d. 只有指针、没有图片字节 ──────────────────────")
    conv = [{
        "title": "纯指针",
        "mapping": {
            "u1": {"parent": None, "children": [],
                   "message": {"author": {"role": "user"},
                               "content": {"content_type": "multimodal_text",
                                           "parts": [
                                               {"content_type": "text",
                                                "text": "图呢"},
                                               {"content_type": "image_asset_pointer",
                                                "asset_pointer":
                                                    "file-service://file-NOPE"},
                                           ]}}},
        },
        "current_node": "u1",
    }]
    with tempfile.TemporaryDirectory() as tmp:
        got = importer.import_bytes(
            payload(conv), "p.json", imports_root=Path(tmp) / "imports",
            media_root=Path(tmp) / "media", lang="en")
        body = Path(got["books"][0]["path"]).read_text(encoding="utf-8")
        check("(this image is not included in the export)" in body,
              "按界面语言给占位", body[:120])
        check("/media/" not in body, "不产生指向不存在文件的链接")


# ── 4. ID 稳定性 ────────────────────────────────────────────────────


def test_ids() -> None:
    print("── 4. 稳定 ID ─────────────────────────────────────")
    raw = payload(claude_export())
    a = importer.parse_export(raw, "x.json")
    b = importer.parse_export(raw, "x.json")
    ids_a = [m["id"] for c in a["conversations"] for m in c["messages"]]
    ids_b = [m["id"] for c in b["conversations"] for m in c["messages"]]
    check(ids_a == ids_b, "同一份字节两次解析，消息 id 完全一致")

    bad = [mid for mid in ids_a if re.fullmatch(r"[0-9a-f]{8}", mid)]
    check(not bad, "消息 id 不是 8 位十六进制（不会被视图前缀误剥）", str(bad))

    # 两段没有 id、标题与第一句都相同的对话：消息 id 仍不能撞
    dup = [
        {"name": "同名", "chat_messages": [{"sender": "human", "text": "一样"}]},
        {"name": "同名", "chat_messages": [{"sender": "human", "text": "一样"}]},
    ]
    parsed = importer.parse_export(payload(dup), "dup.json")
    ids = [m["id"] for c in parsed["conversations"] for m in c["messages"]]
    check(len(ids) == len(set(ids)), "键碰撞的对话消息 id 不重复")
    check(importer.deduped_titles(parsed["conversations"]) ==
          ["同名", "同名（1）"],
          "重复书名按顺序加序号（不改 parse 结果）",
          str(importer.deduped_titles(parsed["conversations"])))
    check(importer.deduped_titles(parsed["conversations"],
                                  taken=["同名（1）"]) ==
          ["同名", "同名（2）"],
          "书架上已有同名时自动跳到下一个空号",
          str(importer.deduped_titles(parsed["conversations"],
                                      taken=["同名（1）"])))
    check(importer.unique_title("同名", ["同名", "同名（1）"]) == "同名（2）",
          "unique_title 跳过已占用的（1）")


# ── 5. 文件容器 ─────────────────────────────────────────────────────


def test_containers() -> None:
    print("── 5. zip / 坏文件 ────────────────────────────────")
    raw_zip = zip_bytes("export/conversations.json", payload(claude_export()))
    parsed = importer.parse_export(raw_zip, "my_export.zip")
    check(len(parsed["conversations"]) == 2, "zip 里的 conversations.json 被找到")
    check(parsed["title"] == "my export", "书名来自 zip 文件名", parsed["title"])

    expect_error("import.zip_missing_json", "zip 里没有 JSON",
                 lambda: importer.parse_export(
                     zip_bytes("readme.txt", b"hello"), "x.zip"))
    expect_error("import.bad_zip", "坏 zip",
                 lambda: importer.parse_export(b"PK\x03\x04garbage", "x.zip"))
    expect_error("import.bad_json", "坏 JSON",
                 lambda: importer.parse_export(b"{oops", "x.json"))
    expect_error("import.unknown_format", "认不出的结构",
                 lambda: importer.parse_export(b'{"hello": 1}', "x.json"))
    expect_error("import.unknown_format", "顶层是字符串",
                 lambda: importer.parse_export(b'"hello"', "x.json"))
    expect_error("import.empty", "空数组",
                 lambda: importer.parse_export(b"[]", "x.json"))
    expect_error("import.empty", "空对话",
                 lambda: importer.parse_export(
                     b'[{"chat_messages": []}]', "x.json"))

    # 压缩比异常（2MB 的可压缩内容 ≈ 上千倍）
    bomb = zip_bytes("conversations.json",
                     json.dumps(["a" * 2_000_000]).encode())
    expect_error("import.zip_too_large", "压缩比异常被拒绝",
                 lambda: importer.parse_export(bomb, "bomb.zip"))

    # 原始大小上限：临时调小常量，别真的造 256MB
    old = importer.MAX_RAW_BYTES
    try:
        importer.MAX_RAW_BYTES = 10
        expect_error("import.too_big", "超过原始大小上限",
                     lambda: importer.parse_export(b"x" * 20, "x.json"))
    finally:
        importer.MAX_RAW_BYTES = old


# ── 6. 分片 / 嵌套 zip ─────────────────────────────────────────────


def test_sharded_zip() -> None:
    print("── 6. 分片导出 ────────────────────────────────────")
    raw = zip_many({
        "manifest.json": payload({"version": 1}),
        "conversations-010.json": payload([conv_variant("c-3", "三")]),
        "conversations-002.json": payload([conv_variant("c-2", "二")]),
        "conversations-000.json": payload([conv_variant("c-0", "零"),
                                           conv_variant("c-1", "一")]),
    })
    parsed = importer.parse_export(raw, "chatgpt-export.zip")
    titles = [c["title"] for c in parsed["conversations"]]
    check(len(titles) == 4, "三片全读，不漏不重", str(titles))
    check(titles == ["零", "一", "二", "三"],
          "按分片编号的数字序合并（010 在 002 后面）", str(titles))
    check(parsed["format"] == "chatgpt", "分片仍是 chatgpt 形",
          parsed["format"])
    check(parsed["message_count"] ==
          sum(len(c["messages"]) for c in parsed["conversations"]),
          "消息计数覆盖所有分片")

    # 分片放在子目录里也要认
    nested_dirs = zip_many({
        "export/conversations-000.json": payload([conv_variant("d-0", "子目录")]),
        "export/conversations-001.json": payload([conv_variant("d-1", "子目录二")]),
    })
    parsed = importer.parse_export(nested_dirs, "dirs.zip")
    check(len(parsed["conversations"]) == 2, "子目录里的分片也能找到",
          str(len(parsed["conversations"])))


def test_nested_zip() -> None:
    print("── 7. 嵌套 zip（Privacy Portal）───────────────────")
    inner = zip_many({
        "manifest.json": payload({"version": 1}),
        "conversations-000.json": payload([conv_variant("n-0", "嵌套甲")]),
        "conversations-001.json": payload([conv_variant("n-1", "嵌套乙")]),
    })
    outer = zip_many({
        "user.json": payload({"email": "x@example.com"}),
        "Ads__abc-chatgpt-0001.zip": zip_bytes(
            "ads.json", payload({"ads": []})),
        "Conversations__abc-chatgpt-0001.zip": inner,
    })
    parsed = importer.parse_export(outer, "Conversations__abc-chatgpt-0001.zip")
    check(len(parsed["conversations"]) == 2, "外层套一层 zip 也能读全",
          str(len(parsed["conversations"])))
    check([c["title"] for c in parsed["conversations"]] == ["嵌套甲", "嵌套乙"],
          "嵌套里的分片顺序正确")
    check(parsed["title"] == "导入的对话",
          "Privacy Portal 的批次号不当书名", parsed["title"])

    # 对话 zip 坏了：必须报错，不能退回去把 user.json / Ads 当对话读
    bad_outer = zip_many({
        "user.json": payload({"email": "x@example.com"}),
        "Conversations__bad-chatgpt-0001.zip": b"PK\x03\x04garbage",
    })
    expect_error("import.bad_zip", "嵌套的对话 zip 坏了要报错",
                 lambda: importer.parse_export(bad_outer, "x.zip"))

    # 嵌套超过深度上限：明确报错，不无限递归
    deep = zip_bytes("conversations.json", payload([conv_variant("deep", "深")]))
    for i in range(importer.MAX_ZIP_DEPTH + 1):
        deep = zip_bytes(f"Conversations__d{i}.zip", deep)
    expect_error("import.zip_missing_json", "嵌套太深时明确报错",
                 lambda: importer.parse_export(deep, "deep.zip"))


# ── 8. 落盘 + 适配器 ────────────────────────────────────────────────


def test_write_and_read() -> None:
    print("── 8. 落盘 / 逐段成书 / 去重 / 适配器 ─────────────")
    root = Path(tempfile.mkdtemp()) / "imports"
    raw = payload(claude_export())
    first = importer.import_bytes(raw, "mine.json", imports_root=root)
    check(first["duplicate"] is False, "首次导入不是 duplicate")
    books = first["books"]
    check(len(books) == 2, "两段对话各成一本", str(len(books)))
    check(all(re.fullmatch(r"[0-9a-f]{32}", b["session_id"])
              for b in books), "每本书 sid 是 32 位小写十六进制")
    check(all(Path(b["path"]).is_file() for b in books), "两本都已落盘")
    check(len(list(root.glob("*.jsonl"))) == 2, "磁盘上是两个文件")
    check(first["conversations"] == 2, "聚合计数：两段对话")

    again = importer.import_bytes(raw, "renamed.json", imports_root=root)
    check(all(b["duplicate"] for b in again["books"]),
          "同一字节再导入 → 逐本 duplicate")
    check([b["session_id"] for b in again["books"]] ==
          [b["session_id"] for b in books], "sid 内容寻址稳定")
    check(len(list(root.glob("*.jsonl"))) == 2, "没有生成额外文件")

    src = ImportedSource(root)
    sessions = dict(src.list_sessions())
    check(len(sessions) == 2, "适配器列出两本书", str(list(sessions.values())))
    check(sessions[books[0]["session_id"]] == "第一段",
          "第一本用对话标题", sessions.get(books[0]["session_id"]))
    check(sessions[books[1]["session_id"]] == "第二段",
          "第二本用对话标题", sessions.get(books[1]["session_id"]))
    for b in books:
        session = src.read_session(b["session_id"])
        check(len(session.blocks) > 0,
              f"《{b['title']}》能读", str(len(session.blocks)))
        spans = src.conversations_of(b["session_id"])
        check(len(spans) == 1,
              f"《{b['title']}》只有一个对话边界", str(len(spans)))
        check(spans[0]["first_block_id"].endswith(":0"), "边界是块 id")

    # 只勾一段 = 同一本书（sid 与整包导入时一致），不是另一本。
    only = importer.import_bytes(raw, "mine.json", imports_root=root,
                                 picks=[0])
    check(len(only["books"]) == 1, "只勾一段 → 一本")
    check(only["books"][0]["session_id"] == books[0]["session_id"],
          "子集导入的 sid 与整包导入同一段一致")

    # 坏行 / 坏文件不能拖垮适配器
    bad = root / ("f" * 32 + ".jsonl")
    bad.write_text("not json\n{\"id\":\"m1\",\"role\":\"human\",\"text\":\"活下来\"}\n",
                   encoding="utf-8")
    titles = dict(src.list_sessions())
    check(bad.stem in titles, "坏 meta 的文件仍能列出（标题为空）")
    try:
        s = src.read_session(bad.stem)
        check(len(s.blocks) == 1, "坏行被跳过，好行仍能读")
    except Exception as exc:                    # noqa: BLE001
        check(False, "坏行被跳过，好行仍能读", f"{type(exc).__name__}: {exc}")

    # 删除后适配器看不到
    Path(books[0]["path"]).unlink()
    check(books[0]["session_id"] not in dict(src.list_sessions()),
          "删除后不再列出")


def test_upsert_and_legacy() -> None:
    print("── 9. 续聊 upsert / 旧合并书不更新 ────────────────")
    root = Path(tempfile.mkdtemp()) / "imports"
    c1 = linear_chatgpt("c1", "甲", [("user", "问一"), ("assistant", "答一")])
    c2 = linear_chatgpt("c2", "乙", [("user", "问二"), ("assistant", "答二")])
    raw = payload([c1, c2])
    first = importer.import_bytes(raw, "x.json", imports_root=root)
    sid1 = first["books"][0]["session_id"]
    old_ids = [m["id"] for m in
               importer.parse_export(raw)["conversations"][0]["messages"]]
    old_at = json.loads((root / f"{sid1}.jsonl").read_text(
        encoding="utf-8").split("\n", 1)[0])["imported_at"]

    # 续聊：同一 conversation_id、消息变长 → 原地更新，sid / 旧消息 id 不变
    c1b = linear_chatgpt("c1", "甲", [
        ("user", "问一"), ("assistant", "答一"), ("user", "追问")])
    out = importer.import_bytes(payload([c1b, c2]), "x.json",
                                imports_root=root)
    b1 = next(b for b in out["books"] if b["source_id"] == "c1")
    check(b1["status"] == "updated", "续聊标记为 updated", b1["status"])
    check(b1["session_id"] == sid1, "更新沿用旧 sid", b1["session_id"])
    meta = json.loads((root / f"{sid1}.jsonl").read_text(
        encoding="utf-8").split("\n", 1)[0])
    check(meta["imported_at"] == old_at, "imported_at 不变")
    new_ids = [json.loads(line)["id"]
               for line in (root / f"{sid1}.jsonl").read_text(
                   encoding="utf-8").splitlines()[1:] if line.strip()]
    check(all(mid in new_ids for mid in old_ids), "旧消息 id 一个不丢")
    check(len(new_ids) == 3, "追加的一条也写进去了", str(len(new_ids)))

    # 变短：拒绝更新，且整批不写盘
    expect_error("import.merge_shorter", "新对话比书里短 → 拒绝",
                 lambda: importer.import_bytes(
                     payload([c1, c2]), "x.json", imports_root=root))
    check(len(list(root.glob("*.jsonl"))) == 2, "拒绝时没有多写文件")

    # 旧版「多段合并成一本」：不原地更新，改为新建独立书
    legacy_root = Path(tempfile.mkdtemp()) / "imports"
    legacy_root.mkdir(parents=True)
    parsed = importer.parse_export(payload([c1, c2]), "old.json")
    legacy_sid = "a" * 32
    importer._write_jsonl(parsed, legacy_sid, "old.json", 123,
                          legacy_root, "2026-01-01T00:00:00.000Z")
    legacy_before = (legacy_root / f"{legacy_sid}.jsonl").read_bytes()
    mixed = importer.import_bytes(payload([c1, c2]), "old.json",
                                  imports_root=legacy_root)
    check(len(mixed["books"]) == 2, "旧合并书存在时仍逐段新建",
          str(len(mixed["books"])))
    check((legacy_root / f"{legacy_sid}.jsonl").read_bytes() == legacy_before,
          "旧合并书一个字节都没改")
    check(len(list(legacy_root.glob("*.jsonl"))) == 3,
          "磁盘上 = 旧合并书 + 两本新书")


def main() -> int:
    test_claude()
    test_wrapper()
    test_chatgpt()
    test_content_variants()
    test_assets()
    test_assets_placeholder_json()
    test_ids()
    test_containers()
    test_sharded_zip()
    test_nested_zip()
    test_write_and_read()
    test_upsert_and_legacy()
    print()
    if failures:
        print(f"FAILED {len(failures)}:")
        for f in failures:
            print("  -", f)
        return 1
    print("所有导入解析测试通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
