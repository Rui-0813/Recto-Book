"""阶段 2 的后端测试：标注归属、乐观锁、按书计数。

不用 pytest，直接跑：

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_annotations.py

测试**不碰真实书库、也不依赖本机真实的 Claude 会话**：
· 先建一个临时目录并设成 ``ACB_LIBRARY``，书库读写都落在那里；
· 来源换成一个内存适配器（教程来源仍用真实的，因为它随程序打包）；
· put_annotations 的读/写/版本函数在进程内被替换成内存假实现。
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

# ⚠ 必须在 import book.* 之前设环境变量：store.DEFAULT_LIBRARY 在 import
# 时绑定一次，晚一步就会重新指回仓库里的 library/。
_TMP = tempfile.TemporaryDirectory(prefix="recto-ann-test-")
os.environ["ACB_LIBRARY"] = _TMP.name
os.environ["ACB_HOME"] = _TMP.name

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book import api, store  # noqa: E402
from book.model import BLOCK_TEXT, Annotation, Block, SourceSession  # noqa: E402
from book.sources.base import Source  # noqa: E402
from book.sources.builtin import BuiltinSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

#: 测试会话 id。形状像 UUID 只是为了让日志好读；内存适配器不在乎。
SAMPLE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class MemorySource(Source):
    """只存在于进程里的来源 —— 让测试不再依赖本机 ~/.claude 目录。"""

    name = "memory"

    def __init__(self) -> None:
        self._sessions = {
            SAMPLE: SourceSession(
                session_id=SAMPLE, title="测试会话", cwd="/tmp",
                started_at="", ended_at="",
                blocks=[Block(block_id="b1:0", kind=BLOCK_TEXT, role="human",
                              timestamp="", text="你好")],
            ),
            OTHER: SourceSession(
                session_id=OTHER, title="另一个会话", cwd="/tmp",
                started_at="", ended_at="",
                blocks=[Block(block_id="b2:0", kind=BLOCK_TEXT, role="human",
                              timestamp="", text="另一段")],
            ),
        }

    def list_sessions(self) -> list[tuple[str, str]]:
        return [(sid, s.title) for sid, s in self._sessions.items()]

    def read_session(self, session_id: str) -> SourceSession:
        try:
            return self._sessions[session_id]
        except KeyError:
            raise FileNotFoundError(session_id) from None

    def mtime_of(self, session_id: str) -> tuple[int, int]:
        return (1, 1) if session_id in self._sessions else (0, 0)

    def exists(self, session_id: str) -> bool:
        return session_id in self._sessions

    def source_name(self, session_id: str) -> str:
        return self.name if session_id in self._sessions else ""


# 教程示例标注来自打包资源，仍用真实适配器；其它来源全部内存化。
api._source = SourceRegistry([MemorySource(), BuiltinSource()])


def test_version() -> None:
    print("\n-- 1. 标注版本号（乐观锁的令牌） --")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        v0 = store.annotations_version(root)
        check(v0 == "0-0", "文件还不存在时版本是 0-0", v0)

        store.save_annotations([Annotation(ann_id="a1", book=SAMPLE)], root)
        v1 = store.annotations_version(root)
        check(bool(re.match(r"^\d+-\d+$", v1)), "版本形如 mtime-size", v1)

        store.save_annotations(
            [Annotation(ann_id="a1", book=SAMPLE),
             Annotation(ann_id="a2", book=SAMPLE)], root)
        v2 = store.annotations_version(root)
        check(v2 != v1, "写一次版本就变", f"{v1} -> {v2}")

        raw = json.loads((root / "annotations.json").read_text(encoding="utf-8"))
        check(len(raw["annotations"]) == 2, "落盘的是两条")


def test_book_scope() -> None:
    print("\n-- 2. 标注只能挂在源会话 / 旧复合书上 --")
    check(api._annotation_book_ok(SAMPLE), "内存来源里的会话 id 合法")
    check(not api._annotation_book_ok("b-deadbeef00"), "视图 id b-… 不合法")
    check(not api._annotation_book_ok("g-deadbeef00"), "分组 id g-… 不合法")
    check(not api._annotation_book_ok(""), "空 book 不合法")

    comps = api._composites()
    if comps:
        cid = next(iter(comps))
        check(api._annotation_book_ok(cid), "旧复合书 id 合法", cid)
    else:
        check(True, "临时书库里没有复合书，跳过（不影响契约）")


def test_put_with_memory_store() -> None:
    """把 store 的读/写/版本换成内存实现，测按书合并与 409。"""
    print("\n-- 3. 按书合并 + 版本冲突 --")

    state: dict = {
        "anns": [
            Annotation(ann_id="a1", book=SAMPLE, anchor="u:1.0"),
            Annotation(ann_id="b1", book=OTHER, anchor="u:2.0"),
        ],
        "version": "v1",
    }
    originals = (
        store.load_annotations,
        store.save_annotations,
        store.annotations_version,
    )

    def fake_load(root=None):
        return list(state["anns"])

    def fake_save(anns, root=None):
        state["anns"] = list(anns)
        state["version"] = "v" + str(int(state["version"][1:]) + 1)
        return Path("memory")

    try:
        store.load_annotations = fake_load
        store.save_annotations = fake_save
        store.annotations_version = lambda root=None: state["version"]

        # ① 版本一致：只替换 SAMPLE 这本书，OTHER 原样保留
        res = api.put_annotations(
            [asdict(Annotation(ann_id="a1", book=SAMPLE, anchor="u:1.0")),
             asdict(Annotation(ann_id="a3", book=SAMPLE, anchor="u:3.0"))],
            SAMPLE, base_version="v1")
        ids = sorted(a.ann_id for a in state["anns"])
        check(ids == ["a1", "a3", "b1"], "本书被替换、别书保留", str(ids))
        check(res["saved"] == 3, "返回值是文件里最终条数", str(res["saved"]))
        check(res["version"] == state["version"], "返回写完后的新版本")

        # ② 版本不匹配：抛冲突，且**一个字都不写**
        before = [a.ann_id for a in state["anns"]]
        try:
            api.put_annotations([], SAMPLE, base_version="已经过期的版本")
            check(False, "旧版本保存必须失败")
        except api.AnnotationConflict:
            check(True, "旧版本保存被 409 挡住")
        check([a.ann_id for a in state["anns"]] == before,
              "冲突时文件没有被改写", str([a.ann_id for a in state["anns"]]))

        # ③ 视图 id 直接拒绝
        try:
            api.put_annotations([], "b-deadbeef00", base_version=state["version"])
            check(False, "视图 id 必须被拒绝")
        except ValueError:
            check(True, "视图 id 保存被 400 挡住")

        # ④ 不带版本号必须拒绝 —— 空串不是"兼容旧客户端"，
        #    而是"我手里没有当前文件，直接覆盖"。
        before = [a.ann_id for a in state["anns"]]
        try:
            api.put_annotations(
                [asdict(Annotation(ann_id="x", book=SAMPLE))], SAMPLE)
            check(False, "缺 base_version 必须失败")
        except ValueError as exc:
            check(getattr(exc, "err_code", "") == "ann.need_version",
                  "缺 base_version 被 ann.need_version 挡住", str(exc))
        check([a.ann_id for a in state["anns"]] == before,
              "缺版本号时文件没有被改写")
    finally:
        (store.load_annotations,
         store.save_annotations,
         store.annotations_version) = originals


def test_todo_wiring() -> None:
    print("\n-- 4. 待办角标按书计数 --")
    check(api._visible_block_ids("b-does-not-exist") == set(),
          "未知书 id 返回空集合（不是 None）")

    # 只为这一小节提供一份固定的 payload，避免依赖真实布局/章表。
    original_payload = api.book_payload
    try:
        api.book_payload = lambda book_id, lang="zh": {
            "units": [{"block_id": f"{SAMPLE[:8]}:b1:0"}]}
        vis = api._visible_block_ids(SAMPLE)
    finally:
        api.book_payload = original_payload

    check(vis == {"b1:0"}, "源会话视图能算出可见块（已剥前缀）", str(vis))
    check(all(not re.match(r"^[0-9a-f]{8}:", b) for b in vis),
          "可见块集合用的是原始 ID（无视图前缀）")

    original = api._todo_counts
    try:
        api._todo_counts = lambda: {"b-1": 2}
        payload = {"groups": [{"books": [
            {"id": "b-1", "sources": [SAMPLE], "todos": 0},
            {"id": "b-2", "sources": [SAMPLE], "todos": 9},
        ]}]}
        api._decorate_todos(payload)
        books = payload["groups"][0]["books"]
        check(books[0]["todos"] == 2, "按书 id 挂角标")
        check(books[1]["todos"] == 0,
              "同一来源的另一本书不被连带计数", str(books[1]["todos"]))
    finally:
        api._todo_counts = original


def test_legacy_books() -> None:
    print("\n-- 5. 旧复合书的标注归属 --")
    comps = api._composites()
    if not comps:
        print("       临时书库里没有复合书，跳过")
        return
    cid = next(iter(comps))
    p = api.book_payload(cid)
    check(cid in p.get("legacy_annotation_books", []),
          "打开旧复合书时，它自己的 id 在可加载集合里", cid)
    check(bool(p.get("annotation_sources")),
          "同时带出全部源会话", str(p.get("annotation_sources")))


def test_demo_annotations() -> None:
    """教程示例：GET 时注入，POST 时丢弃 —— 绝不进用户文件。"""
    print("\n-- 6. 教程示例标注：现场注入、永不落盘 --")

    demo = api._demo_annotations()
    check(len(demo) == 4, "四档各一条", str(len(demo)))
    check(all(a.get("demo") is True for a in demo), "都带 demo 标记")
    check(all(a["ann_id"].startswith("tut-demo-") for a in demo),
          "id 使用只读前缀", str([a["ann_id"] for a in demo]))
    check(all(a["length"] == len(a["quote"]["exact"]) for a in demo),
          "长度与引文一致")

    state: dict = {"anns": [], "version": "v1"}
    originals = (
        store.load_annotations,
        store.save_annotations,
        store.annotations_version,
    )

    def fake_load(root=None):
        return list(state["anns"])

    def fake_save(anns, root=None):
        state["anns"] = list(anns)
        state["version"] = "v" + str(int(state["version"][1:]) + 1)
        return Path("memory")

    try:
        store.load_annotations = fake_load
        store.save_annotations = fake_save
        store.annotations_version = lambda root=None: state["version"]

        merged = api.annotations()
        seen = [a for a in merged if a.get("demo")]
        check(len(seen) == 4, "GET 列表里有四条示例", str(len(seen)))

        user = asdict(Annotation(ann_id="user-1", book=SAMPLE, anchor="u:1.0"))
        api.put_annotations([demo[0], user], SAMPLE, base_version="v1")
        ids = [a.ann_id for a in state["anns"]]
        check(ids == ["user-1"], "示例被过滤，用户标注照常保存", str(ids))
        check(not any(a.ann_id.startswith("tut-demo-") for a in state["anns"]),
              "文件里没有示例副本")
    finally:
        (store.load_annotations,
         store.save_annotations,
         store.annotations_version) = originals


def test_backup_gate() -> None:
    """备份失败时必须**阻止保存**，不能覆盖到无法回退。"""
    print("\n-- 7. 备份失败 → 保存中止 --")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "annotations.json"
        store.save_annotations([Annotation(ann_id="keep", book=SAMPLE)], root)
        before = path.read_bytes()

        original = store.backup_file
        try:
            store.backup_file = lambda p, keep=50: False
            try:
                store.save_annotations(
                    [Annotation(ann_id="new", book=SAMPLE)], root)
                check(False, "备份失败时保存必须失败")
            except store.UserRuntimeError as exc:
                check(getattr(exc, "err_code", "") == "store.backup_failed",
                      "错误码是 store.backup_failed", str(exc))
        finally:
            store.backup_file = original

        check(path.read_bytes() == before, "文件没有被覆盖")


def main() -> int:
    test_version()
    test_book_scope()
    test_put_with_memory_store()
    test_todo_wiring()
    test_legacy_books()
    test_demo_annotations()
    test_backup_gate()

    print("\n" + ("[ OK ] 全部通过" if not failures
                  else f"[FAIL] {len(failures)} 项失败"))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
