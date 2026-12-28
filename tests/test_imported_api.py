"""导入会话进入 API 层后的行为 —— 临时书库，不联网、不碰真实数据。

覆盖：
    - 合成组「导入的对话」出现在书架上，一本书对应一份文件
    - 章数 = 文件里的对话数（/api/book 与 /api/session 两处判定一致）
    - 改名写 overrides.parts；结构性编辑被拒绝
    - 删除导入只删副本，书立刻从书架消失

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_imported_api.py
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

from book import api, importer, layout, overrides  # noqa: E402
from book.sources.imported import ImportedSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


EXPORT = [
    {"name": "第一段对话", "chat_messages": [
        {"sender": "human", "text": "问一"},
        {"sender": "assistant", "text": "答一"},
    ]},
    {"name": "第二段对话", "chat_messages": [
        {"sender": "human", "text": "问二"},
        {"sender": "assistant", "text": "答二"},
    ]},
]


def find_group(lib: dict, gid: str) -> dict | None:
    return next((g for g in lib.get("groups") or [] if g.get("id") == gid), None)


def main() -> int:
    old_source = api._source
    old_load, old_save, old_mtime = overrides.load, overrides.save, overrides.mtime
    old_arrange_load = api.arrange.load
    try:
        with tempfile.TemporaryDirectory(prefix="imported-api-test-") as tmp:
            root = Path(tmp)
            imports_root = root / "imports"
            adapter = ImportedSource(imports_root)
            api._source = SourceRegistry([adapter])
            api._cache.clear()
            api._library_cache = None

            # 隔离 overrides / shelf：测试绝不写真实书库。
            overrides.load = lambda root=None: old_load(root if root else Path(tmp))
            overrides.save = lambda data, root=None: old_save(
                data, root if root else Path(tmp))
            overrides.mtime = lambda root=None: old_mtime(
                root if root else Path(tmp))
            api.arrange.load = lambda: {}

            # 用真实导入入口（临时文件 → library/imports）
            upload = root / "upload.json"
            upload.write_text(json.dumps(EXPORT, ensure_ascii=False),
                              encoding="utf-8")
            result = api.import_export(upload, "我的导出.json",
                                       root=imports_root)
            books_out = result["books"]
            sids = [b["session_id"] for b in books_out]
            book_ids = [b["book_id"] for b in books_out]
            check(result["ok"] and not result["duplicate"], "导入成功",
                  json.dumps(result, ensure_ascii=False)[:120])
            check(result["conversations"] == 2 and len(books_out) == 2,
                  "两段对话 → 两本书", str(len(books_out)))

            print("\n── 1. 书架 ────────────────────────────────────────")
            lib = api.library_payload()
            group = find_group(lib, "g-imported")
            check(group is not None, "合成组 g-imported 出现")
            books = (group or {}).get("books") or []
            check(len(books) == 2
                  and {b["id"] for b in books} == set(book_ids),
                  "两段对话 → 书架两本书",
                  str([b.get("id") for b in books]))
            check(all(b.get("imported") is True for b in books),
                  "书名条目都标了 imported")
            check({b["title"] for b in books} == {"第一段对话", "第二段对话"},
                  "书名来自各段对话标题",
                  str([b["title"] for b in books]))
            # 导入书也要有 AI 标签:Claude 格式的导出 → 「Claude」。
            # 这是「导入只是入口,不是来源」那条规则的出口。
            check(all(b["ai"] == ["Claude"] for b in books),
                  "导入书的 AI 标签是 Claude", str([b["ai"] for b in books]))

            print("\n── 2. 区块读取 ────────────────────────────────────")
            for i, (sid, book_id) in enumerate(zip(sids, book_ids)):
                book = api.book_payload(book_id)
                check(book.get("imported") is True,
                      f"第 {i + 1} 本标了 imported")
                check(len(book["chapters"]) == 1,
                      f"第 {i + 1} 本只有一章", str(len(book["chapters"])))
                check(book["chapters"][0]["title"] ==
                      ["第一段对话", "第二段对话"][i],
                      "章名就是对话名", book["chapters"][0]["title"])
                check(book["annotation_sources"] == [sid],
                      "标注来源是源会话")
                check(book["session"]["cwd"] == "我的导出.json",
                      "页眉显示原始文件名", book["session"]["cwd"])
                check(api.book_payload(book_id, "en")["session"]["cwd"]
                      == "我的导出.json", "英文页眉同样是文件名")
                sess = api.session_payload(sid)
                check(sess.get("imported") is True,
                      "session_payload 标了 imported")
                check(len(sess["chapters"]) == 1,
                      "/api/session 与 /api/book 章节一致",
                      str(len(sess["chapters"])))

            print("\n── 3. 改名 / 结构守卫 ─────────────────────────────")
            r = api.edit({"action": "rename_part", "session_id": sids[0],
                          "title": "改过的名字"})
            check("error" not in r, "rename_part 允许", str(r)[:80])
            lib = api.library_payload()
            group = find_group(lib, "g-imported")
            titles = {b["id"]: b["title"] for b in group["books"]}
            check(titles.get(book_ids[0]) == "改过的名字",
                  "改名立刻反映到第一本", str(titles))
            check(titles.get(book_ids[1]) == "第二段对话",
                  "第二本不受影响", str(titles))

            for action in ("move_view_book", "split_view_book",
                           "delete_view_book"):
                r = api.edit({"action": action, "book_id": book_ids[0]})
                check(r.get("code") == "edit.imported_book",
                      f"{action} 被拒绝", r.get("code", ""))

            from book.pipeline import chapterize
            from book.pipeline import segment
            s = adapter.read_session(sids[0])
            units = segment.as_reading_units(s)
            old_cached = chapterize.cached_for

            def fake_cached(session_id, session, units_arg=None, root=None):
                return [{"index": 0, "title": "AI 重新分好的章",
                         "start_index": 0,
                         "block_id": units_arg[0]["block_id"]}]

            chapterize.cached_for = fake_cached
            try:
                readings = api._source_readings(sids[0])
                check([c["title"] for c in readings[2]] == ["AI 重新分好的章"],
                      "有 AI 章节缓存时优先用它",
                      str([c["title"] for c in readings[2]]))
            finally:
                chapterize.cached_for = old_cached

            print("\n── 4. 删除导入 ────────────────────────────────────")
            out = api.delete_import(sids[0], root=imports_root)
            check(out.get("deleted") is True, "删除第一本成功", str(out))
            check(not (imports_root / f"{sids[0]}.jsonl").exists(),
                  "第一本副本已删除")
            lib = api.library_payload()
            group = find_group(lib, "g-imported")
            check(group is not None and len(group["books"]) == 1
                  and group["books"][0]["id"] == book_ids[1],
                  "书架上只剩第二本", str(group and group.get("books")))

            out2 = api.delete_import(sids[1], root=imports_root)
            check(out2.get("deleted") is True, "删除第二本成功", str(out2))
            lib = api.library_payload()
            check(find_group(lib, "g-imported") is None, "书架上的组消失")

            # 标注文件没有被碰过（删除只删副本）
            check(overrides.load().get("parts", {}).get(sids[0], {}).get("title")
                  == "改过的名字", "overrides 里的旧改名保留（重导可恢复）")

            print("\n── 5. 元组契约 ────────────────────────────────────")
            parts = api._split_special([])
            check(isinstance(parts, tuple) and len(parts) == 4,
                  "_split_special 返回 4 元组", str(len(parts)))

            print("\n── 6. 书签导入的平台标签 ──────────────────────────")
            doubao = importer.import_messages(
                [{"role": "human", "text": "豆包问"},
                 {"role": "assistant", "text": "豆包答"}],
                title="豆包书", source="doubao", imports_root=imports_root)
            paste = importer.import_messages(
                [{"role": "human", "text": "粘贴问"},
                 {"role": "assistant", "text": "粘贴答"}],
                title="粘贴书", source="paste", imports_root=imports_root)
            check(adapter.ai_source_keys(doubao["session_id"]) == ["doubao"],
                  "书签抓取认出 doubao",
                  str(adapter.ai_source_keys(doubao["session_id"])))
            check(adapter.ai_source_keys(paste["session_id"]) == [],
                  "纯粘贴不给平台键")
            lib = api.library_payload("zh")
            labels = {b["id"]: b["ai"] for b in
                      (find_group(lib, "g-imported") or {}).get("books", [])}
            doubao_bid = layout._book_id_for_session(doubao["session_id"])
            paste_bid = layout._book_id_for_session(paste["session_id"])
            check(labels.get(doubao_bid) == ["豆包"],
                  "中文界面标「豆包」", str(labels))
            check(labels.get(paste_bid) == [],
                  "识别不出就留空,不硬编标签", str(labels))
            lib = api.library_payload("en")
            labels = {b["id"]: b["ai"] for b in
                      (find_group(lib, "g-imported") or {}).get("books", [])}
            check(labels.get(doubao_bid) == ["Doubao"],
                  "英文界面标 Doubao", str(labels))
    finally:
        api._source = old_source
        overrides.load, overrides.save, overrides.mtime = (
            old_load, old_save, old_mtime)
        api.arrange.load = old_arrange_load
        api._cache.clear()
        api._library_cache = None

    print()
    if failures:
        print(f"FAILED {len(failures)}:")
        for f in failures:
            print("  -", f)
        return 1
    print("所有导入 API 测试通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
