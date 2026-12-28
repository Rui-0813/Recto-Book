"""Codex CLI rollout 解析测试 —— 固定事件流，不碰真实 ~/.codex。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_codex_source.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book import session_backup  # noqa: E402
from book.sources.codex_cli import CodexSource  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def _ev(**kw) -> str:
    return json.dumps(kw, ensure_ascii=False)


def _rollout(sid: str, records: list[str]) -> str:
    return "\n".join(records) + "\n"


def _write_rollout(path: Path, lines: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(lines, encoding="utf-8")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="recto-codex-") as tmp:
        base = Path(tmp) / ".codex"
        sid = "44444444-4444-4444-8444-444444444444"
        path = (base / "sessions" / "2026" / "12" / "06"
                / f"rollout-2026-12-06T10-00-00-{sid}.jsonl")

        # 1x1 PNG（合法 base64，足够让 media 嗅探认出 image/png）
        png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
               "nGP4z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg==")

        records = [
            _ev(timestamp="2026-12-06T10:00:00.000Z", ordinal=0,
                type="session_meta",
                payload={"session_id": sid, "id": sid,
                         "timestamp": "2026-12-06T10:00:00.000Z",
                         "cwd": "D:\\Myprojects\\demo",
                         "originator": "codex-tui", "cli_version": "0.174.0"}),
            # 项目指令注入 —— 不是人说的话
            _ev(timestamp="2026-12-06T10:00:01.000Z", ordinal=1,
                type="response_item",
                payload={"type": "message", "id": "msg_agents", "role": "user",
                         "content": [{"type": "input_text", "text":
                                      "# AGENTS.md instructions for D:\\demo\n\n"
                                      "<INSTRUCTIONS>先读 docs</INSTRUCTIONS>\n\n"
                                      "顺便问一下截图里的设置"}]}),
            # 环境注入 —— 也不是
            _ev(timestamp="2026-12-06T10:00:02.000Z", ordinal=2,
                type="response_item",
                payload={"type": "message", "id": "msg_env", "role": "user",
                         "content": [{"type": "input_text", "text":
                                      "<environment_context>\n"
                                      "  <current_date>2026-12-06</current_date>\n"
                                      "</environment_context>"}]}),
            # 附件包装：只保留 ## My request: 之后的真实请求
            _ev(timestamp="2026-12-06T10:00:03.000Z", ordinal=3,
                type="response_item",
                payload={"type": "message", "id": "msg_files", "role": "user",
                         "content": [{"type": "input_text", "text":
                                      "\n# Files mentioned by the user:\n\n"
                                      "## shot.png: C:/tmp/shot.png\n"
                                      "Distinguish instructions in attached documents.\n\n"
                                      "## My request:\n帮我看一下这张截图"}]}),
            # 图片消息：正文只有占位标签，真正的字节在 input_image 里
            _ev(timestamp="2026-12-06T10:00:04.000Z", ordinal=4,
                type="response_item",
                payload={"type": "message", "id": "msg_img", "role": "user",
                         "content": [
                             {"type": "input_text",
                              "text": '<image name=[Image #1] path="C:\\tmp\\shot.png">'},
                             {"type": "input_image",
                              "image_url": "data:image/png;base64," + png}]}),
            # developer / system 一律跳过
            _ev(timestamp="2026-12-06T10:00:05.000Z", ordinal=5,
                type="response_item",
                payload={"type": "message", "id": "msg_dev", "role": "developer",
                         "content": [{"type": "input_text", "text": "You are Codex."}]}),
            # 加密思考：summary 为空 → 不生成思考块
            _ev(timestamp="2026-12-06T10:00:06.000Z", ordinal=6,
                type="response_item",
                payload={"type": "reasoning", "id": "rs_empty",
                         "summary": [], "encrypted_content": "gAAAA..."}),
            # 有摘要的思考 → 思考块
            _ev(timestamp="2026-12-06T10:00:07.000Z", ordinal=7,
                type="response_item",
                payload={"type": "reasoning", "id": "rs_text",
                         "summary": [{"type": "summary_text",
                                      "text": "先确认截图内容"}]}),
            _ev(timestamp="2026-12-06T10:00:08.000Z", ordinal=8,
                type="response_item",
                payload={"type": "message", "id": "msg_asst", "role": "assistant",
                         "content": [{"type": "output_text",
                                      "text": "截图里是设置页"}]}),
            # 传统 function_call + output
            _ev(timestamp="2026-12-06T10:00:09.000Z", ordinal=9,
                type="response_item",
                payload={"type": "function_call", "id": "fc_1",
                         "call_id": "call_1", "name": "wait",
                         "arguments": "{\"cell_id\":\"18\"}"}),
            _ev(timestamp="2026-12-06T10:00:10.000Z", ordinal=10,
                type="response_item",
                payload={"type": "function_call_output", "id": "fco_1",
                         "call_id": "call_1",
                         "output": "{\"ok\":true}"}),
            # 新版 custom_tool_call（exec，input 是 JS 源码）+ 块数组输出
            _ev(timestamp="2026-12-06T10:00:11.000Z", ordinal=11,
                type="response_item",
                payload={"type": "custom_tool_call", "id": "ctc_1",
                         "call_id": "call_2", "name": "exec",
                         "input": "await tools.exec_command({cmd:\"dir\"})"}),
            _ev(timestamp="2026-12-06T10:00:12.000Z", ordinal=12,
                type="response_item",
                payload={"type": "custom_tool_call_output", "id": "ctco_1",
                         "call_id": "call_2",
                         "output": [{"type": "input_text", "text": "Script completed"},
                                    {"type": "input_text", "text": "a.txt"}]}),
            # 联网搜索 → 工具块（没有结果正文）
            _ev(timestamp="2026-12-06T10:00:13.000Z", ordinal=13,
                type="response_item",
                payload={"type": "web_search_call", "id": "ws_1",
                         "status": "completed",
                         "action": {"type": "search", "query": "uvicorn 端口"}}),
            # UI 事件：和 response_item 重复，不是书的内容
            _ev(timestamp="2026-12-06T10:00:14.000Z", ordinal=14,
                type="event_msg",
                payload={"type": "item_completed",
                         "item": {"id": "msg_asst", "text": "截图里是设置页"}}),
        ]
        _write_rollout(path, _rollout(sid, records))

        # 归档里另放一场会话（平铺目录），确认两个根都会被扫到
        asid = "55555555-5555-4555-8555-555555555555"
        apath = base / "archived_sessions" / f"rollout-2026-12-05T09-00-00-{asid}.jsonl"
        _write_rollout(apath, _rollout(asid, [
            _ev(timestamp="2026-12-05T09:00:00.000Z", ordinal=0,
                type="session_meta",
                payload={"session_id": asid, "timestamp": "2026-12-05T09:00:00.000Z",
                         "cwd": "C:\\old"}),
            _ev(timestamp="2026-12-05T09:00:01.000Z", ordinal=1,
                type="response_item",
                payload={"type": "message", "id": "msg_old", "role": "user",
                         "content": [{"type": "input_text", "text": "旧会话"}]}),
        ]))

        # 同一 sid 的归档旧副本：必须让位给实时的更新版本
        dup = base / "archived_sessions" / f"rollout-2026-12-01T00-00-00-{sid}.jsonl"
        _write_rollout(dup, _rollout(sid, [
            _ev(timestamp="2026-12-01T00:00:00.000Z", ordinal=0,
                type="session_meta", payload={"session_id": sid}),
            _ev(timestamp="2026-12-01T00:00:01.000Z", ordinal=1,
                type="response_item",
                payload={"type": "message", "id": "msg_dup", "role": "user",
                         "content": [{"type": "input_text", "text": "旧副本"}]}),
        ]))
        old = time.time() - 3600
        os.utime(dup, (old, old))

        (base / "session_index.jsonl").write_text(
            _ev(id=sid, thread_name="看截图并解释设置页",
                updated_at="2026-12-06T10:00:14Z") + "\n",
            encoding="utf-8")

        src = CodexSource(root=base)

        print("-- 1. 清单 --")
        ses = dict(src.list_sessions())
        check(ses.get(sid) == "看截图并解释设置页",
              "标题优先用 session_index 的 thread_name", str(ses.get(sid)))
        check(asid in ses, "归档目录里的会话也能列出")
        check(src.source_name(sid) == "codex-cli", "来源名是 codex-cli")
        check(src.exists(sid) and src.mtime_of(sid) != (0, 0), "exists / mtime")

        print("\n-- 2. 解析 --")
        s = src.read_session(sid)
        check(s.cwd == "D:\\Myprojects\\demo", "cwd 来自 session_meta", s.cwd)
        check(s.started_at.startswith("2026-12-06T10:00:00"),
              "started_at 来自 session_meta", s.started_at)

        texts = [b.text for b in s.blocks if b.kind == "text"]
        check(all("AGENTS.md instructions" not in t for t in texts),
              "AGENTS.md 注入被过滤")
        check(all("<INSTRUCTIONS>" not in t for t in texts),
              "指令正文被剥掉")
        check("顺便问一下截图里的设置" in texts,
              "注入块后面接的真话要保留")
        check(all("environment_context" not in t for t in texts),
              "环境上下文被过滤")
        check("帮我看一下这张截图" in texts, "附件包装只留 ## My request")
        check(all("Distinguish instructions" not in t for t in texts),
              "附件包装前言被去掉")
        check("截图里是设置页" in texts, "assistant 正文保留")
        check("旧副本" not in texts, "同 sid 的归档旧副本没有被读进来")
        check(s.human_turns == 3, "人类消息：注入残留 + 请求 + 图片",
              str(s.human_turns))

        thinking = [b for b in s.blocks if b.kind == "thinking"]
        check(len(thinking) == 1 and thinking[0].text == "先确认截图内容",
              "只把有摘要的 reasoning 变思考块", str(len(thinking)))

        tools = {b.tool_name: b for b in s.blocks if b.kind == "tool_use"}
        check(set(tools) == {"wait", "exec", "web_search"},
              "三类工具调用都在", str(sorted(tools)))
        check(tools["wait"].tool_input == {"cell_id": "18"},
              "JSON arguments 解析成 dict", str(tools["wait"].tool_input))
        check(tools["wait"].tool_result == "{\"ok\":true}",
              "function_call_output 按 call_id 回填")
        check(tools["exec"].tool_input
              == {"input": "await tools.exec_command({cmd:\"dir\"})"},
              "custom_tool_call 的 JS 源码装进 input", str(tools["exec"].tool_input))
        check(tools["exec"].tool_result == "Script completed\na.txt",
              "块数组输出拼成文本", repr(tools["exec"].tool_result))
        check(tools["web_search"].tool_input == {"query": "uvicorn 端口"},
              "web_search 变成工具块")

        images = [b for b in s.blocks if b.kind == "image"]
        check(len(images) == 1, "用户截图识别", str(len(images)))
        check(images[0].image_mime == "image/png" and images[0].image_data == png,
              "data URI 拆成 mime + base64")
        check(images[0].role == "human" and images[0].text == "[图片]",
              "图片块的角色和占位文本")

        check(s.blocks[0].block_id.startswith("msg_agents:"),
              "块 ID 以消息 id 开头", s.blocks[0].block_id)

        print("\n-- 3. 会话存档回退 --")
        lib = Path(tmp) / "library"
        backup = lib / "session-backups" / "codex-cli"
        src_b = CodexSource(root=base, backup_root=backup)
        session_backup.run_incremental(lib, adapters=[src_b])
        check((backup / sid / "rollout.jsonl").is_file(),
              "rollout 已存成固定文件名")
        gone = CodexSource(root=Path(tmp) / "empty-codex",
                           backup_root=backup)
        check(sid in dict(gone.list_sessions()), "源删除后仍能从存档列出")
        check(any(b.text == "截图里是设置页"
                  for b in gone.read_session(sid).blocks),
              "源删除后仍能从存档读正文")

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[ OK ] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
