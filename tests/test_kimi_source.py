"""Kimi Code 协议日志解析测试 —— 固定事件流，不碰真实 ~/.kimi-code。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book.sources.kimi_code import KimiCodeSource  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def _line(**kw) -> str:
    return json.dumps(kw, ensure_ascii=False)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="recto-kimi-") as tmp:
        root = Path(tmp) / "sessions"
        sdir = root / "wm_test" / "session_test"
        (sdir / "agents" / "main").mkdir(parents=True)
        sid = "11111111-1111-4111-8111-111111111111"
        (sdir / "state.json").write_text(json.dumps({
            "id": f"session_{sid}", "title": "Kimi 测试会话", "cwd": "/work",
            "createdAt": 1795523845597, "updatedAt": 1795523900000,
        }, ensure_ascii=False), encoding="utf-8")

        wire = [
            _line(type="metadata", protocol_version="1.5"),
            _line(type="turn.prompt", agentId="main", promptId="p1",
                  turnId=1, time=1795523846000,
                  origin={"kind": "user"},
                  input=[{"type": "text", "text": "讲一下 \\(x^2\\)"}]),
            _line(type="context.append_loop_event", agentId="main",
                  time=1795523847000,
                  event={"type": "content.part", "uuid": "u1", "turnId": 1,
                         "part": {"type": "text", "text": "结果是 $a^2$。"}}),
            _line(type="context.append_loop_event", agentId="main",
                  time=1795523847500,
                  event={"type": "content.part", "uuid": "u2", "turnId": 1,
                         "part": {"type": "think", "think": "先展开。"}}),
            _line(type="context.append_loop_event", agentId="main",
                  time=1795523848000,
                  event={"type": "tool.call", "uuid": "u3", "turnId": 1,
                         "toolCallId": "t1", "name": "Read",
                         "args": {"path": "a.txt"}}),
            _line(type="context.append_loop_event", agentId="main",
                  time=1795523848500,
                  event={"type": "tool.result", "toolCallId": "t1",
                         "result": {"output": "文件内容"}}),
            _line(type="turn.ended", agentId="main", turnId=1,
                  reason="completed", time=1795523900000),
        ]
        (sdir / "agents" / "main" / "wire.jsonl").write_text(
            "\n".join(wire) + "\n", encoding="utf-8")

        src = KimiCodeSource(root=root)
        print("-- 1. 清单 --")
        sessions = src.list_sessions()
        check(sessions == [(sid, "Kimi 测试会话")],
              "列出 Kimi 会话（去掉 session_ 前缀）", str(sessions))
        check(src.source_name(sid) == "kimi-code", "来源名是 kimi-code")
        check(src.exists(sid), "exists=True")
        check(src.mtime_of(sid) != (0, 0), "mtime 不是零")

        print("\n-- 2. 解析 --")
        s = src.read_session(sid)
        check(s.title == "Kimi 测试会话", "标题来自 state.json", s.title)
        check(s.cwd == "/work", "cwd 来自 state.json", s.cwd)
        check(s.human_turns == 1, "一条人类消息", str(s.human_turns))
        kinds = [(b.kind, b.role) for b in s.blocks]
        check(("text", "human") in kinds and ("text", "assistant") in kinds,
              "人类 / AI 正文都在", str(kinds))
        check(("thinking", "assistant") in kinds, "思考块被识别")
        check(("tool_use", "assistant") in kinds, "工具调用被识别")
        tool = next(b for b in s.blocks if b.kind == "tool_use")
        check(tool.tool_name == "Read" and tool.tool_result == "文件内容",
              "工具结果按 toolCallId 回填", f"{tool.tool_name}/{tool.tool_result}")
        check(s.char_count > 0, "正文字数 > 0", str(s.char_count))

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[ OK ] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
