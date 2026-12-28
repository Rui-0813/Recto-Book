"""通用会话存档测试 —— 增量、固定、以及三个来源的缺源回退。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_session_backup.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from compression import zstd  # noqa: E402

from book import session_backup  # noqa: E402
from book.sources.deepseek_harness import DeepSeekSource  # noqa: E402
from book.sources.gemini_cli import GeminiSource  # noqa: E402
from book.sources.kimi_code import KimiCodeSource  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class FakeAdapter:
    name = "fake"

    def __init__(self, files: dict[str, list[tuple[str, Path]]]) -> None:
        self.files = files

    def backup_files(self):
        return self.files


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="recto-backup-") as tmp:
        base = Path(tmp)
        lib = base / "library"
        src = _write(base / "live" / "a.txt", "第一版")

        print("-- 1. 通用增量复制 --")
        fake = FakeAdapter({"sid-a": [("a.txt", src)]})
        r1 = session_backup.run_incremental(lib, adapters=[fake])
        check(r1["copied"] == 1 and r1["failed"] == 0, "第一次复制", str(r1))
        dst = lib / "session-backups" / "fake" / "sid-a" / "a.txt"
        check(dst.is_file() and dst.read_text(encoding="utf-8") == "第一版",
              "目标文件内容正确")

        r2 = session_backup.run_incremental(lib, adapters=[fake])
        check(r2["skipped"] == 1 and r2["copied"] == 0, "未变化时跳过", str(r2))

        # mtime/size 变了一点点 → 重拷
        src.write_text("第二版内容更长", encoding="utf-8")
        r3 = session_backup.run_incremental(lib, adapters=[fake])
        check(r3["copied"] == 1, "源变化后重拷", str(r3))
        check(dst.read_text(encoding="utf-8") == "第二版内容更长", "内容已更新")

        print("\n-- 2. 固定会话 --")
        pin = session_backup.pin_sessions(["sid-a", "nope"], lib,
                                          adapters=[fake])
        check(pin["copied"] == 1 and pin["missing"] == ["nope"],
              "固定时只备份存在的 sid", str(pin))
        st = session_backup.status(lib)
        check(st["backed_up"] == 1 and st["files"] >= 1,
              "状态统计会话与文件数", str(st))

        print("\n-- 3. Kimi 缺源回退 --")
        kimi_live = base / "kimi" / "ws" / "sess_11111111-1111-4111-8111-111111111111"
        _write(kimi_live / "state.json", json.dumps(
            {"id": "session_11111111-1111-4111-8111-111111111111",
             "title": "Kimi 测试"}, ensure_ascii=False))
        _write(kimi_live / "agents" / "main" / "wire.jsonl", json.dumps(
            {"type": "turn.prompt", "promptId": "p1", "origin": {"kind": "user"},
             "input": [{"text": "Kimi 你好"}]}, ensure_ascii=False) + "\n")
        kimi_backup = lib / "session-backups" / "kimi-code"
        kimi = KimiCodeSource(root=base / "kimi", backup_root=kimi_backup)
        session_backup.run_incremental(lib, adapters=[kimi])
        check((kimi_backup / "11111111-1111-4111-8111-111111111111"
               / "wire.jsonl").is_file(), "Kimi 会话文件已存档")
        # 模拟源被删：新适配器只指向空目录，但能看到存档
        empty_kimi = base / "kimi-empty"
        kimi2 = KimiCodeSource(root=empty_kimi, backup_root=kimi_backup)
        check(any(sid.startswith("11111111") for sid, _ in kimi2.list_sessions()),
              "Kimi 源删除后仍能从存档列出")
        ss = kimi2.read_session("11111111-1111-4111-8111-111111111111")
        check(any(b.text == "Kimi 你好" for b in ss.blocks),
              "Kimi 源删除后仍能从存档读正文")

        print("\n-- 4. Gemini 缺源回退 --")
        gsid = "22222222-2222-4222-8222-222222222222"
        gpath = base / "gemini" / "proj" / "chats" / "session-x.jsonl"
        _write(gpath, json.dumps(
            {"sessionId": gsid, "projectHash": "h"}, ensure_ascii=False) + "\n"
            + json.dumps({"id": "u1", "type": "user",
                          "content": [{"text": "Gemini 你好"}]},
                         ensure_ascii=False) + "\n")
        gbackup = lib / "session-backups" / "gemini"
        gem = GeminiSource(root=base / "gemini", history_root=base / "gh",
                           backup_root=gbackup)
        session_backup.run_incremental(lib, adapters=[gem])
        gem2 = GeminiSource(root=base / "gemini-empty",
                            history_root=base / "gh",
                            backup_root=gbackup)
        check(gsid in dict(gem2.list_sessions()), "Gemini 源删除后仍能列出")
        check(any(b.text == "Gemini 你好"
                  for b in gem2.read_session(gsid).blocks),
              "Gemini 源删除后仍能读正文")

        print("\n-- 5. DeepSeek 缺源回退 --")
        dsid = "33333333-3333-4333-8333-333333333333"
        dpath = base / "dsh" / "ws" / f"session-{dsid}" / "session.v4.jsonl.zstd"
        dpath.parent.mkdir(parents=True, exist_ok=True)
        dpath.write_bytes(zstd.compress((
            json.dumps({"type": "session", "id": f"session-{dsid}",
                        "createdAt": 1767225600000, "cwd": "C:\\w"},
                       ensure_ascii=False) + "\n"
            + json.dumps({"type": "user/message", "time": 1767225601000,
                          "data": {"id": "u1", "source": {"kind": "user"},
                                   "content": [{"type": "text",
                                                "text": "DeepSeek 你好"}]}},
                         ensure_ascii=False) + "\n"
        ).encode("utf-8")))
        dbackup = lib / "session-backups" / "deepseek-harness"
        ds = DeepSeekSource(root=base / "dsh", attachments_root=base / "att",
                            backup_root=dbackup)
        session_backup.run_incremental(lib, adapters=[ds])
        ds2 = DeepSeekSource(root=base / "dsh-empty",
                             attachments_root=base / "att",
                             backup_root=dbackup)
        check(dsid in dict(ds2.list_sessions()), "DeepSeek 源删除后仍能列出")
        check(any(b.text == "DeepSeek 你好"
                  for b in ds2.read_session(dsid).blocks),
              "DeepSeek 源删除后仍能读正文")

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[ OK ] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
