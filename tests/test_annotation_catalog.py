"""批注清单（⑤）的后端测试 —— 不联网、不碰真实书库。

覆盖：
    - 三个范围：全书架 / 分组 / 单本书
    - 「按顺序」是文档位置序，不是创建时间
    - 每行换算到「哪本书、哪一章」
    - 书还在但内容被删、或书整个不在 → **都不列**（孤儿只计数）
    - 分组 / 章节计数
    - 非法范围报 ann.bad_scope

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_annotation_catalog.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import api, overrides, store  # noqa: E402
from book.errors import UserValueError  # noqa: E402
from book.model import BLOCK_TEXT, Annotation, Block, SourceSession  # noqa: E402
from book.sources.base import Source  # noqa: E402
from book.sources.imported import ImportedSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class StaticSource(Source):
    name = "claude-code"

    def __init__(self, sessions: list[SourceSession]):
        self._sessions = {s.session_id: s for s in sessions}

    def list_sessions(self):
        return [(sid, s.title) for sid, s in self._sessions.items()]

    def read_session(self, sid: str) -> SourceSession:
        if sid not in self._sessions:
            raise FileNotFoundError(sid)
        return self._sessions[sid]

    def mtime_of(self, sid: str):
        return (1, 1) if sid in self._sessions else (0, 0)


S1 = "11111111" + "0" * 24
S2 = "22222222" + "0" * 24
MISSING_BOOK = "99999999" + "0" * 24


def make_sessions() -> list[SourceSession]:
    return [
        SourceSession(
            session_id=S1,
            title="第一本书",
            cwd="/work/shared",
            blocks=[
                Block("s1m0:0", BLOCK_TEXT, "human", text="第一句话。"),
                Block("s1m1:0", BLOCK_TEXT, "assistant", text="第一句回答。"),
                Block("s1m2:0", BLOCK_TEXT, "human", text="第二句话。"),
            ],
        ),
        SourceSession(
            session_id=S2,
            title="第二本书",
            cwd="/work/shared",
            blocks=[
                Block("s2m0:0", BLOCK_TEXT, "human", text="另一本书的开头。"),
                Block("s2m1:0", BLOCK_TEXT, "assistant", text="另一本书的回答。"),
            ],
        ),
    ]


def ann(aid: str, sid: str, anchor: str, *, kind="highlight",
        color="important", created="", text="") -> Annotation:
    return Annotation(
        ann_id=aid, book=sid, anchor=anchor, offset=0, length=1,
        quote={"exact": text or aid, "prefix": "", "suffix": ""},
        kind=kind, color=color, created_at=created,
        messages=([{"role": "user", "text": "问"}] if kind == "thread" else []),
    )


ANNOTATIONS = [
    # 创建得最早，但在文档里最靠后 —— 用来证明排序看位置不看时间
    ann("a-late", S1, "s1m2:0.0", color="todo", created="2026-01-01",
        text="第二句话。"),
    ann("a-early", S1, "s1m0:0.0", color="important", created="2026-12-31",
        text="第一句话。"),
    ann("a-thread", S1, "s1m1:0.0", kind="thread", created="2026-06-01",
        text="第一句回答。"),
    ann("a-other", S2, "s2m0:0.0", color="question", created="2026-02-02",
        text="另一本书的开头。"),
    # 书还在，但这一段被删了 → 不该出现在清单里
    ann("a-hidden", S1, "s1m9:0.0", text="已经删掉的一段"),
    # 书整个不在 → 标「找不到原书」
    ann("a-lost", MISSING_BOOK, "gone:0.0", text="原书没了"),
]


def main() -> int:
    old_source = api._source
    old_load, old_save, old_mtime = (overrides.load, overrides.save,
                                     overrides.mtime)
    old_arrange_load = api.arrange.load
    old_cached = api.chapterize.cached_for
    old_load_anns = store.load_annotations
    old_version = store.annotations_version

    try:
        with tempfile.TemporaryDirectory(prefix="ann-catalog-test-") as tmp:
            root = Path(tmp)
            api._source = SourceRegistry([
                StaticSource(make_sessions()),
                ImportedSource(root / "imports"),
            ])
            api._cache.clear()
            api._library_cache = None
            api._catalog_cache = None

            overrides.load = lambda r=None: old_load(r if r else root)
            overrides.save = lambda d, r=None: old_save(d, r if r else root)
            overrides.mtime = lambda r=None: old_mtime(r if r else root)
            api.arrange.load = lambda: {}
            api.chapterize.cached_for = lambda *a, **k: None
            store.load_annotations = lambda r=None: list(ANNOTATIONS)
            store.annotations_version = lambda r=None: "test-version"

            lib = api.library_payload()
            group = next(g for g in lib["groups"]
                         if len(g.get("books") or []) == 2)
            gid = group["id"]
            check(len(group["books"]) == 2, "两本书在同一个分组",
                  str(len(group["books"])))
            book1 = next(b for b in group["books"] if S1 in b["sources"])
            book2 = next(b for b in group["books"] if S2 in b["sources"])

            print("── 1. 全书架：文档位置序 ──────────────────────────")
            cat = api.annotations_catalog("shelf", lang="zh")
            rows = cat["annotations"]
            ids = [a["ann_id"] for a in rows]
            check(len(rows) == 4, "四条可见（删段 / 删书都不列）", str(ids))
            check("a-hidden" not in ids, "被删段的标注不出现")
            check("a-lost" not in ids, "原书不在的标注也不出现")
            check(ids.index("a-early") < ids.index("a-thread")
                  < ids.index("a-late"),
                  "同一本书里按块顺序排，不看创建时间", str(ids))
            late = next(a for a in rows if a["ann_id"] == "a-late")
            early = next(a for a in rows if a["ann_id"] == "a-early")
            check(late["chapter_title"] != early["chapter_title"],
                  "两句话落在不同章里",
                  f"{early['chapter_title']} / {late['chapter_title']}")
            check(late["book_id"] == book1["id"], "书 id 换算正确",
                  late["book_id"])
            check(cat["orphaned"] == 1, "孤儿只计数、不出现在列表里",
                  str(cat["orphaned"]))

            print("\n── 2. 分组 / 单本书 ──────────────────────────────")
            g = api.annotations_catalog("group", gid, lang="zh")
            check(len(g["annotations"]) == 4
                  and all(a["group_id"] == gid
                          for a in g["annotations"]),
                  "分组范围只留这一个组", str(len(g["annotations"])))
            check(g["orphaned"] == 0, "分组范围不掺孤儿")
            check({b["book_id"] for b in g["books"]}
                  == {book1["id"], book2["id"]},
                  "分组里两本书都出现")
            b1 = api.annotations_catalog("book", book1["id"], lang="zh")
            check(len(b1["annotations"]) == 3
                  and all(a["book_id"] == book1["id"]
                          for a in b1["annotations"]),
                  "单本书范围", str(len(b1["annotations"])))
            check(len(b1["books"]) == 1
                  and len(b1["books"][0]["chapters"]) == 2,
                  "书的章节计数", str(b1["books"]))

            print("\n── 2b. 老标注的原文块（清单页补 display 用） ──────")
            early_row = next(a for a in rows if a["ann_id"] == "a-early")
            check(early_row.get("length") == 1, "行里带 length",
                  str(early_row.get("length")))
            check(bool(early_row.get("block_key")),
                  "缺 display 的老标注带 block_key")
            texts = cat.get("block_texts") or {}
            check(early_row.get("block_key") in texts,
                  "block_texts 里有对应原文")
            check("第一句话。" in (texts.get(early_row.get("block_key")) or ""),
                  "原文是 Markdown 源文")
            check(set(b1.get("block_texts") or {}) <= set(texts),
                  "单本书范围只回用得到的原文块")

            print("\n── 3. 计数 ────────────────────────────────────────")
            by_id = {b["book_id"]: b for b in cat["books"]}
            check(by_id[book1["id"]]["count"] == 3, "第一本 3 条",
                  str(by_id[book1["id"]]["count"]))
            check(by_id[book2["id"]]["count"] == 1, "第二本 1 条")
            check(sum(c["count"] for c in by_id[book1["id"]]["chapters"]) == 3,
                  "章节计数加起来等于书的计数")

            print("\n── 4. 非法范围 ────────────────────────────────────")
            try:
                api.annotations_catalog("nope", lang="zh")
                check(False, "非法范围应当报错")
            except UserValueError as exc:
                check(getattr(exc, "err_code", "") == "ann.bad_scope",
                      "非法范围 → ann.bad_scope",
                      str(getattr(exc, "err_code", "")))
    finally:
        api._source = old_source
        overrides.load, overrides.save, overrides.mtime = (
            old_load, old_save, old_mtime)
        api.arrange.load = old_arrange_load
        api.chapterize.cached_for = old_cached
        store.load_annotations = old_load_anns
        store.annotations_version = old_version
        api._cache.clear()
        api._library_cache = None
        api._catalog_cache = None

    print()
    if failures:
        print(f"FAILED {len(failures)}:")
        for f in failures:
            print("  -", f)
        return 1
    print("所有批注清单测试通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
