"""书名唯一 + AI 重新分章顺便改名 —— 临时书库，不联网。

覆盖：
    - 导入时重名像文件一样加（1）（2）……；已有书的续聊更新保留原名
    - 改书名 / 新建书重名 → edit.title_exists；改回自己的名字允许
    - AI 重新分章带 rename_title：写回新书名；AI 起重了自动避开
    - 传给 AI 的已有书名列表不包含这本书自己

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_unique_titles.py
"""

from __future__ import annotations

import copy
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


def conv(cid: str, title: str, n: int = 4) -> dict:
    msgs = []
    for i in range(n):
        msgs.append({
            "sender": "human" if i % 2 == 0 else "assistant",
            "text": f"{title} 第{i}句",
        })
    return {"uuid": cid, "name": title, "chat_messages": msgs}


def raw_of(convs) -> bytes:
    return json.dumps(convs, ensure_ascii=False).encode("utf-8")


def write_tmp(root: Path, name: str, data: bytes) -> Path:
    p = root / name
    p.write_bytes(data)
    return p


def main() -> int:
    old_source = api._source
    old_load, old_save, old_mtime = overrides.load, overrides.save, overrides.mtime
    old_arrange_load = api.arrange.load
    old_effective = api._effective_for_edit
    old_shelf_layout = api._shelf_layout
    try:
        with tempfile.TemporaryDirectory(prefix="unique-titles-test-") as tmp:
            root = Path(tmp)
            imports_root = root / "imports"
            adapter = ImportedSource(imports_root)
            api._source = SourceRegistry([adapter])
            api._cache.clear()
            api._library_cache = None

            overrides.load = lambda r=None: old_load(r if r else root)
            overrides.save = lambda data, r=None: old_save(data, r if r else root)
            overrides.mtime = lambda r=None: old_mtime(r if r else root)
            api.arrange.load = lambda: {}
            api._forget_layout_caches()

            print("── 1. 导入重名 → （1）（2） ────────────────────────")
            first = api.import_export(
                write_tmp(root, "a.json", raw_of([conv("u1", "重名")])),
                "a.json")
            bid1 = first["books"][0]["book_id"]
            check(first["books"][0]["title"] == "重名", "第一本保留原名",
                  first["books"][0]["title"])
            second = api.import_export(
                write_tmp(root, "b.json", raw_of([conv("u2", "重名")])),
                "b.json")
            bid2 = second["books"][0]["book_id"]
            check(second["books"][0]["title"] == "重名（1）",
                  "第二本自动加（1）", second["books"][0]["title"])

            # 预览和写盘用同一套标题：第三本预览看到也应是（2）
            third_raw = raw_of([conv("u3", "重名")])
            third_path = write_tmp(root, "c.json", third_raw)
            pv = api.import_preview(third_path, "c.json")
            prow = (pv.get("conversations") or [{}])[0]
            check(prow.get("title") == "重名（2）",
                  "预览里也避开已有书名", str(prow.get("title")))
            third = api.import_export(third_path, "c.json")
            check(third["books"][0]["title"] == "重名（2）",
                  "第三本写成（2）", third["books"][0]["title"])

            # 原样重导第一份 → duplicate，书名不能被改成（3）
            again = api.import_export(
                write_tmp(root, "a2.json", raw_of([conv("u1", "重名")])),
                "a2.json")
            check(again["books"][0]["status"] == "duplicate",
                  "重导仍是 duplicate", again["books"][0]["status"])
            check(again["books"][0]["title"] == "重名",
                  "续聊/重导不给自己改名", again["books"][0]["title"])

            print("\n── 2. 改书名重名 → edit.title_exists ───────────────")
            sid1 = first["books"][0]["session_id"]
            r = api.edit({"action": "rename_part", "session_id": sid1,
                          "title": "重名（1）"})
            check(r.get("code") == "edit.title_exists",
                  "改成别人的书名被拒绝", str(r))
            r = api.edit({"action": "rename_part", "session_id": sid1,
                          "title": "改过的名字"})
            check(r.get("ok") is True, "改成新名字成功", str(r))
            r = api.edit({"action": "rename_part", "session_id": sid1,
                          "title": "改过的名字"})
            check(r.get("ok") is True, "改成自己当前的名字允许", str(r))

            print("\n── 3. 普通布局：改名 / 新建也不能重名 ──────────────")
            lay = {"groups": [{"id": "g1", "title": "一组", "books": [
                {"id": "b1", "title": "甲", "hidden": False,
                 "segments": [{"session_id": "s1"}]},
                {"id": "b2", "title": "乙", "hidden": False,
                 "segments": [{"session_id": "s2"}]},
            ]}]}
            api._effective_for_edit = lambda data: (
                copy.deepcopy(lay), {"s1": None, "s2": None})
            api._shelf_layout = lambda lang="zh": {
                "lay": copy.deepcopy(lay), "by_id": {}, "ov": {},
                "readings": {}, "dropped": 0}

            r = api.edit({"action": "rename_view_book", "book_id": "b1",
                          "title": "乙"})
            check(r.get("code") == "edit.title_exists",
                  "rename_view_book 重名被拒绝", str(r))
            r = api.edit({"action": "rename_view_book", "book_id": "b1",
                          "title": "丙"})
            check(r.get("ok") is True, "rename_view_book 新名成功", str(r))
            r = api.edit({"action": "create_view_book", "group_id": "g1",
                          "title": "乙"})
            check(r.get("code") == "edit.title_exists",
                  "create_view_book 重名被拒绝", str(r))
            r = api.edit({"action": "create_view_book", "group_id": "g1",
                          "title": "丁"})
            check(r.get("ok") is True, "create_view_book 新名成功", str(r))

            # 恢复真实实现，后续用导入书测试 AI 改名
            api._effective_for_edit = old_effective
            api._shelf_layout = old_shelf_layout
            # 上面几步把假布局写进了 overrides —— 清掉，别污染后面的导入书。
            overrides.save(overrides._empty())
            api._forget_layout_caches()

            print("\n── 4. AI 重新分章顺便改书名 ────────────────────────")
            # 先把第一本改回已知书名，再让 AI 起一个和别的书重名的标题。
            api.edit({"action": "rename_part", "session_id": sid1,
                      "title": "重名"})
            other = api.import_export(
                write_tmp(root, "ai.json", raw_of([conv("u4", "AI 新书名")])),
                "ai.json")
            check(other["books"][0]["title"] == "AI 新书名",
                  "AI 新书名这本书先存在", other["books"][0]["title"])

            old_rebuild = api.chapterize.rebuild
            old_backup = api.chapterize.backup_targets
            old_engine = api._get_engine
            old_note = api.license_mod.note_ai_success
            seen: list[dict] = []

            def fake_rebuild(engine, session, units, root=None, lang="zh",
                             existing_titles=None):
                seen.append({"existing": list(existing_titles or [])})
                return {"chapters": [{"index": 0, "title": "第一章",
                                      "start_index": 0,
                                      "block_id": units[0]["block_id"]}],
                        "title": "AI 新书名", "cost": 0.0,
                        "cost_known": True, "prompt_chars": 0, "target": 1}

            api.chapterize.rebuild = fake_rebuild
            api.chapterize.backup_targets = lambda root=None: None
            api._get_engine = lambda: object()
            api.license_mod.note_ai_success = lambda *a, **k: None
            try:
                res = api.ai_rechapter(book_id=bid1, rename_title=True)
                ren = res.get("rename") or {}
                check(ren.get("ok") is True and ren.get("changed") is True,
                      "返回改名成功", str(ren))
                check(ren.get("title") == "AI 新书名（1）",
                      "AI 起重名时自动加（1）", str(ren.get("title")))
                lib = api.library_payload()
                titles = {b["id"]: b["title"]
                          for g in lib["groups"] for b in g["books"]}
                check(titles.get(bid1) == "AI 新书名（1）",
                      "书架上的书名已更新", str(titles.get(bid1)))
                check(bool(seen) and "AI 新书名" in seen[0]["existing"]
                      and "重名" not in seen[0]["existing"],
                      "提示词避开别人的书名、但不把自己当占用",
                      str(seen[0]["existing"] if seen else []))

                # 不勾选时不改书名
                res2 = api.ai_rechapter(book_id=bid2, rename_title=False)
                check(res2.get("rename") is None, "没勾选时返回 rename=None",
                      str(res2.get("rename")))
                lib = api.library_payload()
                titles = {b["id"]: b["title"]
                          for g in lib["groups"] for b in g["books"]}
                check(titles.get(bid2) == "重名（1）", "没勾选时书名不变",
                      str(titles.get(bid2)))
            finally:
                api.chapterize.rebuild = old_rebuild
                api.chapterize.backup_targets = old_backup
                api._get_engine = old_engine
                api.license_mod.note_ai_success = old_note
    finally:
        api._source = old_source
        overrides.load, overrides.save, overrides.mtime = (
            old_load, old_save, old_mtime)
        api.arrange.load = old_arrange_load
        api._effective_for_edit = old_effective
        api._shelf_layout = old_shelf_layout
        api._cache.clear()
        api._library_cache = None
        api._forget_layout_caches()

    print()
    if failures:
        print(f"FAILED {len(failures)}:")
        for f in failures:
            print("  -", f)
        return 1
    print("所有书名唯一 / AI 改名测试通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
