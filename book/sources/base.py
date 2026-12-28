"""数据来源的公共接口。

「数据来源」是本项目**四道可替换接缝**之一：

    数据来源  sources/       ← 这里
    外壳      run.py         （浏览器 / pywebview / Electron …）
    呈现      web/           （滚动 / 翻页）
    AI 引擎   engine/        （本机 claude / 粘贴给任意 AI / API key）

四道接缝都是同一个手法：**定义自己的内部格式，两边各写一个适配器**。
内容层永远不动，动的是入口和出口。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..model import SourceSession


class Source(ABC):
    """一切数据来源的共同接口。"""

    #: 适配器名字，写进日志和错误信息用
    name: str = "source"

    @abstractmethod
    def list_sessions(self) -> list[tuple[str, str]]:
        """列出所有会话。

        返回 ``[(session_id, 标题), ...]``，标题可能为空串。

        实现要求：**要快**。只读元数据，不要解析正文 ——
        这个方法会被界面反复调用。
        """

    @abstractmethod
    def read_session(self, session_id: str) -> SourceSession:
        """读取并完整解析一场会话。"""

    def ai_source_keys(self, session_id: str) -> list[str]:
        """这场会话来自哪个 AI,返回**稳定的内部键**,不是界面文案。

        默认实现:适配器名就是来源键(``claude-code`` / ``kimi-code`` …)。
        导入来源会重写它 —— 它的适配器名只有一个 ``imported``,但每本书
        其实来自不同的 AI(chatgpt / claude / kimi / doubao),键藏在文件
        的 meta 行里。

        为什么返回键而不是现成的名字:名字要跟着界面语言变(豆包/Doubao),
        那是 ``api.py`` 出口处的事;适配器只管"是谁"。
        """
        return [self.name]
