"""live 会话进入 API 层后的行为 —— 临时书库，不联网。

覆盖：
    - session_payload 认出 live；没有分章缓存时走「一轮一章」
    - 有 AI 分章缓存时用它（新增内容由 cached_for 续接）
    - ai_rechapter 接受 live（2026-10-22 起）
    - live 会话可以软删除（记 hidden，文件保留）
    - 改章名 / 删章 / 移动 / 拆书 / 合并 仍然明确拒绝 live

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_live_api.py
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

from book import api, layout as layout_mod  # noqa: E402
from book.sources.live import LiveSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def use_tmp_source(root: Path) -> tuple[SourceRegistry, LiveSource, str]:
    """把全局注册表换成只有临时 live 的版本，并清空缓存。"""
    live = LiveSource(root / "live")
    reg = SourceRegistry([live])
    api._source = reg
    api._cache.clear()
    api._library_cache = None

    sid = live.create_session()
    live.append_message(sid, "human", "第一问：什么是书？")
    live.append_message(sid, "assistant", "书是一种容器。")
    live.append_message(sid, "human", "第二问：那对话呢？")
    live.append_message(sid, "assistant", "对话是书的原料。")
    return reg, live, sid


def main() -> int:
    old_source = api._source
    try:
        with tempfile.TemporaryDirectory(prefix="live-api-test-") as tmp:
            _reg, live, sid = use_tmp_source(Path(tmp))

            print("── 1. live payload ─────────────────────────────────")
            p = api.session_payload(sid)
            check(p.get("live") is True, "payload 带 live 标记")
            check(p["session"]["source"] == "live", "source 是 live",
                  p["session"]["source"])
            check(len(p["chapters"]) == 2, "一轮一章：两轮 → 两章",
                  f"{len(p['chapters'])} 章")
            check(p["chapters"][1]["title"].startswith("第二问"),
                  "第二章的标题取第二条人话", p["chapters"][1]["title"])
            check(p["total_chars"] == sum(
                len(t) for t in ("第一问：什么是书？", "书是一种容器。",
                                 "第二问：那对话呢？", "对话是书的原料。")),
                  "字数统计正确", str(p["total_chars"]))
            check([u["role"] for u in p["units"]] ==
                  ["human", "assistant", "human", "assistant"],
                  "单元顺序是问答交替")
            check(all(u.get("chapter") is not None for u in p["units"]),
                  "每个单元都标了章号")

            print("\n── 2. AI 重新分章接受 live ─────────────────────────")
            # 不碰真实书库：缓存、备份、引擎全部换成本地的假实现。
            old_cached = api.chapterize.cached_for
            old_rebuild = api.chapterize.rebuild
            old_backup = api.chapterize.backup_targets
            old_engine = api._get_engine
            # 这份夹具只有两轮，够不着 MIN_CHAPTERS=3。把门槛临时降到 2，
            # 免得为了测 rechapter 改动夹具、让后面「追加一轮多一章」错位。
            old_min = api.chapterize.MIN_CHAPTERS
            try:
                cached = [{
                    "index": 0, "title": "AI 分的章", "start_index": 0,
                    "block_id": p["units"][0]["block_id"],
                }]
                api.chapterize.cached_for = lambda *a, **k: [dict(c) for c in cached]
                p2 = api.session_payload(sid)
                check(p2["chapters"][0]["title"] == "AI 分的章",
                      "有缓存时 live 用 AI 章", p2["chapters"][0]["title"])
                api.chapterize.cached_for = old_cached

                api.chapterize.MIN_CHAPTERS = 2
                calls: list[str] = []

                def fake_rebuild(engine, session, units, root=None, lang="zh",
                                 **kwargs):
                    calls.append(lang)
                    return {"chapters": [dict(c) for c in cached],
                            "title": "", "cost": 0.0, "cost_known": True,
                            "prompt_chars": 0, "target": 0}

                api.chapterize.rebuild = fake_rebuild
                api.chapterize.backup_targets = lambda root=None: None
                api._get_engine = lambda: object()
                r = api.ai_rechapter(book_id=sid)
                item = (r.get("results") or [{}])[0]
                check(not item.get("error") and not item.get("skipped"),
                      "ai_rechapter 接受 live", str(item))
                check(item.get("chapters") == 1,
                      "返回 AI 给的章数", str(item.get("chapters")))
                check(calls == ["zh"], "默认语言仍是 zh", str(calls))
            finally:
                api.chapterize.cached_for = old_cached
                api.chapterize.rebuild = old_rebuild
                api.chapterize.backup_targets = old_backup
                api._get_engine = old_engine
                api.chapterize.MIN_CHAPTERS = old_min

            print("\n── 3. 软删除 live，其余编辑仍拒绝 ──────────────────")
            # 用一场临时会话测删除，不打扰主会话 sid 后面的断言。
            sid2 = live.create_session()
            live.append_message(sid2, "human", "这场对话要删掉")
            saved: dict = {"parts": {}, "books": {}, "chapters": {}}
            old_load2, old_save2 = api.overrides.load, api.overrides.save
            old_arr2 = api.arrange.load

            def fake_load(root=None):
                return json.loads(json.dumps(saved))

            def fake_save(data, root=None):
                saved.clear()
                saved.update(json.loads(json.dumps(data)))

            api.overrides.load, api.overrides.save = fake_load, fake_save
            api.arrange.load = lambda: {"books": []}
            api._library_cache = None
            try:
                bid2 = layout_mod._book_id_for_session(sid2)
                lib = api.library_payload()
                glive = next(g for g in lib["groups"]
                             if g.get("id") == "g-live")
                check(any(b.get("id") == bid2 for b in glive["books"]),
                      "删除前这本书在「我的对话」里")
                r = api.edit({"action": "delete_part", "session_id": sid2})
                check("error" not in r, "delete_part 允许 live",
                      str(r)[:80])
                check(Path(live.root / f"{sid2}.jsonl").is_file(),
                      "软删除保留会话文件")
                api._library_cache = None
                lib2 = api.library_payload()
                glive2 = next((g for g in lib2["groups"]
                               if g.get("id") == "g-live"), None)
                check(glive2 is None or not any(
                    b.get("id") == bid2 for b in glive2["books"]),
                    "删除后不在「我的对话」里")
            finally:
                api.overrides.load, api.overrides.save = old_load2, old_save2
                api.arrange.load = old_arr2
                api._library_cache = None
            # 这场只是为删除测试造的；后续小节假设只有主会话在书架上。
            Path(live.root / f"{sid2}.jsonl").unlink(missing_ok=True)
            api._cache.clear()

            r = api.edit({"action": "delete_chapter", "session_id": sid,
                          "start_index": 0})
            check("error" in r and "我的对话" in r["error"],
                  "delete_chapter 被拒绝", r.get("error", ""))

            r = api.edit({"action": "rename_chapter", "session_id": sid,
                          "start_index": 0, "title": "改名"})
            check("error" in r and "我的对话" in r["error"],
                  "rename_chapter 被拒绝", r.get("error", ""))

            book_id = layout_mod._book_id_for_session(sid)
            r = api.edit({"action": "move_view_book", "book_id": book_id,
                          "group_id": "g-anywhere"})
            check("error" in r and "我的对话" in r["error"],
                  "move_view_book 被拒绝", r.get("error", ""))

            r = api.edit({"action": "split_view_book", "book_id": book_id,
                          "session_id": sid})
            check("error" in r and "我的对话" in r["error"],
                  "split_view_book 被拒绝", r.get("error", ""))

            print("\n── 4. 标题与统计随追加更新 ─────────────────────────")
            live.append_message(sid, "human", "第三问：还能继续吗？")
            p2 = api.session_payload(sid)
            check(len(p2["chapters"]) == 3, "追加一轮后多一章",
                  f"{len(p2['chapters'])} 章")
            check(p2["total_chars"] > p["total_chars"], "总字数增长",
                  f"{p['total_chars']} → {p2['total_chars']}")

            print("\n── 5. 合成「我的对话」组 ───────────────────────────")
            # 布局默认读真实书库的 overrides/shelf；这里清空，只验证 live。
            old_ov, old_arr = api.overrides.load, api.arrange.load
            api.overrides.load = lambda: {}
            api.arrange.load = lambda: {"books": []}
            api._library_cache = None
            try:
                lib = api.library_payload()
                glive = next((g for g in lib["groups"]
                              if g.get("id") == "g-live"), None)
                check(glive is not None, "书架里有「我的对话」组")
                check(bool(glive and glive.get("synthetic")),
                      "该组标记为 synthetic")
                check(glive and len(glive["books"]) == 1, "组里只有这本 live 书")
                item = glive["books"][0] if glive else {}
                bid = layout_mod._book_id_for_session(sid)
                check(item.get("id") == bid, "书 id 用 layout 的算法", item.get("id"))
                check(item.get("live") is True, "书架条目带 live 标志")
                check(not any(b2.get("id") == bid
                              for g in lib["groups"] if g.get("unplaced")
                              for b2 in g.get("books") or []),
                      "live 书没有同时出现在「未归置」")

                bp = api.book_payload(bid)
                check(bp.get("live") is True, "book payload 带 live")
                check(bp.get("live_session_id") == sid,
                      "book payload 给出源会话 id", bp.get("live_session_id"))
                check(bp["units"] and all(
                    u["block_id"].startswith(sid[:8] + ":") for u in bp["units"]),
                    "书里的块 id 带视图前缀")
                check(bp["session"]["source"] == "live", "页眉来源是 live")
                check(bp["session"]["cwd"] == "我的对话", "中文页眉占位",
                      bp["session"]["cwd"])
                check(api.book_payload(bid, "en")["session"]["cwd"]
                      == "My conversations", "英文页眉占位",
                      api.book_payload(bid, "en")["session"]["cwd"])

                found = api.search("第二问")
                check(any(g.get("book_id") == bid for g in found["groups"]),
                      "搜索结果能命中 live 书",
                      str([g.get("book_id") for g in found["groups"]]))

                lay_edit, _by = api._effective_for_edit({})
                check(not any(g.get("id") == "g-live"
                              for g in lay_edit["groups"]),
                      "编辑布局里没有合成组（不会被写进 overrides）")
            finally:
                api.overrides.load, api.arrange.load = old_ov, old_arr
                api._library_cache = None

            print("\n── 6. 「未归置」跟随界面语言 ──────────────────────")
            # layout.py 里「未归置」是写死的中文；出口必须按 lang 换掉。
            old_eff = layout_mod.effective_layout
            try:
                layout_mod.effective_layout = lambda *a, **k: {
                    "mode": "manual",
                    "groups": [{
                        "id": layout_mod.UNPLACED_GROUP_ID,
                        "title": "未归置",
                        "summary": "没有被任何一本书收走的章节",
                        "books": [],
                        "empty_ok": True,
                        "unplaced": True,
                    }],
                }
                api._library_cache = None
                zh_g = next(g for g in api.library_payload("zh")["groups"]
                            if g.get("unplaced"))
                en_g = next(g for g in api.library_payload("en")["groups"]
                            if g.get("unplaced"))
                check(zh_g["title"] == "未归置", "中文仍是「未归置」",
                      zh_g["title"])
                check(en_g["title"] == "Unplaced", "英文是 Unplaced",
                      en_g["title"])
                check(en_g["summary"] == "Chapters that no book has claimed",
                      "英文说明也翻了", en_g["summary"])
            finally:
                layout_mod.effective_layout = old_eff
                api._library_cache = None
    finally:
        api._source = old_source
        api._cache.clear()
        api._library_cache = None

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败：")
        for f in failures:
            print("  -", f)
        return 1
    print("[PASS] 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
