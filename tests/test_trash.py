"""回收站测试：快照、payload、备份排除、存档删除。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_trash.py
"""

from __future__ import annotations

import copy
import os
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book import api, claude_backup, overrides, session_backup  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class FakeAdapter:
    def __init__(self, root):
        self.root = root

    def list_sessions(self):
        return []


class FakeSource:
    def __init__(self):
        self.names = {"s1": "claude-code", "s2": "kimi-code"}
        self.roots: dict[str, object] = {}

    def list_sessions(self):
        return []

    def mtime_of(self, sid: str) -> float:
        return 0.0

    def source_name(self, sid: str) -> str:
        return self.names.get(sid, "")

    def ai_source_keys(self, sid: str) -> list[str]:
        # 和 SourceRegistry 同口径:适配器名就是来源键。
        name = self.names.get(sid, "")
        return [name] if name else []

    def get(self, name: str):
        root = self.roots.get(name)
        return FakeAdapter(root) if root is not None else None


def _book(book_id: str, sids: list[str]) -> dict:
    return {
        "id": book_id,
        "title": f"书 {book_id}",
        "segments": [{"session_id": sid, "from_block": f"{sid}:0",
                      "to_block": f"{sid}:9"} for sid in sids],
    }


def main() -> int:
    real_source = api._source
    api._source = FakeSource()
    try:
        with tempfile.TemporaryDirectory(prefix="recto-trash-") as tmp:
            lib = Path(tmp) / "library"

            print("-- 1. 删除快照 --")
            data = overrides._empty()
            group = {"id": "g1", "title": "一组"}
            book = _book("b1", ["s1"])
            book["hidden"] = True          # 模拟调用方已经先隐藏了 —— 快照要摘掉
            segs = book["segments"]
            entry = api._push_trash(data, group, book, [dict(s) for s in segs])
            check(entry["book"].get("hidden") is None,
                  "快照不继承 hidden 标记")
            check(entry["book"]["title"] == "书 b1", "快照保留书名")
            api._push_trash(data, group, book, [dict(s) for s in segs])
            check(len(data["trash"]) == 1, "同一本书重复删除只留一条",
                  str(len(data["trash"])))
            check(entry["deleted_at"], "记录删除时间")

            print("\n-- 2. 书架 payload --")
            payload = api._trash_payload(data)
            check(len(payload) == 1 and payload[0]["title"] == "书 b1",
                  "回收站条目出现在 payload")
            check(payload[0]["ai"] == ["Claude Code"],
                  "来源标签能算出来", str(payload[0]["ai"]))
            check(payload[0]["sessions"] == ["s1"], "带会话 id")

            print("\n-- 3. overrides 往返 --")
            data["purged_sessions"] = ["s1", "s2"]
            data["layout"] = {"groups": [{
                "id": "g1", "title": "一组",
                "books": [_book("b2", ["s2"])],
            }]}
            overrides.save(data, lib)
            loaded = overrides.load(lib)
            check(len(loaded["trash"]) == 1, "trash 写入后还能读回")
            check(loaded["purged_sessions"] == ["s1", "s2"],
                  "purged_sessions 写入后还能读回")

            print("\n-- 4. 自动备份排除 --")
            excluded = overrides.backup_excluded_sids(lib)
            check(excluded == {"s1"},
                  "只排除没有被可见书引用的已永久删除会话", str(excluded))

            print("\n-- 5. 删除 → 恢复（走 _edit_view） --")
            units = [{"block_id": "s1:0", "placement": "prose",
                      "role": "human", "text": "你好"}]
            chapters = [{"index": 0, "title": "第一章", "start_index": 0,
                         "block_id": "s1:0"}]
            real_shelved = api._shelved
            real_readings = api._layout_readings
            real_save = api.overrides.save
            api._shelved = lambda ov=None: ([], {}, [])
            api._layout_readings = lambda sid: (units, chapters, [])
            api.overrides.save = lambda data, root=None: None
            try:
                flow = overrides._empty()
                flow["layout"] = {"groups": [{
                    "id": "g1", "title": "一组",
                    "books": [_book("b-flow", ["s1"])],
                }]}
                api._edit_view(flow, {"action": "delete_view_book",
                                      "book_id": "b-flow"})
                check(len(flow.get("trash") or []) == 1,
                      "删除后进入回收站")
                check(len(flow.get("hidden_ranges") or []) == 1,
                      "删除仍写入 hidden_ranges")
                b0 = flow["layout"]["groups"][0]["books"][0]
                check(b0.get("hidden") is True, "书在布局里被标记隐藏")

                tid = flow["trash"][0]["id"]
                api._edit_view(flow, {"action": "restore_trash_book",
                                      "trash_id": tid})
                check(not flow.get("trash"), "恢复后回收站清空")
                check(not flow.get("hidden_ranges"), "恢复后隐藏区间被移除")
                b1 = flow["layout"]["groups"][0]["books"][0]
                check(not b1.get("hidden"), "恢复后书重新可见")
            finally:
                api._shelved = real_shelved
                api._layout_readings = real_readings
                api.overrides.save = real_save

            print("\n-- 6. 存档删除 --")
            croot = Path(tmp) / "claude"
            sroot = Path(tmp) / "session-backups"
            croot.mkdir(parents=True)
            (croot / "s1.jsonl").write_text("{}", encoding="utf-8")
            (croot / "s2.jsonl").write_text("{}", encoding="utf-8")
            (sroot / "kimi-code" / "s1").mkdir(parents=True)
            (sroot / "kimi-code" / "s1" / "wire.jsonl").write_text("{}",
                                                                   encoding="utf-8")
            (sroot / "kimi-code" / "s2").mkdir(parents=True)

            real_backup_dir = claude_backup.backup_dir
            real_backup_root = session_backup.backup_root
            real_state = (claude_backup.load_state, claude_backup.save_state)
            saved_state = {}
            claude_backup.backup_dir = lambda root=None: croot  # type: ignore
            session_backup.backup_root = lambda root=None: sroot  # type: ignore
            claude_backup.load_state = lambda root=None: {  # type: ignore
                "sessions": {"s1": {}, "s2": {}}}
            claude_backup.save_state = lambda state, root=None: (  # type: ignore
                saved_state.update(state))
            try:
                removed = api._delete_session_archives(["s1"])
                check(removed == 2, "删掉 Claude 文件 + 通用存档目录",
                      str(removed))
                check(not (croot / "s1.jsonl").exists(), "Claude 存档已删除")
                check(not (sroot / "kimi-code" / "s1").exists(),
                      "通用存档目录已删除")
                check((croot / "s2.jsonl").exists(), "没传的会话不受影响")
                check("s1" not in saved_state.get("sessions", {}),
                      "Claude 状态里的条目也清掉")
            finally:
                claude_backup.backup_dir = real_backup_dir
                session_backup.backup_root = real_backup_root
                claude_backup.load_state, claude_backup.save_state = real_state

            print("\n-- 7. 我的对话 / 导入书也进回收站 --")
            live_sid = "a" * 32
            imp_sid = "b" * 32
            live_dir = Path(tmp) / "live"
            imp_dir = Path(tmp) / "imports"
            live_dir.mkdir()
            imp_dir.mkdir()
            live_file = live_dir / f"{live_sid}.jsonl"
            imp_file = imp_dir / f"{imp_sid}.jsonl"
            live_file.write_text("{}\n", encoding="utf-8")
            imp_file.write_text("{}\n", encoding="utf-8")
            api._source.names[live_sid] = "live"
            api._source.names[imp_sid] = "imported"
            api._source.roots["live"] = live_dir
            api._source.roots["imported"] = imp_dir

            st = {"data": overrides._empty()}
            st["data"]["imported_groups"] = {imp_sid: "g1"}
            real_load = api.overrides.load
            real_save = api.overrides.save
            real_get = api.get_session
            real_shelved = api._shelved
            real_readings = api._layout_readings
            real_arrange = api.arrange.load
            api.overrides.load = lambda root=None: copy.deepcopy(st["data"])
            api.overrides.save = lambda data, root=None: st.__setitem__(
                "data", copy.deepcopy(data))
            api.get_session = lambda sid: types.SimpleNamespace(
                title="Live 测试" if sid == live_sid else "Import 测试")
            api._shelved = lambda ov=None: ([], {}, [])
            api._layout_readings = lambda sid: ([], [], [])
            api.arrange.load = lambda root=None: {}
            try:
                api.edit({"action": "delete_part", "session_id": live_sid})
                tr = st["data"]["trash"]
                check(st["data"]["parts"][live_sid]["hidden"] is True,
                      "live 删除只记 hidden")
                check(len(tr) == 1 and tr[0]["kind"] == "live"
                      and tr[0]["title"] == "Live 测试",
                      "live 进回收站并带标题", str(tr))

                api.edit({"action": "restore_trash_book",
                          "trash_id": tr[0]["id"]})
                check(not st["data"].get("trash"), "live 恢复后回收站清空")
                check(not st["data"]["parts"][live_sid].get("hidden"),
                      "live 恢复后不再隐藏")

                api.edit({"action": "delete_part", "session_id": live_sid})
                api.edit({"action": "purge_trash_book",
                          "trash_id": st["data"]["trash"][0]["id"]})
                check(not live_file.exists(), "live 永久删除会删会话文件")
                check(st["data"]["parts"][live_sid].get("hidden") is True,
                      "live 永久删除后仍保持隐藏")
                check(not st["data"].get("trash"), "live 永久删除后回收站清空")

                api.edit({"action": "delete_part", "session_id": imp_sid})
                tr = st["data"]["trash"]
                check(len(tr) == 1 and tr[0]["kind"] == "imported"
                      and tr[0]["title"] == "Import 测试",
                      "导入书进回收站", str(tr))
                api.edit({"action": "purge_trash_book",
                          "trash_id": tr[0]["id"]})
                check(not imp_file.exists(), "导入书永久删除会删导入副本")
                check(imp_sid not in st["data"].get("imported_groups", {}),
                      "导入书永久删除会忘掉归置记录")
            finally:
                api.overrides.load = real_load
                api.overrides.save = real_save
                api.get_session = real_get
                api._shelved = real_shelved
                api._layout_readings = real_readings
                api.arrange.load = real_arrange
    finally:
        api._source = real_source

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[ OK ] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
