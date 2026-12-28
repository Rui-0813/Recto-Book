"""解析测试 —— **完全自包含的固定样本**，不读本机真实会话。

早期这组测试直接读 `~/.claude/projects` 里的《AI 对话书籍化界面》：
换一台机器、清理一次历史、或者换个用户名，测试就红一片，而且分不清
是解析器坏了还是"素材没了"。现在改成在临时目录里现场生成两份
Claude Code JSONL，断言全部来自这两份文件。

覆盖的坑（和真实格式一一对应）：

* `type:"user"` ≠ 真人发言 —— 工具返回也挂 user；
* `message.content` 可能是字符串，也可能是块数组；
* thinking / Read 折叠、Bash/Edit 进卡片、AskUserQuestion 是分岔点；
* tool_use 的结果要靠 tool_use_id 回填；
* 一句人话都没有的会话会被清洗掉。

不用 pytest（本项目零第三方依赖），直接跑：

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_parse.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book.model import BLOCK_TEXT, BLOCK_TOOL  # noqa: E402
from book.pipeline import cleanse, segment  # noqa: E402
from book.sources.claude_code import ClaudeCodeSource  # noqa: E402

SID = "5b6f289d-c212-4572-aadc-b07a64add63e"
EMPTY_SID = "a5817fba-0000-4000-8000-000000000000"

HUMAN_TEXT = "我有个想法，想跟你商议：把 AI 对话渲染成一本可翻阅的书。"
ASSISTANT_TEXT = "好，我先拆一下问题。"
FOLLOW_UP = "继续。"

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def _rec(**kw) -> str:
    return json.dumps(kw, ensure_ascii=False)


def _write_fixture(root: Path) -> None:
    """在 ``root/<project>/<sid>.jsonl`` 写两份会话。

    记录形状刻意混用真实文件里的两种 content：字符串和块数组。
    """
    proj = root / "C--Users-Example-project"
    proj.mkdir(parents=True)

    lines = [
        # 来源自己生成的标题
        _rec(type="ai-title", aiTitle="AI 对话书籍化界面"),

        # 坑 2：content 是字符串 —— 真人打字最常见的形式
        _rec(type="user", uuid="u1", cwd="/work/demo",
             timestamp="2026-01-01T00:00:00Z",
             origin={"kind": "human"},
             message={"content": HUMAN_TEXT}),

        # 一条 assistant 记录 = 一个块序列：正文 + 思考 + 四个工具
        _rec(type="assistant", uuid="u2", timestamp="2026-01-01T00:00:01Z",
             message={"content": [
                 {"type": "text", "text": ASSISTANT_TEXT},
                 {"type": "thinking", "thinking": "先读文件再决定怎么改。"},
                 {"type": "tool_use", "id": "t-read", "name": "Read",
                  "input": {"file_path": "a.py"}},
                 {"type": "tool_use", "id": "t-bash", "name": "Bash",
                  "input": {"command": "ls"}},
                 {"type": "tool_use", "id": "t-ask", "name": "AskUserQuestion",
                  "input": {"questions": [{"question": "先做哪个？",
                                           "options": [{"label": "解析"}]}]}},
                 {"type": "tool_use", "id": "t-edit", "name": "Edit",
                  "input": {"file_path": "a.py"}},
             ]}),

        # 工具返回：role=user，但 origin 不是 human —— 必须回填，不能算人话
        _rec(type="user", uuid="u3", timestamp="2026-01-01T00:00:02Z",
             message={"content": [
                 {"type": "tool_result", "tool_use_id": "t-read",
                  "content": "读到了"},
                 {"type": "tool_result", "tool_use_id": "t-bash",
                  "content": "列出来了"},
             ]}),

        # 坑 2 的另一半：content 是块数组的用户消息
        _rec(type="user", uuid="u4", timestamp="2026-01-01T00:00:03Z",
             origin={"kind": "human"},
             message={"content": [{"type": "text", "text": FOLLOW_UP}]}),

        # 图片块：走卡片，不占正文
        _rec(type="user", uuid="u5", timestamp="2026-01-01T00:00:04Z",
             origin={"kind": "human"},
             message={"content": [{
                 "type": "image",
                 "source": {"type": "base64", "media_type": "image/png",
                            "data": ""},
             }]}),

        # 噪音记录：解析器必须当没看见
        _rec(type="mode", mode="default"),
    ]
    (proj / f"{SID}.jsonl").write_text("\n".join(lines) + "\n",
                                       encoding="utf-8")

    # 空壳会话：没有任何真人发言 —— 清洗时必须丢掉
    empty = [
        _rec(type="ai-title", aiTitle=""),
        _rec(type="assistant", uuid="e1", timestamp="2026-01-01T00:01:00Z",
             message={"content": [{"type": "text", "text": "自动跑的。"}]}),
    ]
    (proj / f"{EMPTY_SID}.jsonl").write_text("\n".join(empty) + "\n",
                                             encoding="utf-8")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="recto-parse-test-") as tmp:
        root = Path(tmp)
        _write_fixture(root)
        src = ClaudeCodeSource(root=root)

        print("── 1. 会话清单 ─────────────────────────────────────")
        sessions = src.list_sessions()
        print(f"       共 {len(sessions)} 场会话")
        check(len(sessions) == 2, "能列出会话", f"{len(sessions)} 场")
        titles = dict(sessions)
        check(titles.get(SID) == "AI 对话书籍化界面",
              "标题是现成的（捡来源自己生成的）", titles.get(SID, ""))

        print("\n── 2. 解析样本书 ───────────────────────────────────")
        s = src.read_session(SID)
        print(f"       标题: {s.title}")
        print(f"       目录: {s.cwd}")
        print(f"       时间: {s.started_at}  →  {s.ended_at}")
        print(f"       块数: {len(s.blocks)}")
        print(f"       真人发言: {s.human_turns} 句")
        print(f"       正文字数: {s.char_count}")

        check(s.title == "AI 对话书籍化界面", "捡到了来源自带的标题", s.title)
        check(s.cwd == "/work/demo", "捡到了 cwd", s.cwd)
        check(len(s.blocks) == 9, "解析出了 9 个块", str(len(s.blocks)))
        check(s.human_turns == 3, "真人块 = 3（两段文字 + 一张图）",
              f"{s.human_turns} 块")
        check(s.char_count == len(HUMAN_TEXT) + len(ASSISTANT_TEXT) + len(FOLLOW_UP),
              "正文字数只算文本块", str(s.char_count))
        check(s.started_at == "2026-01-01T00:00:00Z"
              and s.ended_at == "2026-01-01T00:00:04Z",
              "首尾时间", f"{s.started_at} → {s.ended_at}")

        print("\n── 3. 坑 1：type=user 不等于「用户说的话」───────────")
        human = [b for b in s.blocks if b.role == "human"]
        assistant = [b for b in s.blocks if b.role == "assistant"]
        print(f"       human 块 {len(human)} / assistant 块 {len(assistant)}")
        check(len(human) == 3 and len(assistant) == 6,
              "工具返回没有被算进 human", f"{len(human)}/{len(assistant)}")
        check(all(b.kind == BLOCK_TEXT for b in human
                  if b.role == "human" and b.kind != "image"),
              "真人文本块都是正文")

        print("\n── 4. 第一段正文就是那句话 ─────────────────────────")
        first = next(b for b in s.blocks if b.role == "human"
                     and b.kind == BLOCK_TEXT)
        preview = first.text[:40]
        print(f"       「{preview}…」")
        check(first.text.startswith("我有个想法，想跟你商议"),
              "第一段真人发言正确", preview)
        check(":" in first.block_id and first.block_id.split(":")[0],
              "锚点格式是 uuid:块序号", first.block_id)

        print("\n── 5. 坑 2：content 是字符串的也吃到了 ──────────────")
        check(any(b.block_id.endswith(":0") for b in s.blocks),
              "字符串形式的 content 被解析（块序号 0）")
        check(any(b.block_id == "u4:0" for b in s.blocks),
              "块数组形式的用户文本也被解析")

        print("\n── 6. 工具调用与结果回填 ───────────────────────────")
        tools = [b for b in s.blocks if b.kind == BLOCK_TOOL]
        with_result = [b for b in tools if b.tool_result]
        print(f"       工具调用 {len(tools)} 次，其中 {len(with_result)} 次回填了结果")
        check(len(tools) == 4, "解析出四个工具调用", f"{len(tools)} 次")
        check(len(with_result) == 2, "两个 tool_result 回填成功",
              f"{len(with_result)}/{len(tools)}")
        by_name = {b.tool_name: b for b in tools}
        check(by_name["Read"].tool_result == "读到了", "Read 结果回填")
        check(by_name["Bash"].tool_result == "列出来了", "Bash 结果回填")

        print("\n── 7. 切段：四个去处 ──────────────────────────────")
        units = segment.as_reading_units(s)
        st = segment.stats(units)
        print(f"       {st}   （合计 {sum(st.values())} 个阅读单元）")

        # 金样本：数字全部来自上面那份固定 fixture，换机器不会变。
        check(st["prose"] == 3, "正文段落 = 3（真人 2 + AI 1）", str(st["prose"]))
        check(st["card"] == 3, "页边栏卡片 = 3（Bash / Edit / 图片）",
              str(st["card"]))
        check(st["folded"] == 2, "折叠 = 2（思考 + Read）", str(st["folded"]))
        check(st["event"] == 1, "结构事件 = 1（AskUserQuestion）",
              str(st["event"]))
        check(all(u["block_id"] for u in units), "每个阅读单元都带锚点")

        read_unit = next(u for u in units if u.get("tool") == "Read")
        check(read_unit["placement"] == "folded", "Read 被折叠（噪音）")

        print("\n── 8. 清洗：空壳会话被丢掉 ─────────────────────────")
        all_sessions = [src.read_session(sid) for sid, _ in sessions]
        kept, dropped = cleanse.cleanse(all_sessions)
        print(f"       保留 {len(kept)} 场 / 丢弃 {len(dropped)} 场")
        check(len(kept) == 1 and len(dropped) == 1,
              "只保留有真人发言的那场", f"{len(kept)}/{len(dropped)}")
        check(dropped[0].session_id == EMPTY_SID, "丢掉的是空壳会话")
        check(len(kept) + len(dropped) == len(all_sessions), "清洗没有丢数据")

        print("\n── 9. 噪音没混进来 ─────────────────────────────────")
        noise = [b for b in s.blocks
                 if b.kind not in ("text", "tool_use", "thinking", "image")]
        check(not noise, "没有垃圾块混进内容层", f"{len(noise)} 个")

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项未通过：")
        for f in failures:
            print(f"    - {f}")
        return 1
    print("[ OK ] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
