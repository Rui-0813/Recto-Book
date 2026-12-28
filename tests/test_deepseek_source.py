"""DeepSeek Harness 会话解析测试 —— 固定事件流，不碰真实 ~/.dsh。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_deepseek_source.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from compression import zstd  # noqa: E402

from book.sources.deepseek_harness import DeepSeekSource  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def _ev(**kw) -> str:
    return json.dumps(kw, ensure_ascii=False)


def _write_zstd(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zstd.compress(("\n".join(lines) + "\n").encode("utf-8")))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="recto-deepseek-") as tmp:
        base = Path(tmp)
        sid = "22222222-2222-4222-8222-222222222222"
        path = base / "ws" / f"session-{sid}" / "session.v4.jsonl.zstd"

        # 两个附件：一个用户发的图，一个工具返回的图。
        img_user = b"\x89PNG-user"
        img_tool = b"\x89PNG-tool"
        att_root = base / "attachments"
        for raw, digest in ((img_user, "aa" * 32), (img_tool, "bb" * 32)):
            obj = att_root / digest[:2] / digest
            obj.parent.mkdir(parents=True, exist_ok=True)
            obj.write_bytes(raw)

        records = [
            _ev(type="session", version=4, id=f"session-{sid}",
                createdAt=1767225600000,  # 2026-01-01T00:00:00Z
                cwd="C:\\work", agentPreset="standard"),
            # 注入的上下文不是用户消息
            _ev(type="user/message", seq=1, time=1767225601000,
                data={"id": "ctx", "role": "user",
                      "source": {"kind": "runtime-context"},
                      "content": [{"type": "text", "text": "Current runtime context"}]}),
            _ev(type="user/message", seq=2, time=1767225602000,
                data={"id": "u1", "role": "user",
                      "source": {"kind": "user"},
                      "content": [{"type": "text", "text": "你好 $x^2$"}]}),
            _ev(type="user/message", seq=3, time=1767225603000,
                data={"id": "u2", "role": "user",
                      "source": {"kind": "user"},
                      "content": [{"type": "image", "attachment": {
                          "attachmentId": "sha256:" + "aa" * 32,
                          "mediaType": "image/png", "width": 800, "height": 600,
                          "name": "image.png"}}]}),
            _ev(type="assistant/message", seq=4, time=1767225604000,
                data={"turn": 1, "step": 1, "message": {
                    "id": "a1", "role": "assistant",
                    "content": [
                        {"type": "reasoning", "text": "先想一想"},
                        {"type": "text", "text": "答案在这里"},
                        {"type": "tool-call", "id": "call-1", "name": "read",
                         "arguments": "{\"path\": \"a.txt\"}"},
                    ]}}),
            _ev(type="tool/result", seq=5, time=1767225605000,
                data={"turn": 1, "step": 1, "message": {
                    "role": "tool", "toolCallId": "call-1",
                    "content": [
                        {"type": "text", "text": "文件内容"},
                        {"type": "image", "attachment": {
                            "attachmentId": "sha256:" + "bb" * 32,
                            "mediaType": "image/png", "bytes": 9}},
                    ]}}),
            # 标题后出现的 provider 版本覆盖 fallback
            _ev(type="session/title", seq=6, time=1767225606000,
                data={"title": "临时标题", "source": {"kind": "fallback"}}),
            _ev(type="session/title", seq=7, time=1767225607000,
                data={"title": "真正的标题", "source": {"kind": "provider"}}),
        ]
        _write_zstd(path, records)

        src = DeepSeekSource(root=base, attachments_root=att_root)

        print("-- 1. 清单 --")
        ses = src.list_sessions()
        check(ses == [(sid, "真正的标题")], "sid 去掉 session- 前缀，标题取最后一次",
              str(ses))
        check(src.source_name(sid) == "deepseek-harness", "来源名")
        check(src.exists(sid) and src.mtime_of(sid) != (0, 0), "exists / mtime")

        print("\n-- 2. 解析 --")
        s = src.read_session(sid)
        check(s.cwd == "C:\\work", "cwd 来自 session 事件顶层", s.cwd)
        check(s.started_at.startswith("2026-01-01T00:00:00"),
              "createdAt 转 UTC ISO", s.started_at)
        check(s.human_turns == 2, "注入的 runtime-context 不算人类消息",
              str(s.human_turns))
        texts = [b.text for b in s.blocks if b.kind == "text"]
        check("你好 $x^2$" in texts and "答案在这里" in texts,
              "用户与 AI 正文都在", str(texts))
        check("Current runtime context" not in texts, "系统注入被过滤")

        thinking = [b for b in s.blocks if b.kind == "thinking"]
        check(len(thinking) == 1 and thinking[0].text == "先想一想",
              "reasoning 变成思考块")

        tools = [b for b in s.blocks if b.kind == "tool_use"]
        check(len(tools) == 1, "工具调用只有一个", str(len(tools)))
        check(tools[0].tool_name == "read"
              and tools[0].tool_input == {"path": "a.txt"},
              "工具参数解析成 dict", f"{tools[0].tool_name}/{tools[0].tool_input}")
        check(tools[0].tool_result == "文件内容", "工具结果按 toolCallId 回填",
              tools[0].tool_result)
        check(len(tools[0].result_images) == 1
              and tools[0].result_images[0]["data"],
              "工具返回里的图片被收集")

        images = [b for b in s.blocks if b.kind == "image"]
        check(len(images) == 1, "用户图片识别", str(len(images)))
        check(images[0].image_width == 800 and images[0].image_height == 600,
              "图片尺寸从附件元数据带出")
        check(images[0].image_mime == "image/png" and images[0].image_data,
              "图片字节从内容寻址仓库读入")

        check(s.blocks[0].block_id.startswith("u1:"), "块 ID 以消息 id 开头")

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[ OK ] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
