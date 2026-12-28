"""Kimi Code 官方导出 ZIP 的导入测试 —— 自包含，不依赖 _samples。"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book.importer import import_bytes, parse_export  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def _line(**kw) -> str:
    return json.dumps(kw, ensure_ascii=False)


def _zip_bytes() -> bytes:
    sid = "session_11111111-1111-4111-8111-111111111111"
    manifest = {
        "sessionId": sid, "title": "Kimi 导出测试",
        "wireProtocolVersion": "1.5",
        "workspaceDir": "/work",
    }
    state = {"id": sid, "title": "Kimi 导出测试", "cwd": "/work",
             "createdAt": 1796000000000, "updatedAt": 1796000010000}
    wire = [
        _line(type="metadata", protocol_version="1.5"),
        _line(type="turn.prompt", promptId="p1", turnId=1,
              origin={"kind": "user"},
              input=[{"type": "text",
                      "text": "<system>x</system><meta/>你好 \\(x\\)"}]),
        _line(type="context.append_loop_event",
              event={"type": "content.part", "uuid": "u1",
                     "part": {"type": "text", "text": "回答 $a^2$"}}),
        _line(type="context.append_loop_event",
              event={"type": "tool.call", "uuid": "u2",
                     "toolCallId": "t1", "name": "Read",
                     "args": {"path": "a"}}),
        _line(type="context.append_loop_event",
              event={"type": "tool.result", "toolCallId": "t1",
                     "result": {"output": "内容"}}),
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        z.writestr("state.json", json.dumps(state, ensure_ascii=False))
        z.writestr("agents/main/wire.jsonl",
                   "\n".join(wire) + "\n")
    return buf.getvalue()


def main() -> int:
    raw = _zip_bytes()
    print("-- 1. 识别为 Kimi 导出 --")
    parsed = parse_export(raw, "session_x.zip")
    check(parsed["format"] == "kimi-code", "format=kimi-code", parsed["format"])
    check(parsed["title"] == "Kimi 导出测试", "标题来自 manifest", parsed["title"])
    conv = parsed["conversations"][0]
    check(conv["source_id"].startswith("session_"), "source_id 保留会话 id",
          conv["source_id"])
    roles = [m["role"] for m in conv["messages"]]
    check(roles == ["human", "assistant"], "只导入正文/角色", str(roles))
    check(conv["messages"][0]["text"] == "你好 \\(x\\)",
          "system/meta 被清洗", repr(conv["messages"][0]["text"]))

    print("\n-- 2. 实际落盘 + 判重 --")
    with tempfile.TemporaryDirectory(prefix="recto-kimi-export-") as tmp:
        root = Path(tmp) / "imports"
        first = import_bytes(raw, "session_x.zip", imports_root=root)
        check(first["created"] == 1 and first["books"][0]["format"] == "kimi-code",
              "写成一本 Kimi 导入书", str(first["books"][0]["status"]))
        path = Path(first["books"][0]["path"])
        check(path.is_file() and path.stat().st_size > 0, "规范化文件存在")
        again = import_bytes(raw, "session_x.zip", imports_root=root)
        check(again["books"][0]["status"] == "duplicate", "重复导入判重",
              again["books"][0]["status"])

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[ OK ] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
