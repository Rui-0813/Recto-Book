"""辅导模式的提示词：模式选择、状态注入、开场信息跨窗口保留。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_tutor_prompt.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import chat, plan  # noqa: E402
from book.model import BLOCK_TEXT, Block, SourceSession  # noqa: E402

failures: list[str] = []

SID = "0" * 32


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def session(n: int = 3) -> SourceSession:
    """一场有几轮的对话；n=30 用来验证「状态不靠历史记住」。"""
    blocks = []
    for i in range(n):
        role = "human" if i % 2 == 0 else "assistant"
        blocks.append(Block(f"{SID}:m{i}:0", BLOCK_TEXT, role,
                            text=f"消息{i}"))
    return SourceSession(session_id=SID, blocks=blocks)


def tutor_plan() -> dict:
    p = plan.empty()
    p["intake"] = ["我想三周学会 Python", "零基础", "每天 30 分钟"]
    p["items"] = [
        {"id": "p1", "title": "变量与类型", "done": True},
        {"id": "p2", "title": "条件与循环", "done": False},
        {"id": "p3", "title": "函数与参数", "done": False},
    ]
    return p


def test_normal_prompt() -> None:
    msgs = chat.build_messages(session())
    system = msgs[0]["content"]
    check("共同作者" in system, "没有计划时仍用共同作者提示词")
    check("私人教师" not in system, "普通对话不混入辅导提示词")
    check("radio-group" not in system, "共同作者不要求交互卡片")


def test_tutor_prompt_zh() -> None:
    msgs = chat.build_messages(session(), plan=tutor_plan())
    system = msgs[0]["content"]
    check("私人教师" in system, "辅导模式用私人教师提示词")
    check("我想三周学会 Python" in system, "开场信息被注入")
    check("[x] 1. 变量与类型" in system, "已完成项标记为 x")
    check("[ ] 2. 条件与循环" in system, "未完成项标记为空格")
    check("第 2 步：条件与循环" in system, "当前位置指向第一个未完成项")
    check("已完成 1/3" in system, "进度数字正确")
    check("计划进度同步" in system and "- [x]" in system,
          "要求模型讲完一步后复述任务列表并勾选")
    check("radio-group" in system and "DIL.useState" in system,
          "辅导模式带可交互组件语法")
    check("GenUI.issueNewTurn" in system, "按钮能把答案发回下一轮")


def test_tutor_first_turn() -> None:
    # 第一条用户消息在生成回复前就已经进了 intake；此时还没有助手回复。
    p = plan.empty()
    p["intake"] = ["我想三周学会 Python"]
    system = chat.build_messages(session(1), plan=p)[0]["content"]
    check("这是第一轮" in system, "没有助手回复 → 第一轮")
    check("不要开始讲解" in system, "第一轮明确要求先提问")
    check("我想三周学会 Python" in system, "第一轮也带着开场信息")


def test_tutor_waiting_for_plan() -> None:
    p = plan.empty()
    p["intake"] = ["我想三周学会 Python", "零基础"]
    system = chat.build_messages(session(2), plan=p)[0]["content"]
    check("还没有制定" in system, "助手已回复但还没计划 → 提醒给出计划")
    check("这是第一轮" not in system, "不再重复第一轮规则")


def test_tutor_state_beats_history_window() -> None:
    """核心断言：开场信息不在最近 20 条里，也必须出现在系统提示词里。"""
    msgs = chat.build_messages(session(30), plan=tutor_plan())
    system = msgs[0]["content"]
    check("我想三周学会 Python" in system,
          "第 30 轮仍能拿到最初的目标")
    check(len(msgs) <= chat.HISTORY_MESSAGES + 1,
          "历史仍然只带 20 条（另加 system）", f"{len(msgs)} 条")


def test_tutor_prompt_en() -> None:
    system = chat.build_messages(session(), lang="en",
                                 plan=tutor_plan())[0]["content"]
    check("personal tutor" in system, "英文辅导提示词")
    check("[Learning plan]" in system, "英文计划标题")
    check("[Current position] Step 2: 条件与循环" in system,
          "英文当前位置", "（标题保留模型原文，不翻译）")
    check("This is the first turn" not in system, "有计划时不再走开场规则")
    check("Plan progress sync" in system and "- [x]" in system,
          "英文提示词也要求同步计划进度")
    check("radio-group" in system and "DIL.useState" in system,
          "英文辅导模式也带组件语法")
    check("personal tutor" not in chat.build_messages(
        session(), lang="en")[0]["content"], "英文普通对话不变")


def main() -> int:
    test_normal_prompt()
    test_tutor_prompt_zh()
    test_tutor_first_turn()
    test_tutor_waiting_for_plan()
    test_tutor_state_beats_history_window()
    test_tutor_prompt_en()

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败：")
        for f in failures:
            print("  -", f)
        return 1
    print("[PASS] 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
