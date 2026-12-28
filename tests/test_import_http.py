"""导入接口的 HTTP 端到端测试 —— 真 ThreadingHTTPServer。

覆盖：
    - POST /api/import 原始字节上传
    - 重复导入返回 duplicate
    - 坏 JSON → 400 + import.bad_json
    - 超过 MAX_RAW_BYTES → 413 + import.too_big
    - /api/library 立刻出现「导入的对话」组
    - POST /api/import/delete 删除后可消失

不联网、不碰真实书库。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_import_http.py
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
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
from book import api, overrides  # noqa: E402
from book.sources.imported import ImportedSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


EXPORT = [
    {"name": "导入测试", "chat_messages": [
        {"sender": "human", "text": "问"},
        {"sender": "assistant", "text": "答"},
    ]},
]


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

    def request(self, path: str, data: bytes | None = None,
                headers: dict | None = None, method: str = "POST"):
        req = urllib.request.Request(
            f"http://{self.host}:{self.port}{path}", data=data,
            headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception as exc:                    # noqa: BLE001
            return 0, {"error": f"{type(exc).__name__}: {exc}"}

    def import_bytes(self, raw: bytes, name: str):
        return self.request(
            f"/api/import?name={urllib.parse.quote(name)}", raw,
            {"Content-Type": "application/octet-stream"})

    def get_raw(self, path: str):
        req = urllib.request.Request(
            f"http://{self.host}:{self.port}{path}", method="GET")
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.headers.get_content_type(), r.read()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def main() -> int:
    old_source = api._source
    old_load, old_save, old_mtime = overrides.load, overrides.save, overrides.mtime
    old_arrange_load = api.arrange.load
    old_library_root = run.paths.library_root
    try:
        with tempfile.TemporaryDirectory(prefix="import-http-test-") as tmp:
            root = Path(tmp)
            imports_root = root / "imports"
            api._source = SourceRegistry([ImportedSource(imports_root)])
            api._cache.clear()
            api._library_cache = None

            # 隔离 overrides / shelf / 上传临时目录
            overrides.load = lambda r=None: old_load(r if r else root)
            overrides.save = lambda d, r=None: old_save(d, r if r else root)
            overrides.mtime = lambda r=None: old_mtime(r if r else root)
            api.arrange.load = lambda: {}
            run.paths.library_root = lambda: root

            srv = Server()
            try:
                raw = json.dumps(EXPORT, ensure_ascii=False).encode("utf-8")

                print("── 1. 上传 ────────────────────────────────────────")
                status, data = srv.import_bytes(raw, "我的导出.json")
                check(status == 200, "首次导入 200", str(status))
                sid = data.get("session_id", "")
                check(data.get("ok") and not data.get("duplicate"),
                      "ok 且不是重复", json.dumps(data)[:120])
                check(data.get("book_id", "").startswith("b-"),
                      "返回书 id", data.get("book_id", ""))
                # 服务端是「先回响应、再在 finally 里删临时文件」，
                # 客户端读到时清理可能还没执行 —— 等一下再断言。
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and \
                        list(imports_root.glob(".incoming-*")):
                    time.sleep(0.01)
                check(not list(imports_root.glob(".incoming-*")),
                      "临时上传文件已清理")

                print("\n── 2. 重复 / 坏文件 ───────────────────────────────")
                status, data = srv.import_bytes(raw, "again.json")
                check(status == 200 and data.get("duplicate") is True,
                      "同一字节重复导入 → duplicate", json.dumps(data)[:100])
                check(data.get("session_id") == sid, "重复导入 sid 相同")

                status, data = srv.import_bytes(b"{oops", "bad.json")
                check(status == 400 and data.get("code") == "import.bad_json",
                      "坏 JSON → 400 import.bad_json",
                      f"{status} {data.get('code')}")

                old_max = run.MAX_RAW_BYTES
                run.MAX_RAW_BYTES = 10
                try:
                    status, data = srv.import_bytes(b"x" * 20, "big.json")
                    check(status == 413 and
                          data.get("code") == "import.too_big",
                          "超限 → 413 import.too_big",
                          f"{status} {data.get('code')}")
                finally:
                    run.MAX_RAW_BYTES = old_max

                print("\n── 2b. AsyncImage 补图 ───────────────────────────")
                png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
                async_export = [{
                    "name": "补图",
                    "chat_messages": [
                        {"sender": "human", "text": "看图"},
                        {"sender": "assistant",
                         "text": '<AsyncImage query="封面" />'},
                    ],
                }]
                status, data = srv.import_bytes(
                    json.dumps(async_export, ensure_ascii=False).encode(),
                    "async.json")
                asid = data.get("session_id", "")
                check(status == 200 and asid, "补图样本导入成功", str(status))
                recs = [json.loads(line)
                        for line in (imports_root / f"{asid}.jsonl")
                        .read_text(encoding="utf-8").splitlines() if line]
                mid = next(r["id"] for r in recs
                           if r.get("role") == "assistant")
                target = f"{asid[:8]}:{mid}:0"

                old_media = run.MEDIA
                run.MEDIA = root / "media"
                try:
                    status, out = srv.request(
                        "/api/import/image",
                        json.dumps({
                            "block_id": target,
                            "occurrence": 0,
                            "query": "封面",
                            "data": base64.b64encode(png).decode(),
                        }).encode(),
                        {"Content-Type": "application/json"})
                    check(status == 200 and out.get("ok") is True,
                          "补图接口 200", f"{status} {out}")
                    src = out.get("src", "")
                    status, ctype, body = srv.get_raw(src)
                    check(status == 200 and ctype == "image/png"
                          and body == png, "补的图能通过 /media 取回",
                          f"{status} {ctype} {len(body)}")
                finally:
                    run.MEDIA = old_media

                status, bad = srv.request(
                    "/api/import/image",
                    json.dumps({
                        "block_id": target, "occurrence": 5,
                        "query": "封面",
                        "data": base64.b64encode(png).decode(),
                    }).encode(),
                    {"Content-Type": "application/json"})
                check(status == 400 and
                      bad.get("code") == "import.bad_image_query",
                      "错 occurrence → 400 import.bad_image_query",
                      f"{status} {bad.get('code')}")

                # 清掉补图样本，后面的书架断言只数第一本。
                srv.request("/api/import/delete",
                            json.dumps({"session_id": asid}).encode(),
                            {"Content-Type": "application/json"})

                print("\n── 3. 书架 ────────────────────────────────────────")
                status, lib = srv.request("/api/library", method="GET")
                groups = lib.get("groups") or []
                group = next((g for g in groups if g.get("id") == "g-imported"),
                             None)
                check(status == 200 and group is not None,
                      "/api/library 出现 g-imported", str(status))
                check(group and len(group.get("books") or []) == 1,
                      "组里恰好一本书",
                      str(len((group or {}).get("books") or [])))

                print("\n── 4. 删除 ────────────────────────────────────────")
                status, out = srv.request(
                    "/api/import/delete",
                    json.dumps({"session_id": sid}).encode("utf-8"),
                    {"Content-Type": "application/json"})
                check(status == 200 and out.get("deleted") is True,
                      "删除返回 200", f"{status} {out}")
                status, lib = srv.request("/api/library", method="GET")
                groups = lib.get("groups") or []
                check(not any(g.get("id") == "g-imported" for g in groups),
                      "删除后组从书架消失")
            finally:
                srv.close()
    finally:
        api._source = old_source
        overrides.load, overrides.save, overrides.mtime = (
            old_load, old_save, old_mtime)
        api.arrange.load = old_arrange_load
        run.paths.library_root = old_library_root
        api._cache.clear()
        api._library_cache = None

    print()
    if failures:
        print(f"FAILED {len(failures)}:")
        for f in failures:
            print("  -", f)
        return 1
    print("所有导入 HTTP 测试通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
