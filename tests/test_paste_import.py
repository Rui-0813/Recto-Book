"""书签 / 粘贴导入的测试。

覆盖三块：
    1. 纯文本切分（有说话人标记 / 没有标记）
    2. import_messages 落盘与判重
    3. POST /api/import/paste 的 token 闸与 CORS 预检

不联网、不碰真实书库。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_paste_import.py
"""

from __future__ import annotations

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
from book import api, importer, overrides, paste, remoteimg  # noqa: E402
from book.sources.imported import ImportedSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class QuietHandler(run.Handler):
    def log_message(self, *args):
        pass


class Server:
    def __init__(self):
        handler = partial(QuietHandler, directory=str(run.WEB))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.host, self.port = self.httpd.server_address[:2]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    def post(self, path: str, payload, headers: dict | None = None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"http://{self.host}:{self.port}{path}", data=body,
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST")
        return self._send(req)

    def options(self, path: str, origin: str):
        req = urllib.request.Request(
            f"http://{self.host}:{self.port}{path}",
            headers={"Origin": origin,
                     "Access-Control-Request-Method": "POST",
                     "Access-Control-Request-Headers": "x-recto-token"},
            method="OPTIONS")
        return self._send(req)

    @staticmethod
    def _send(req):
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
                data = json.loads(raw.decode("utf-8")) if raw else {}
                return r.status, data, dict(r.headers)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                data = {}
            return e.code, data, dict(e.headers)
        except Exception as exc:                    # noqa: BLE001
            return 0, {"error": f"{type(exc).__name__}: {exc}"}, {}

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_split() -> None:
    print("── 1. 纯文本切分 ──────────────────────────────────")
    text = "\n".join([
        "AI 生成可能有误 请核实",
        "你",
        "什么是 PDF？",
        "豆包",
        "概率密度函数，是 CDF 的导数。",
        "你：那积分呢？",
        "豆包",
        "在区间上积分等于概率。",
    ])
    got = paste.split_plain(text)
    roles = [m["role"] for m in got["messages"]]
    check(roles == ["human", "assistant", "human", "assistant"],
          "有标签时按标签切", str(roles))
    check(got["needs_roles"] is False, "有标签时不需要人工确认")
    check(all("生成可能有误" not in m["text"] for m in got["messages"]),
          "页面噪音行被丢掉")

    # 真实样本的形状：整页复制，没有标签，只有空行
    blocks = "\n\n".join([
        "翻译题目",
        "2.18 设随机变量 X 的概率密度函数如下，画出图像并求概率：\\(f(x)=1/36\\)",
        "💡解答\n\n对 0<x<3 求导得到 PDF。",
        "2.25 Suppose that K follows the uniform distribution.",
    ])
    got = paste.split_plain(blocks)
    check(got["needs_roles"] is True, "没有标签时标记为需要人工确认")
    check(len(got["messages"]) == 4, "按空行切成 4 段",
          str(len(got["messages"])))
    check(got["messages"][0]["role"] == "human", "短命令被猜成用户",
          got["messages"][0]["role"])
    check(got["messages"][2]["role"] == "assistant", "💡 开头的被猜成回答",
          got["messages"][2]["role"])

    empty = paste.split_plain("   \n\n  ")
    check(empty["messages"] == [], "全空白 → 0 条")


def test_import(root: Path) -> None:
    print("\n── 2. 落盘 / 判重 ────────────────────────────────")
    from book import importer
    msgs = [
        {"role": "human", "text": "你好"},
        {"role": "assistant", "text": "你好，有什么可以帮你？"},
    ]
    first = importer.import_messages(msgs, "测试对话",
                                     imports_root=root / "imports")
    check(first["ok"] and not first["duplicate"], "首次导入成功")
    check(first["messages"] == 2, "消息数正确", str(first["messages"]))
    path = root / "imports" / f"{first['session_id']}.jsonl"
    check(path.exists(), "jsonl 已写出")
    lines = path.read_text(encoding="utf-8").splitlines()
    check(json.loads(lines[0])["type"] == "meta", "首行是 meta")
    check(json.loads(lines[1])["role"] == "human", "第二条是用户消息")

    again = importer.import_messages(msgs, "测试对话",
                                     imports_root=root / "imports")
    check(again["duplicate"] is True, "同内容重复导入 → duplicate")
    check(again["session_id"] == first["session_id"], "sid 相同")

    try:
        importer.import_messages([], "", imports_root=root / "imports")
        check(False, "空消息应报错")
    except Exception as exc:                     # noqa: BLE001
        check(getattr(exc, "err_code", "") == "import.paste_empty",
              "空消息 → import.paste_empty", str(exc))

    # 内容变了（模拟"图片下载到本地"）→ 原地重写，消息 id 不能变
    old_ids = [json.loads(x)["id"] for x in lines[1:]]
    old_at = json.loads(lines[0])["imported_at"]
    changed = [{"role": "human", "text": "你好 ![图片](/media/x/a.png)"},
               {"role": "assistant", "text": "你好，有什么可以帮你？"}]
    upd = importer.import_messages(
        changed, "测试对话", imports_root=root / "imports",
        sid=first["session_id"], id_key="你好\x00你好，有什么可以帮你？")
    check(upd["updated"] is True and upd["duplicate"] is False,
          "内容变化 → 原地更新", str(upd.get("updated")))
    new_lines = path.read_text(encoding="utf-8").splitlines()
    new_ids = [json.loads(x)["id"] for x in new_lines[1:]]
    check(old_ids == new_ids, "更新后消息 id 不变（划线不丢）")
    check(json.loads(new_lines[0])["imported_at"] == old_at,
          "更新不改变导入时间")
    check("/media/x/a.png" in path.read_text(encoding="utf-8"),
          "新内容已写入")

    # 内容完全一样 → 仍然判定为重复，不重写
    same = importer.import_messages(
        changed, "测试对话", imports_root=root / "imports",
        sid=first["session_id"], id_key="你好\x00你好，有什么可以帮你？")
    check(same["duplicate"] is True and same["updated"] is False,
          "内容相同 → duplicate", json.dumps(same.get("duplicate")))


def test_images(root: Path) -> None:
    print("\n── 2b. 远程图片落盘 ──────────────────────────────")
    import http.server

    src = root / "imgsrc"
    src.mkdir(exist_ok=True)
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    (src / "a.png").write_bytes(png)

    class QuietFile(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                partial(QuietFile, directory=str(src)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    try:
        check(remoteimg._is_public_host("127.0.0.1") is False,
              "默认拒绝内网地址")
        old = remoteimg._is_public_host
        remoteimg._is_public_host = lambda h: True   # 测试里放行本机
        try:
            url = f"http://127.0.0.1:{port}/a.png"
            out, n = remoteimg.localize(
                [f"[图片]({url})"], media_root=root / "media", subdir="sid1")
            check(n == 1, "下载成功 1 张", str(n))
            check(out[0].startswith("![图片](/media/sid1/"),
                  "正文改成本地路径", out[0])
            name = out[0].split("/media/sid1/")[1].rstrip(")")
            saved = root / "media" / "sid1" / name
            check(saved.exists() and saved.read_bytes() == png,
                  "落盘内容一致")

            bad = f"http://127.0.0.1:{port}/nope.png"
            out2, n2 = remoteimg.localize(
                [f"[图片]({bad})"], media_root=root / "media", subdir="sid2")
            check(n2 == 0 and out2[0].startswith("[图片](http"),
                  "下载失败保留原链接", out2[0][:40])

            # 本地图片要变成**块**（正文卡片 + 页边栏大图），不能埋在文字里
            from book.sources.imported import ImportedSource
            rec = importer.import_messages(
                [{"role": "human",
                  "text": "前 ![图片](/media/sid1/a.png) 后"}],
                "图片书", imports_root=root / "imports")
            sess = ImportedSource(root / "imports").read_session(
                rec["session_id"])
            kinds = [b.kind for b in sess.blocks]
            check(kinds == ["text", "image", "text"],
                  "消息按图片切成块", str(kinds))
            check(sess.blocks[1].image_url == "/media/sid1/a.png",
                  "图片块带着本地 URL", sess.blocks[1].image_url)
        finally:
            remoteimg._is_public_host = old
    finally:
        httpd.shutdown()
        httpd.server_close()


def _chatgpt_export_json(conv_id: str, title: str) -> bytes:
    """最小 ChatGPT 导出：一段 4 条消息的对话，助手那条带一张图（包里没图）。"""
    def msg(mid, role, parts, ctype="text"):
        return {"id": mid, "author": {"role": role}, "create_time": 1.0,
                "metadata": {}, "recipient": "all",
                "content": {"content_type": ctype, "parts": parts}}
    nodes = [
        ("root", None, None),
        ("n1", "root", msg("m-u1", "user", ["你好"])),
        ("n2", "n1", msg("m-a1", "assistant", [
            "看这个",
            {"content_type": "image_asset_pointer",
             "asset_pointer": "sediment://file_00000000a5a0820cb9553d5e94d472aa",
             "width": 64, "height": 64},
        ], ctype="multimodal_text")),
        ("n3", "n2", msg("m-u2", "user", ["继续"])),
        ("n4", "n3", msg("m-a2", "assistant", ["好的"])),
    ]
    mapping = {}
    for i, (nid, parent, m) in enumerate(nodes):
        mapping[nid] = {
            "id": nid, "parent": parent, "message": m,
            "children": [nodes[i + 1][0]] if i + 1 < len(nodes) else [],
        }
    conv = {"id": conv_id, "title": title, "mapping": mapping,
            "current_node": "n4", "create_time": 1.0, "update_time": 2.0}
    return json.dumps([conv], ensure_ascii=False).encode("utf-8")


def test_merge(root: Path) -> None:
    print("\n── 2c. ChatGPT 导出书 + 书签补图/续聊 ───────────────")
    from book import importer
    conv_id = "6b308d02-83d0-83ee-85e5-ff82060cb698"
    imports = root / "imports"
    media = root / "media"
    got = importer.import_bytes(_chatgpt_export_json(conv_id, "导出对话"),
                                "conversations.json", imports_root=imports,
                                media_root=media, lang="zh")
    book = got["books"][0]
    sid = book["session_id"]
    check(book["status"] == "created", "导出文件导入成书", book["status"])
    path = imports / f"{sid}.jsonl"
    before = [json.loads(x)
              for x in path.read_text(encoding="utf-8").splitlines()]
    old_ids = [x.get("id") for x in before[1:]]
    old_texts = [x.get("text") for x in before[1:]]
    check("（图片没有包含在导出文件中）" in old_texts[1],
          "ZIP 没图 → 书里是缺图占位")
    check(before[0]["conversations"][0]["source_id"] == conv_id,
          "meta 记着 ChatGPT 对话 id")

    # 书签抓到的同一段对话：图片已经是本地化的 /media/<旧 sid>/...
    shown_img = f"![图片](/media/{sid}/img1.png)"
    msgs = [
        {"role": "human", "text": "你好"},
        {"role": "assistant", "text": "看这个\n\n" + shown_img},
        {"role": "human", "text": "继续"},
        {"role": "assistant", "text": "好的"},
    ]
    merged = importer.merge_paste_into_book(
        sid, msgs, source_id=conv_id, imports_root=imports)
    check(bool(merged) and merged["updated"] is True,
          "书签抓取 → 原地更新", str(merged and merged.get("updated")))
    check(merged["session_id"] == sid, "沿用旧 sid（还是同一本书）")
    check(merged["filled_images"] == 1, "缺图占位换成真图 1 张",
          str(merged.get("filled_images")))
    after = [json.loads(x)
             for x in path.read_text(encoding="utf-8").splitlines()]
    after_ids = [x.get("id") for x in after[1:]]
    check(after_ids[:len(old_ids)] == old_ids, "旧消息 id 不变（划线不丢）")
    check(after[2]["text"] == "看这个\n\n" + shown_img,
          "正文保留导出版本，只把占位换成图", after[2]["text"])
    check(after[1]["text"] == old_texts[0], "没图的用户消息原样保留")
    check(after[0]["imported_at"] == before[0]["imported_at"],
          "更新不改导入时间")

    again = importer.merge_paste_into_book(
        sid, msgs, source_id=conv_id, imports_root=imports)
    check(again["duplicate"] is True and again["updated"] is False,
          "再点一次、内容相同 → duplicate")

    # 续聊：导出之后又聊的新消息追加到末尾
    more = msgs + [{"role": "human", "text": "再问一句"},
                   {"role": "assistant", "text": "回答"}]
    cont = importer.merge_paste_into_book(
        sid, more, source_id=conv_id, imports_root=imports)
    check(cont["updated"] is True and cont["appended"] == 2,
          "新消息追加到末尾", str(cont.get("appended")))
    tail = [json.loads(x)
            for x in path.read_text(encoding="utf-8").splitlines()][1:]
    check(len(tail) == 6 and tail[-1]["text"] == "回答", "书里 6 条消息",
          str(len(tail)))
    check([x["id"] for x in tail[:len(old_ids)]] == old_ids,
          "追加后旧消息 id 仍不变")

    # 页面没加载全（比书里少）→ 拒绝，不丢消息
    try:
        importer.merge_paste_into_book(
            sid, msgs[:1], source_id=conv_id, imports_root=imports)
        check(False, "更短的抓取应报错")
    except Exception as exc:                     # noqa: BLE001
        check(getattr(exc, "err_code", "") == "import.merge_shorter",
              "更短的抓取 → import.merge_shorter", str(exc))

    # 角色错位 → 拒绝合并（条数相同，先过短度检查）
    bad = [{"role": "assistant", "text": "你好"}] + more[1:]
    try:
        importer.merge_paste_into_book(
            sid, bad, source_id=conv_id, imports_root=imports)
        check(False, "角色错位应报错")
    except Exception as exc:                     # noqa: BLE001
        check(getattr(exc, "err_code", "") == "import.paste_mismatch",
              "角色错位 → import.paste_mismatch", str(exc))

    # 书签先导入（书架上还没有导出书）→ 也带 source_id，进 source_index
    rec = importer.import_messages(
        [{"role": "human", "text": "新的对话"},
         {"role": "assistant", "text": "回答"}],
        "书签新书", imports_root=imports, source_id="uuid-bookmark-only")
    idx = importer.source_index(imports)
    check("uuid-bookmark-only" in idx and
          idx["uuid-bookmark-only"]["conv_count"] == 1,
          "书签新建的书进了 source_index")
    meta_new = json.loads(
        (imports / f"{rec['session_id']}.jsonl")
        .read_text(encoding="utf-8").splitlines()[0])
    check(meta_new["conversations"][0]["source_id"] == "uuid-bookmark-only",
          "书签书 meta 记下 source_id")
    import hashlib
    want = "m" + hashlib.sha1(b"uuid-bookmark-only").hexdigest()[:12] + "00000"
    check(json.loads((imports / f"{rec['session_id']}.jsonl")
                     .read_text(encoding="utf-8").splitlines()[1])["id"]
          == want, "书签书的块 ID 和导出路径同一套派生")

    # HTTP 入口：api.import_paste 带 source_id → 命中导出书并合并
    conv2 = "11111111-2222-3333-4444-555555555555"
    got2 = importer.import_bytes(_chatgpt_export_json(conv2, "第二段"),
                                 "conversations.json", imports_root=imports,
                                 media_root=media, lang="zh")
    sid2 = got2["books"][0]["session_id"]
    old_source, old_lib = api._source, run.paths.library_root
    try:
        api._source = SourceRegistry([ImportedSource(imports)])
        run.paths.library_root = lambda: root
        res = api.import_paste({
            "messages": [
                {"role": "human", "text": "你好"},
                {"role": "assistant",
                 "text": f"看这个\n\n![图片](/media/{sid2}/img.png)"},
                {"role": "human", "text": "继续"},
                {"role": "assistant", "text": "好的"},
            ],
            "source": "chatgpt", "source_id": conv2,
            "title": "第二段",
            "filename": "https://chatgpt.com/c/" + conv2,
        })
        check(res["session_id"] == sid2 and res["updated"] is True,
              "api.import_paste 带 source_id → 更新旧导出书",
              str(res.get("session_id") == sid2) + " " + str(res.get("updated")))
        check(str(res.get("book_id", "")).startswith("b-"), "返回书 id")
    finally:
        api._source = old_source
        run.paths.library_root = old_lib


def test_http() -> None:
    print("\n── 3. HTTP：token / CORS ─────────────────────────")
    old_source = api._source
    old_load, old_save, old_mtime = overrides.load, overrides.save, overrides.mtime
    old_arrange_load = api.arrange.load
    old_library_root = run.paths.library_root
    try:
        with tempfile.TemporaryDirectory(prefix="paste-http-test-") as tmp:
            root = Path(tmp)
            api._source = SourceRegistry([ImportedSource(root / "imports")])
            api._cache.clear()
            api._library_cache = None
            overrides.load = lambda r=None: old_load(r if r else root)
            overrides.save = lambda d, r=None: old_save(d, r if r else root)
            overrides.mtime = lambda r=None: old_mtime(r if r else root)
            api.arrange.load = lambda: {}
            run.paths.library_root = lambda: root

            srv = Server()
            try:
                token = run.paste_token()
                payload = {"messages": [
                    {"role": "human", "text": "一"},
                    {"role": "assistant", "text": "二"},
                ]}

                status, data, _ = srv.post("/api/import/paste", payload)
                check(status == 403 and
                      data.get("code") == "import.paste_forbidden",
                      "没带 token → 403", f"{status} {data.get('code')}")

                status, data, _ = srv.post("/api/import/paste", payload,
                                           {"X-Recto-Token": "wrong"})
                check(status == 403, "错 token → 403", str(status))

                status, data, headers = srv.post(
                    "/api/import/paste", payload,
                    {"X-Recto-Token": token,
                     "Origin": "https://www.doubao.com"})
                check(status == 200 and data.get("ok"), "带对 token → 200",
                      json.dumps(data)[:120])
                check(data.get("book_id", "").startswith("b-"), "返回书 id")
                check(headers.get("Access-Control-Allow-Origin") ==
                      "https://www.doubao.com",
                      "响应带 CORS 头", str(headers.get(
                          "Access-Control-Allow-Origin")))

                status, _, headers = srv.options(
                    "/api/import/paste", "https://www.doubao.com")
                check(status == 204, "白名单来源的预检 → 204", str(status))
                check(headers.get("Access-Control-Allow-Origin") ==
                      "https://www.doubao.com", "预检带 ACAO")

                status, _, headers = srv.options(
                    "/api/import/paste", "https://evil.example")
                check(status == 204 and
                      "Access-Control-Allow-Origin" not in headers,
                      "陌生来源的预检不放行")

                status, _, _ = srv.options("/api/app/quit",
                                           "https://www.doubao.com")
                check(status == 501, "其它端点不支持 OPTIONS", str(status))
            finally:
                srv.close()
    finally:
        api._source = old_source
        overrides.load, overrides.save, overrides.mtime = \
            old_load, old_save, old_mtime
        api.arrange.load = old_arrange_load
        run.paths.library_root = old_library_root


def main() -> int:
    test_split()
    with tempfile.TemporaryDirectory(prefix="paste-test-") as tmp:
        test_import(Path(tmp))
        test_images(Path(tmp))
        test_merge(Path(tmp))
    test_http()
    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败：" + "、".join(failures))
        return 1
    print("[OK] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
