"""AI 回答语言测试 —— 界面是英文时，提示词必须是英文。

2026-10-22 用户实测：英文界面里选中英文段落、点 Ask AI、输入
"Explain this"，回答却是中文。根因不是模型，是**提示词全是中文**：
模型会跟着提示词的语言走。

这里不联网、不花钱，只检查三件事：
    1. Ask AI / AI 批注在 lang="en" 时发英文模板；
    2. 书内对话的系统提示词按语言切换；
    3. AI 重新分章的提示词、章名/导语语言要求也是英文。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_ai_language.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import api, chat  # noqa: E402
from book.model import BLOCK_TEXT, Block, SourceSession  # noqa: E402
from book.pipeline import chapterize, segment  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class RecordingEngine:
    """只记录提示词，不调用任何模型。"""

    name = "recording"

    def __init__(self, answer: str = "ok", last_meta: dict | None = None):
        self.answer = answer
        self.last_meta = last_meta
        self.prompts: list[str] = []

    def ask(self, prompt: str, *, timeout: float = 180) -> str:
        self.prompts.append(prompt)
        return self.answer

    def ask_with_cost(self, prompt: str, *, timeout: float = 180):
        self.prompts.append(prompt)
        return self.answer, 0.0


def ask_with(lang: str) -> tuple[dict, str]:
    eng = RecordingEngine("an answer")
    old = api._get_engine
    api._get_engine = lambda: eng
    try:
        out = api.ai_ask(
            "This sentence is marked as Important.",
            [{"role": "user", "text": "Explain this"},
             {"role": "assistant", "text": "It marks a key idea."}],
            "Explain this",
            "The whole chapter is about highlights.",
            lang=lang,
        )
    finally:
        api._get_engine = old
    return out, eng.prompts[0] if eng.prompts else ""


def mk_session(n: int = 8) -> SourceSession:
    return SourceSession(
        session_id="0" * 32,
        blocks=[
            Block(f"m{i:04d}:0", BLOCK_TEXT,
                  "human" if i % 2 == 0 else "assistant",
                  text=f"Message {i} in the conversation.")
            for i in range(n)
        ],
    )


def main() -> int:
    print("── 1. Ask AI：英文界面发英文提示词 ────────────────")
    out_en, prompt_en = ask_with("en")
    check(out_en.get("answer") == "an answer", "调用正常返回")
    check(out_en.get("cost_known") is True, "费用可信时 cost_known=True")
    check("Answer in the same language as the reader's question" in prompt_en,
          "提示词要求跟随提问语言")
    check("Earlier conversation" in prompt_en and "Reader: Explain this" in prompt_en,
          "英文模板 + 英文历史标签", prompt_en.splitlines()[0])
    check("读者" not in prompt_en and "【这段话】" not in prompt_en,
          "英文提示词里没有中文模板残留")

    _, prompt_zh = ask_with("zh")
    check("【这段话】" in prompt_zh and "读者：Explain this" in prompt_zh,
          "中文界面保持原来的中文模板与标签")

    # 服务商没给 usage 时，后端必须说「未知」，前端才不会显示 $0.00
    eng = RecordingEngine("an answer", last_meta={"cost_known": False})
    old = api._get_engine
    api._get_engine = lambda: eng
    try:
        out_unknown = api.ai_ask("text", [], "Explain this", lang="en")
    finally:
        api._get_engine = old
    check(out_unknown.get("cost_known") is False,
          "费用不可信时 cost_known=False", str(out_unknown))

    print("\n── 2. 书内对话：系统提示词按语言切换 ──────────────")
    session = mk_session(4)
    msgs_en = chat.build_messages(session, lang="en")
    system_en = msgs_en[0]["content"]
    check("You are a co-author of this book" in system_en,
          "英文系统提示词", system_en[:48])
    check("same language the reader is using" in system_en,
          "要求跟随读者语言")
    check("共同作者" not in system_en, "没有中文残留")

    msgs_zh = chat.build_messages(session, lang="zh")
    check("你是这本书的共同作者" in msgs_zh[0]["content"],
          "中文界面保持原系统提示词")

    print("\n── 4. AI 重新分章：章名/导语语言 ──────────────────")
    units = segment.as_reading_units(session)
    prep_en = chapterize._prepare(session, units, lang="en")
    prompt = prep_en["prompt"] if prep_en else ""
    check("Write titles and intros in English" in prompt,
          "英文分章提示词要求英文标题")
    check("Reader ·" in prompt and "chars:" in prompt,
          "英文正文行标签与单位")
    check("请分成" not in prompt and "用户 ·" not in prompt,
          "没有中文段落标签残留")

    prep_zh = chapterize._prepare(session, units, lang="zh")
    pz = prep_zh["prompt"] if prep_zh else ""
    check("请分成" in pz and "用户 ·" in pz, "中文界面保持原分章提示词")

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[PASS] AI 回答语言跟随界面语言")
    return 0


if __name__ == "__main__":
    sys.exit(main())
