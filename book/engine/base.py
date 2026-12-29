"""引擎的共同接口。

上层只认 `ask()` 和 `ask_json()` 两个方法 —— 至于背后是本机 CLI、
粘贴板、还是 API key，上层不需要知道。
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod


def extract_json(text: str):
    """从模型的回答里抠出 JSON。

    模型很爱加 ```` ```json ```` 围栏，以及"好的，结果如下："这类前后废话。
    所以这里退两步：先去围栏，再取第一个 `{` 到最后一个 `}`。
    """
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)

    try:
        return json.loads(t)
    except json.JSONDecodeError:
        i, j = t.find("{"), t.rfind("}")
        if i >= 0 and j > i:
            return json.loads(t[i:j + 1])
        raise


ROLE_LABELS = {"system": "系统", "user": "用户", "assistant": "助手"}


def messages_to_prompt(messages) -> str:
    """把多轮消息压成一段提示词 —— 只给不支持 messages 的引擎用。

    单条消息原样返回，避免给提示词凭空加一层「用户：」前缀
    （现有分章/批注的提示词都是单条，行为必须保持不变）。
    """
    msgs = [m for m in (messages or []) if isinstance(m, dict)]
    if len(msgs) == 1 and msgs[0].get("role") in (None, "user"):
        return str(msgs[0].get("content") or "")

    parts: list[str] = []
    for m in msgs:
        role = str(m.get("role") or "user")
        content = str(m.get("content") or "")
        parts.append(f"{ROLE_LABELS.get(role, role)}：{content}")
    return "\n\n".join(parts)


class Engine(ABC):
    """一切 AI 引擎的共同接口。"""

    name: str = "engine"

    @abstractmethod
    def ask(self, prompt: str, *, timeout: float = 180) -> str:
        """问一句，拿回纯文本。失败就抛异常，不要返回空串装成功。"""

    def ask_json(self, prompt: str, *, timeout: float = 180):
        """问一句，拿回解析好的 JSON。"""
        return extract_json(self.ask(prompt, timeout=timeout))

    # ── 多轮对话 ──────────────────────────────────────────────────
    #
    # 这两个是**具体方法，不是抽象方法**。抽象方法会让 CliClaudeEngine
    # 和测试里的假引擎全部报「没有实现」—— 而它们其实只需要最朴素的
    # 退路：压成一段提示词。OpenAICompatEngine 再覆写成真正的多轮请求。

    def ask_messages(self, messages, *, timeout: float = 180) -> str:
        """多轮消息 → 一次回答。默认把消息压成一段提示词。"""
        return self.ask(messages_to_prompt(messages), timeout=timeout)

    def ask_messages_with_cost(self, messages, *, timeout: float = 180):
        """多轮消息 + 费用；默认沿用上一次调用的 last_meta。"""
        text = self.ask_messages(messages, timeout=timeout)
        usd = (getattr(self, "last_meta", None) or {}).get("usd")
        return text, float(usd or 0.0)

    def stream_events(self, messages, *, include_usage: bool = True,
                      timeout: float = 180):
        """流式多轮对话，产统一的事件：

            {"type": "delta", "text": "……"}
            {"type": "done", "text": "完整回答", "meta": {...},
             "finish_reason": "stop"}

        默认实现没有真流式 —— 先问完整答案，再当成一个 delta 发出去。
        对 CLI 引擎来说这已经是它能做到的最好程度；界面的行为不变。
        """
        text = self.ask_messages(messages, timeout=timeout)
        yield {"type": "delta", "text": text}
        yield {
            "type": "done",
            "text": text,
            "meta": getattr(self, "last_meta", None) or {},
            "finish_reason": "stop",
        }
