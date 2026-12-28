"""Gemini CLI 会话重放测试 —— 固定操作日志，不碰真实 ~/.gemini。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book.sources.gemini_cli import GeminiSource  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def _line(**kw) -> str:
    return json.dumps(kw, ensure_ascii=False)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="recto-gemini-") as tmp:
        base = Path(tmp)
        sid = "11111111-1111-4111-8111-111111111111"
        proj = base / "proj"
        chats = proj / "chats"
        chats.mkdir(parents=True)
        hist = base / "history" / "proj"
        hist.mkdir(parents=True)
        (hist / ".project_root").write_text("/work", encoding="utf-8")

        records = [
            # 元数据行没有 type
            _line(sessionId=sid, projectHash="hash",
                  startTime="2026-01-01T00:00:00Z",
                  lastUpdated="2026-01-01T00:00:10Z", kind="main"),
            # 注入的上下文不算用户消息
            _line(id="ctx", type="user", timestamp="2026-01-01T00:00:00Z",
                  content=[{"text": "<session_context>\n...\n</session_context>"}]),
            _line(id="u1", type="user", timestamp="2026-01-01T00:00:01Z",
                  content=[{"text": "你好 \\(x\\)"}]),
            _line(id="g1", type="gemini", timestamp="2026-01-01T00:00:02Z",
                  content="", thoughts=[{"description": "先想一下"}],
                  toolCalls=[{"id": "t1", "name": "read_file",
                              "args": {"file_path": "a.txt"}}]),
            # 流式 patch：替换正文 + 合并工具结果
            _line(**{"$patch": {"updates": [{
                "id": "g1",
                "content": [{"text": "结果是 $a^2$"}],
                "toolCalls": [{"id": "t1", "result": [
                    {"functionResponse": {"response": {"output": "文件内容"}}}]}],
            }]}}),
            _line(id="u2", type="user", timestamp="2026-01-01T00:00:03Z",
                  content=[{"text": "继续"}]),
            _line(id="g2", type="gemini", timestamp="2026-01-01T00:00:04Z",
                  content="第二条"),
            # 回退：删掉 u2 及其之后
            _line(**{"$rewindTo": "u2"}),
            _line(id="u3", type="user", timestamp="2026-01-01T00:00:05Z",
                  content=[{"text": "重来"}]),
            _line(id="g3", type="gemini", timestamp="2026-01-01T00:00:06Z",
                  content="第三条"),
        ]
        (chats / f"session-2026-01-01T00-00-{sid[:8]}.jsonl").write_text(
            "\n".join(records) + "\n", encoding="utf-8")

        src = GeminiSource(root=base, history_root=base / "history")
        print("-- 1. 清单 --")
        ses = src.list_sessions()
        check(ses == [(sid, "你好 \\(x\\)")],
              "标题取第一条真正的用户消息", str(ses))
        check(src.source_name(sid) == "gemini", "来源名是 gemini")
        check(src.exists(sid), "exists=True")
        check(src.mtime_of(sid) != (0, 0), "mtime 不是零")

        print("\n-- 2. 重放 --")
        s = src.read_session(sid)
        check(s.cwd == "/work", "cwd 来自 .project_root", s.cwd)
        check(s.human_turns == 2, "回退后剩两条人类消息", str(s.human_turns))
        texts = [b.text for b in s.blocks if b.kind == "text"]
        check("结果是 $a^2$" in texts and "第三条" in texts,
              "patch 后的正文和回退后的新消息都在", str(texts))
        check("第二条" not in texts, "回退掉的消息不再出现")
        thinking = [b for b in s.blocks if b.kind == "thinking"]
        check(len(thinking) == 1 and thinking[0].text == "先想一下",
              "思考块被识别")
        tools = [b for b in s.blocks if b.kind == "tool_use"]
        check(len(tools) == 1, "工具调用只有一个", str(len(tools)))
        check(tools[0].tool_name == "read_file"
              and tools[0].tool_result == "文件内容",
              "工具结果按 patch 回填", f"{tools[0].tool_name}/{tools[0].tool_result}")

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[ OK ] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
