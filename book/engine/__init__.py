"""AI 引擎适配器 —— 本项目的**第四道可替换接缝**。

前三道是：数据来源（sources/）、外壳（run.py）、呈现层（web/）。
这一道是 AI 引擎。

为什么要有这一层
----------------
编书的活（自动分章、起标题、写章前导语、归置到书架）**不需要固定用某个模型**。
把它抽象出来，换模型时不用改任何别的东西。

三种实现，共用同一份提示词契约：
    A  复用本机 claude CLI   ← v1 的方案，代码保留兼容，v2 界面不再提供
    B  生成提示词 → 用户黏给任意 AI → 结果黏回来（还没做）
    C  自备 API key          ← v2 的主力和默认，见 openai_compat.py

C 走的是**官方 API**，不是网页版。豆包/DeepSeek 的网页版没有公开接口，
自动化访问违反服务条款、随时失效，还可能连累用户账号。

用哪一家由 ``library/settings.json`` 里的 ``provider`` 决定；预设表在
``providers.py``，加一家新 AI 通常只需要往表里加一行。

⚠ 成本提醒（只针对 A / CLI 这条路）
----------------------------------
Claude Code 每次启动都会自带一整套系统提示（工具定义、行为规范……），**约 2 万 token**。
所以哪怕只问两个字也要付这 2 万的输入费 —— 同样模型下单次成本比直连 API
高一个数量级。这是 v2 默认改成直连 API、界面不再提供 CLI 的原因。

具体花了多少钱由 ``book/pricing.py`` 按 token 用量算 —— 不要用 CLI 返回的
``total_cost_usd``，它在第三方网关下不可靠。

v1 的本机配置曾是：`~/.claude/settings.json` 把 `ANTHROPIC_BASE_URL` 指向
`https://api.deepseek.com/anthropic`，模型是 `deepseek-flash[1m]` ——
**程序是 Claude Code，模型是 DeepSeek**。v2 默认不再走这条路。
"""

from __future__ import annotations

from . import providers
from .base import Engine, extract_json
from .cli_claude import CliClaudeEngine
from .openai_compat import OpenAICompatEngine

#: 两种引擎的别名。用户可能在设置里手写，宽容一点。
_CLI_NAMES = ("claude-cli", "claude", "a")
_API_NAMES = ("openai-compat", "openai", "api", "c")


def get_engine(name: str | None = None) -> Engine:
    """按名字造一个引擎；不给名字就看设置，设置也没有就走 v2 的直连 API。

    **只在这里读一次设置**：``api._get_engine()`` 会缓存结果，
    改完设置要调 ``api.reset_engine()`` 才会生效。
    """
    if name is None:
        name = str(providers.load().get("engine") or "openai-compat")
    name = str(name).strip()

    if name in _CLI_NAMES:
        return CliClaudeEngine()
    if name in _API_NAMES:
        return OpenAICompatEngine.from_settings()
    from ..errors import UserValueError
    raise UserValueError("engine.unknown", f"不认识的引擎：{name}", name=name)


__all__ = [
    "Engine", "extract_json",
    "CliClaudeEngine", "OpenAICompatEngine",
    "providers", "get_engine",
]
