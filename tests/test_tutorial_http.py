"""内置教程的 HTTP 契约 —— 真服务器、真静态目录、内存里的假标注。

覆盖四件事：
  1. 书架第一组是教程；
  2. 教程能按书打开，十四章都在；
  3. 全库搜索命中教程；
  4. 标注能存回教程（只读 ≠ 不能划线），而任何编辑动作都被 400 拒绝。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_tutorial_http.py
"""

from __future__ import annotations

import functools
import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

import run  # noqa: E402
from book import api  # noqa: E402
from book.sources.builtin import (  # noqa: E402
    BuiltinSource, TUTORIAL_SID, TUTORIAL_SID_EN,
)
from book.sources.registry import SourceRegistry  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    print(f"[{'  OK  ' if cond else ' FAIL '}] {label}"
          + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class QuietHandler(run.Handler):
    def log_message(self, *args):
        pass


def get_json(base: str, path: str, headers: dict | None = None):
    req = urllib.request.Request(base + path, headers=headers or {})
    with urllib.request.urlopen(req) as r:
        return r.status, json.load(r)


def post_json(base: str, path: str, body: dict):
    req = urllib.request.Request(
        base + path, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def main() -> int:
    old_source = api._source
    old_ov, old_arr = api.overrides.load, api.arrange.load
    old_load = api.store.load_annotations
    old_save = api.store.save_annotations
    old_ver = api.store.annotations_version

    anns: list = []

    def save_anns(items, root=None):
        anns.clear()
        anns.extend(items)

    try:
        api._source = SourceRegistry([BuiltinSource()])
        api.overrides.load = lambda: {}
        api.arrange.load = lambda: {}
        api.store.load_annotations = lambda root=None: list(anns)
        api.store.save_annotations = save_anns
        api.store.annotations_version = lambda root=None: "v-test"
        api._cache.clear()
        api._library_cache = None

        handler = functools.partial(QuietHandler, directory=str(run.WEB))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        try:
            print("── 1. 书架 ────────────────────────────────────────")
            status, lib = get_json(base, "/api/library")
            groups = lib.get("groups") or []
            check(status == 200 and groups and groups[0]["id"] == "g-tutorial",
                  "教程组排第一", repr([g.get("id") for g in groups]))
            book_id = (lib.get("tutorial") or {}).get("book_id") or ""
            check(bool(book_id), "payload 给出教程书 id", book_id)

            print("\n── 2. 打开教程 ────────────────────────────────────")
            status, book = get_json(base, "/api/book/" + urllib.parse.quote(book_id))
            check(status == 200 and book.get("builtin") is True,
                  "book_payload.builtin = true")
            check(len(book.get("chapters") or []) == 14, "十四章都在",
                  f"{len(book.get('chapters') or [])} 章")
            check(any(u.get("kind") == "image" and u.get("image_url")
                      for u in book.get("units") or []),
                  "教程图片块带预置 URL")
            check(any(u.get("placement") == "card" for u in book.get("units") or []),
                  "示例工具卡进入正文")

            print("\n── 3. 搜索 ────────────────────────────────────────")
            q = urllib.parse.quote("页边栏")
            status, hit = get_json(base, "/api/search?q=" + q)
            titles = [g.get("book_title") for g in hit.get("groups") or []]
            check(status == 200 and "新手教程" in titles,
                  "搜索命中教程", repr(titles))

            print("\n── 3b. 语言 cookie 切到英文 ───────────────────────")
            en = {"Cookie": "acb.lang=en"}
            status, lib_en = get_json(base, "/api/library", en)
            g_en = (lib_en.get("groups") or [{}])[0]
            check(status == 200 and g_en.get("title") == "Getting Started",
                  "英文组名", str(g_en.get("title")))
            check(lib_en.get("tutorial", {}).get("session_id") == TUTORIAL_SID_EN,
                  "英文教程会话 id", str(lib_en.get("tutorial")))
            en_book_id = (lib_en.get("tutorial") or {}).get("book_id") or ""
            status, en_book = get_json(
                base, "/api/book/" + urllib.parse.quote(en_book_id), en)
            check(status == 200 and en_book.get("builtin") is True,
                  "英文教程可打开")
            check(len(en_book.get("chapters") or []) == 14,
                  "英文教程 14 章", f"{len(en_book.get('chapters') or [])} 章")
            check(en_book.get("session", {}).get("cwd") == "Built-in tutorial",
                  "英文来源落款", str(en_book.get("session", {}).get("cwd")))

            q_en = urllib.parse.quote("rail")
            status, hit_en = get_json(base, "/api/search?q=" + q_en, en)
            titles_en = [g.get("book_title") for g in hit_en.get("groups") or []]
            check(status == 200 and "Getting Started" in titles_en,
                  "英文搜索命中英文教程", repr(titles_en))
            check("新手教程" not in titles_en,
                  "英文搜索不会带出中文教程", repr(titles_en))

            status, lib_zh = get_json(base, "/api/library")
            check((lib_zh.get("groups") or [{}])[0].get("title") == "开始使用",
                  "不带 cookie 时默认仍是中文")

            print("\n── 4. 标注往返 ────────────────────────────────────")
            anchor = "tut-01-a:0.0"
            status, saved = post_json(base, "/api/annotations", {
                "book": TUTORIAL_SID,
                "base_version": "v-test",
                "annotations": [{
                    "ann_id": "a-test-1", "book": TUTORIAL_SID,
                    "anchor": anchor, "offset": 0, "length": 4,
                    "quote": {"exact": "这是一个", "prefix": "", "suffix": ""},
                    "kind": "highlight", "color": "important",
                }],
            })
            check(status == 200 and saved.get("saved") == 1,
                  "教程标注保存成功", repr(saved))
            status, got = get_json(base, "/api/annotations")
            items = got.get("annotations") or []
            check(any(a.get("ann_id") == "a-test-1" for a in items),
                  "教程标注能读回")

            print("\n── 5. 编辑被拒 ────────────────────────────────────")
            for body in (
                {"action": "rename_view_book", "book_id": book_id, "title": "x"},
                {"action": "rename_part", "session_id": TUTORIAL_SID, "title": "x"},
                {"action": "rename_chapter", "session_id": TUTORIAL_SID,
                 "start_index": 0, "title": "x"},
            ):
                status, res = post_json(base, "/api/edit", body)
                check(status == 400 and "内置" in (res.get("error") or ""),
                      f"{body['action']} 被 400 拒绝",
                      res.get("error", ""))
        finally:
            httpd.shutdown()
            httpd.server_close()
    finally:
        api._source = old_source
        api.overrides.load, api.arrange.load = old_ov, old_arr
        api.store.load_annotations = old_load
        api.store.save_annotations = old_save
        api.store.annotations_version = old_ver
        api._cache.clear()
        api._library_cache = None

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[PASS] 教程的 HTTP 契约正确")
    return 0


if __name__ == "__main__":
    sys.exit(main())
