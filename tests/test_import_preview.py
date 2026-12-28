"""导入预览 / 勾选 / 逐段成书 / 续聊 upsert —— 不联网、不碰真实书库。

覆盖：
    - preview 只解析、不落盘；每行带标题/条数/首句
    - **一段对话 = 一本书**：勾 3 段就写 3 个 jsonl
    - sid 内容寻址到单段对话，同样的勾选重复导入判重
    - source_id 能认出「这段对话已经在哪本书里」
    - 续聊：沿用旧 sid，只追加消息，旧消息 id 不变（划线不丢）
    - 新对话是另一本书，不再追加成章节
    - 没有稳定 id 的导出不做 upsert
    - HTTP：/api/import/preview 与 /api/import?pick=…

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_import_preview.py
"""

from __future__ import annotations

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
from book import api, importer  # noqa: E402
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
        check(getattr(exc, "err_code", "") == code, label,
              str(getattr(exc, "err_code", "")))
        return
    check(False, label, "没有抛 UserValueError")


def conv(cid: str, title: str, *texts: str) -> dict:
    msgs = []
    for i, text in enumerate(texts):
        msgs.append({
            "sender": "human" if i % 2 == 0 else "assistant",
            "text": text,
        })
    return {"uuid": cid, "name": title, "chat_messages": msgs}


THREE = [
    conv("c1", "第一段", "问一", "答一"),
    conv("c2", "第二段", "问二", "答二"),
    conv("c3", "第三段", "问三", "答三"),
]
NO_ID = [
    {"name": "无 id 的对话", "chat_messages": [
        {"sender": "human", "text": "没有稳定 id"},
        {"sender": "assistant", "text": "所以不能判续聊"},
    ]},
]


def raw_of(data) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def write_tmp(root: Path, name: str, data: bytes) -> Path:
    p = root / name
    p.write_bytes(data)
    return p


def sids(out: dict) -> list[str]:
    return [b["session_id"] for b in out["books"]]


def by_title(out: dict, title: str) -> dict:
    return next(b for b in out["books"] if b["title"] == title)


def read_book(root: Path, sid: str) -> tuple[dict, list[dict]]:
    return importer._read_book(root / "imports" / f"{sid}.jsonl")


def sid_for(data, index: int) -> str:
    parsed = importer.parse_export(raw_of(data), "x.json")
    return importer._selection_sid([parsed["conversations"][index]])


def main() -> int:
    old_source = api._source
    old_library_root = run.paths.library_root
    try:
        with tempfile.TemporaryDirectory(prefix="import-preview-test-") as tmp:
            root = Path(tmp)
            imports_root = root / "imports"
            api._source = SourceRegistry([ImportedSource(imports_root)])
            api._cache.clear()
            api._library_cache = None
            run.paths.library_root = lambda: root

            full = raw_of(THREE)
            upload = write_tmp(root, "upload.json", full)

            print("── 1. 预览只解析、不落盘 ──────────────────────────")
            preview = api.import_preview(upload, "我的导出.json")
            rows = preview.get("conversations") or []
            check(preview.get("ok") is True and len(rows) == 3,
                  "预览返回 3 段对话", str(len(rows)))
            check([r["title"] for r in rows] == ["第一段", "第二段", "第三段"],
                  "顺序和标题正确", str([r["title"] for r in rows]))
            check(rows[0]["messages"] == 2 and rows[0]["preview"] == "问一",
                  "每行有条数与首句", str(rows[0]))
            check(all(r["stable"] for r in rows), "三段都有稳定 id")
            check("merge" not in preview, "不再有整份文件 merge 建议")
            check(all(not r["will_update"] for r in rows),
                  "第一次导入没有可更新的书")
            check(preview.get("new_books") == 3,
                  "预览聚合：将新建 3 本", str(preview.get("new_books")))
            check(not list(imports_root.glob("*.jsonl")),
                  "预览没有写任何 jsonl")
            check(not list(imports_root.glob(".incoming-*")),
                  "预览没有留下临时文件")

            print("\n── 2. 勾选子集：每段各成一本书 ────────────────────")
            out = api.import_export(upload, "我的导出.json", picks=[0, 2])
            check(len(out["books"]) == 2 and out["conversations"] == 2
                  and out["total_conversations"] == 3,
                  "只导入 2 段（共 3 段）", str(len(out["books"])))
            check([b["title"] for b in out["books"]] == ["第一段", "第三段"],
                  "两本书用各自的对话标题",
                  str([b["title"] for b in out["books"]]))
            check(sids(out) == [sid_for(THREE, 0), sid_for(THREE, 2)],
                  "sid 内容寻址到单段对话", str(sids(out)))
            check(sorted(p.name for p in imports_root.glob("*.jsonl"))
                  == sorted(f"{s}.jsonl" for s in sids(out)),
                  "磁盘上正好两个文件")
            for b in out["books"]:
                meta, msgs = read_book(root, b["session_id"])
                check(len(meta["conversations"]) == 1 and len(msgs) == 2,
                      f"《{b['title']}》只有一段对话、两条消息",
                      f'{len(meta["conversations"])} 段 / {len(msgs)} 条')

            out2 = api.import_export(upload, "again.json", picks=[0, 2])
            check(all(b["duplicate"] for b in out2["books"])
                  and sids(out2) == sids(out),
                  "同样的勾选重复导入 → 逐本 duplicate")
            out3 = api.import_export(upload, "other.json", picks=[1])
            check(len(out3["books"]) == 1
                  and out3["books"][0]["title"] == "第二段",
                  "换勾选会补上第三本", str(sids(out3)))
            check(len(list(imports_root.glob("*.jsonl"))) == 3,
                  "磁盘上现在三本")

            print("\n── 3. 全选也是逐段成书 ────────────────────────────")
            whole = api.import_export(upload, "我的导出.json", picks=[0, 1, 2])
            check(len(whole["books"]) == 3
                  and all(b["duplicate"] for b in whole["books"]),
                  "全选时三本都已存在 → duplicate", str(sids(whole)))
            whole_again = api.import_export(upload, "x.json")
            check(len(whole_again["books"]) == 3
                  and all(b["duplicate"] for b in whole_again["books"]),
                  "不带 pick 的老请求同样逐本判重")
            check(len(list(imports_root.glob("*.jsonl"))) == 3,
                  "没有多出文件")

            print("\n── 4. 预览认出「已经在哪本书里」 ──────────────────")
            again = api.import_preview(upload, "我的导出.json")
            rows = again["conversations"]
            check(all(r["existing"] and r["will_update"] for r in rows),
                  "三段各自指向一本书、都将更新", str(rows[0]["existing"]))
            check(len({r["existing"]["session_id"] for r in rows}) == 3,
                  "三行指向三个不同的 sid")
            check(again.get("will_update") == 3
                  and again.get("new_books") == 0,
                  "预览聚合：更新 3 本、新建 0 本", str(again))

            print("\n── 5. 续聊更新：sid 不变、只追加 ──────────────────")
            # 用第一段做续聊：从 2 条扩到 4 条。
            c1_book = by_title(out, "第一段")
            before_meta, before_msgs = read_book(root, c1_book["session_id"])
            before_ids = [m["id"] for m in before_msgs]
            extended = THREE[:]
            extended[0] = conv("c1", "第一段", "问一", "答一", "追问一", "续答一")
            ext_raw = raw_of(extended)
            ext_upload = write_tmp(root, "extended.json", ext_raw)

            updated = api.import_export(ext_upload, "我的导出.json")
            b1 = by_title(updated, "第一段")
            check(b1["status"] == "updated", "续聊标记为 updated", b1["status"])
            check(b1["session_id"] == c1_book["session_id"],
                  "更新沿用旧 sid", b1["session_id"])
            check(by_title(updated, "第二段")["status"] == "duplicate"
                  and by_title(updated, "第三段")["status"] == "duplicate",
                  "没变的书仍是 duplicate")
            after_meta, after_msgs = read_book(root, c1_book["session_id"])
            check(len(after_msgs) == len(before_msgs) + 2,
                  "只多了两段消息", f"{len(before_msgs)} → {len(after_msgs)}")
            check(all(i in {m["id"] for m in after_msgs} for i in before_ids),
                  "旧消息 id 一个没丢（划线不会丢）")
            check(len(after_meta["conversations"]) == 1,
                  "仍然只有一段对话", str(len(after_meta["conversations"])))
            check(after_meta["imported_at"] == before_meta["imported_at"],
                  "导入时间没有被改写")
            check(len(list(imports_root.glob("*.jsonl"))) == 3,
                  "续聊没有新建文件")

            same = api.import_export(ext_upload, "我的导出.json")
            check(all(b["status"] == "duplicate" for b in same["books"]),
                  "内容没变的再次导入 → 全部 duplicate")

            print("\n── 6. 新对话是另一本书，不再追加成章节 ────────────")
            extra = extended[:] + [conv("c4", "第四段", "问四", "答四")]
            extra_upload = write_tmp(root, "extra.json", raw_of(extra))
            added = api.import_export(extra_upload, "我的导出.json")
            check(len(added["books"]) == 4,
                  "四段各成一本书", str(len(added["books"])))
            c4 = by_title(added, "第四段")
            check(c4["status"] == "created", "第四段是新建", c4["status"])
            check(by_title(added, "第一段")["status"] == "duplicate",
                  "第一段没有因为文件变大而重写")
            c4_meta, c4_msgs = read_book(root, c4["session_id"])
            check(len(c4_meta["conversations"]) == 1 and len(c4_msgs) == 2,
                  "第四段同样只有一段、两条")
            check(len(list(imports_root.glob("*.jsonl"))) == 4,
                  "磁盘上四本书")

            print("\n── 7. 接口边界 ────────────────────────────────────")
            expect_error("import.nothing_selected", "一个都不勾选会报错",
                         lambda: api.import_export(
                             upload, "x.json", picks=[]))
            shorter = [conv("c1", "第一段", "问一"), THREE[1], THREE[2]]
            short_upload = write_tmp(root, "short.json", raw_of(shorter))
            expect_error("import.merge_shorter", "新文件更短时拒绝更新",
                         lambda: api.import_export(
                             short_upload, "x.json"))
            check(len(list(imports_root.glob("*.jsonl"))) == 4,
                  "拒绝时没有多写或少写文件")

            print("\n── 8. 没有稳定 id 的导出 ──────────────────────────")
            noid_raw = raw_of(NO_ID)
            noid_upload = write_tmp(root, "noid.json", noid_raw)
            noid = api.import_export(noid_upload, "noid.json")
            noid_preview = api.import_preview(noid_upload, "noid.json")
            check("merge" not in noid_preview,
                  "无 source_id → 不再有 merge 建议")
            check(noid_preview["conversations"][0]["stable"] is False,
                  "行上标了 stable=false")
            check(noid_preview["conversations"][0]["existing"] is None,
                  "无 id 不指向已有书")
            check(noid["books"][0]["session_id"] == sid_for(NO_ID, 0),
                  "无 id 的书 sid 也是内容寻址")
            check(noid["books"][0]["source_id"] == "",
                  "source_id 为空")

            print("\n── 9. HTTP：preview 与 pick ───────────────────────")
            # 用一个干净的书库：前面的小节已经把 c1 续写长了，直接拿旧
            # 2 条消息去更新会（正确地）触发 merge_shorter。
            http_root = root / "imports-http"
            prev_source = api._source
            api._source = SourceRegistry([ImportedSource(http_root)])
            api._cache.clear()
            api._library_cache = None
            srv = HttpServer()
            try:
                status, pv = srv.request(
                    "/api/import/preview?name=" + urllib.parse.quote("t.json"),
                    full, {"Content-Type": "application/octet-stream"})
                check(status == 200 and len(pv.get("conversations") or []) == 3,
                      "HTTP 预览 200 且 3 段", f"{status} {pv.get('code')}")
                status, got = srv.request(
                    "/api/import?name=" + urllib.parse.quote("t.json")
                    + "&pick=0-1", full,
                    {"Content-Type": "application/octet-stream"})
                check(status == 200 and len(got.get("books") or []) == 2,
                      "HTTP 按 pick 导入两本", f"{status} {str(got)[:80]}")
                http_sid = next(b for b in got["books"]
                                if b["source_id"] == "c1")["session_id"]
                status, merged = srv.request(
                    "/api/import?name=" + urllib.parse.quote("t.json"),
                    ext_raw, {"Content-Type": "application/octet-stream"})
                check(status == 200 and merged.get("updated") is True,
                      "HTTP 续聊自动更新", f"{status} {str(merged)[:90]}")
                first = next(b for b in merged["books"]
                             if b["source_id"] == "c1")
                check(first["status"] == "updated"
                      and first["session_id"] == http_sid,
                      "HTTP 更新沿用旧 sid", str(first["session_id"]))
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and \
                        list(http_root.glob(".incoming-*")):
                    time.sleep(0.01)
                check(not list(http_root.glob(".incoming-*")),
                      "临时上传文件已清理")
            finally:
                srv.close()
                api._source = prev_source
                api._cache.clear()
                api._library_cache = None
    finally:
        api._source = old_source
        run.paths.library_root = old_library_root
        api._cache.clear()
        api._library_cache = None

    print()
    if failures:
        print(f"FAILED {len(failures)}:")
        for f in failures:
            print("  -", f)
        return 1
    print("所有导入预览 / 逐段成书测试通过")
    return 0


class QuietHandler(run.Handler):
    def log_message(self, *args):
        pass


class HttpServer:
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
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception as exc:                    # noqa: BLE001
            return 0, {"error": f"{type(exc).__name__}: {exc}"}

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
