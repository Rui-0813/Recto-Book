"""Claude Code 会话存档：增量复制、来源回退、固定、开关状态。

全部在临时目录里跑，不碰真实 `~/.claude/projects` 和真实书库。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_claude_backup.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book import api, claude_backup  # noqa: E402
from book.sources.claude_code import ClaudeCodeSource  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def _session(path: Path, text: str = "hello") -> None:
    rec = {
        "type": "user", "uuid": "u1", "cwd": "/work",
        "timestamp": "2026-01-01T00:00:00Z",
        "origin": {"kind": "human"},
        "message": {"content": text},
    }
    path.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="recto-claude-backup-") as tmp:
        base = Path(tmp)
        claude = base / "claude"
        lib = base / "library"
        proj = claude / "proj"
        proj.mkdir(parents=True)
        sid1 = "11111111-1111-4111-8111-111111111111"
        sid2 = "22222222-2222-4222-8222-222222222222"
        _session(proj / f"{sid1}.jsonl", "one")
        _session(proj / f"{sid2}.jsonl", "two")

        print("-- 1. 增量复制 --")
        r1 = claude_backup.run_incremental(root=lib, source_root=claude)
        check(r1["copied"] == 2 and r1["skipped"] == 0,
              "首次复制两个会话", str(r1))
        check((lib / "claude-backups" / f"{sid1}.jsonl").is_file(),
              "存档文件存在")
        st = claude_backup.status(root=lib)
        check(st["configured"] is False and st["effective"] is True,
              "默认：未确认但实际开启", str(st))
        check(st["backed_up"] == 2, "状态里的数量", str(st["backed_up"]))

        r2 = claude_backup.run_incremental(root=lib, source_root=claude)
        check(r2["copied"] == 0 and r2["skipped"] == 2,
              "没变化时只跳过", str(r2))

        _session(proj / f"{sid1}.jsonl", "one changed")
        r3 = claude_backup.run_incremental(root=lib, source_root=claude)
        check(r3["copied"] == 1 and r3["skipped"] == 1,
              "只复制改动过的", str(r3))

        print("\n-- 2. 源文件删掉后从存档读 --")
        (proj / f"{sid1}.jsonl").unlink()
        src = ClaudeCodeSource(root=claude,
                               backup_root=lib / "claude-backups")
        listed = dict(src.list_sessions())
        check(sid1 in listed, "备份里的会话仍出现在清单")
        s = src.read_session(sid1)
        check(s.human_turns == 1 and s.char_count == len("one changed"),
              "能从存档解析正文", f"{s.human_turns}/{s.char_count}")

        print("\n-- 3. 开关状态 --")
        st = claude_backup.set_auto(False, root=lib)
        check(st["configured"] is True and st["effective"] is False,
              "关闭后 configured=true / effective=false", str(st))
        skipped = claude_backup.auto_run(root=lib, source_root=claude)
        check(skipped.get("skipped") is True, "关闭后启动不自动跑", str(skipped))

        print("\n-- 4. 固定某书 --")
        sid3 = "33333333-3333-4333-8333-333333333333"
        _session(proj / f"{sid3}.jsonl", "three")
        pinned = claude_backup.pin_sessions([sid3, "missing-id"],
                                            root=lib, source_root=claude)
        check(pinned["copied"] == 1, "固定复制了新会话", str(pinned))
        check(pinned["missing"] == ["missing-id"], "找不到的 id 被报告",
              str(pinned["missing"]))
        check((lib / "claude-backups" / f"{sid3}.jsonl").is_file(),
              "固定后的存档文件存在")

        print("\n-- 5. 缺失书统计 --")
        class StubSource:
            def exists(self, sid):
                return sid == "present"

        old_source = api._source
        try:
            api._source = StubSource()
            ov = {"layout": {"groups": [{
                "title": "G",
                "books": [
                    {"id": "b1", "title": "有源",
                     "segments": [{"session_id": "present"}]},
                    {"id": "b2", "title": "缺源",
                     "segments": [{"session_id": "gone"}]},
                    {"id": "b3", "title": "部分缺源",
                     "segments": [{"session_id": "present"},
                                  {"session_id": "gone2"}]},
                ],
            }]}}
            missing = api._layout_missing_books(ov)
            check(missing["books"] == 1 and missing["partial"] == 1,
                  "完全缺源 1 本、部分缺源 1 本", str(missing))
            check(missing["items"][0]["title"] == "缺源",
                  "缺失清单带书名", str(missing["items"]))
        finally:
            api._source = old_source

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[ OK ] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
