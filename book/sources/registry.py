"""来源注册表 —— 让上层不知道「这本书是谁写的」。

在只有一个来源的时候，``api.py`` 直接持有一个 ``ClaudeCodeSource`` 就够了。
现在多了「书内对话」，而且两种来源的 session id 形状完全不同：

    Claude Code   UUID（带连字符）
    live          32 位十六进制

上层不应该写 ``if sid.startswith(...)`` —— 那是把来源的细节漏进业务逻辑。
这里按 **sid → 适配器** 建一张索引，``read_session`` / ``mtime_of`` /
``source_name`` 全部按 sid 分发。

索引的一致性
------------
索引来自各适配器自己的 ``list_sessions()``。Claude Code 那边有 2 秒 TTL，
live 那边每次 glob —— 这正是我们想要的：**用户刚发的消息必须立刻可见**。
查不到的 sid 会触发一次重新扫描，然后仍然找不到才返回空。
"""

from __future__ import annotations

import time

from .base import Source
from .builtin import BuiltinSource
from .claude_code import ClaudeCodeSource
from .codex_cli import CodexSource
from .deepseek_harness import DeepSeekSource
from .gemini_cli import GeminiSource
from .imported import ImportedSource
from .kimi_code import KimiCodeSource
from .live import LiveSource


class SourceRegistry(Source):
    """把多个来源聚合成一个 ``Source``。"""

    name = "registry"

    def __init__(self, adapters: list[Source] | None = None) -> None:
        self.adapters: list[Source] = (
            list(adapters) if adapters is not None
            else [ClaudeCodeSource(), CodexSource(), KimiCodeSource(),
                  GeminiSource(), DeepSeekSource(), BuiltinSource(),
                  LiveSource(), ImportedSource()]
        )
        #: session_id -> 适配器。任何一次扫描都会整表替换。
        self._index: dict[str, Source] = {}
        #: 查不到又刚扫过的 sid -> 记录时间（秒）。布局里残留的已清理 id
        #: 会被反复查询，每次查不到都重扫全部适配器太贵；2 秒内的「查无
        #: 此人」直接返回，和各个适配器清单的 TTL 保持一致。
        self._missing: dict[str, float] = {}

    # ── 内部 ──────────────────────────────────────────────────────────

    def _scan(self) -> list[tuple[str, str]]:
        """问每个适配器要清单，同时重建索引。

        同一个 sid 只认第一个来源 —— 正常不会撞，撞了说明来源之间有
        命名冲突，先到先得比随机覆盖好。
        """
        pairs: list[tuple[str, str]] = []
        index: dict[str, Source] = {}
        for adapter in self.adapters:
            try:
                items = adapter.list_sessions()
            except OSError:
                continue
            for sid, title in items:
                if sid in index:
                    continue
                index[sid] = adapter
                pairs.append((sid, title))
        self._index = index
        return pairs

    def _adapter_for(self, session_id: str) -> Source | None:
        hit = self._index.get(session_id)
        if hit is not None:
            return hit
        now = time.monotonic()
        miss_at = self._missing.get(session_id)
        if miss_at is not None and now - miss_at < 2.0:
            return None
        self._scan()
        hit = self._index.get(session_id)
        if hit is None:
            if len(self._missing) > 1024:
                cutoff = now - 2.0
                self._missing = {k: v for k, v in self._missing.items()
                                 if v >= cutoff}
            self._missing[session_id] = now
        return hit

    def get(self, name: str) -> Source | None:
        """按适配器名字取实例（例如写侧要拿 ``live``）。"""
        return next((a for a in self.adapters if a.name == name), None)

    # ── Source 接口 ───────────────────────────────────────────────────

    def list_sessions(self) -> list[tuple[str, str]]:
        return self._scan()

    def read_session(self, session_id: str):
        adapter = self._adapter_for(session_id)
        if adapter is None:
            raise FileNotFoundError(f"找不到会话 {session_id}")
        return adapter.read_session(session_id)

    # ── 缓存戳 / 来源名 / 存在性 ──────────────────────────────────────

    def mtime_of(self, session_id: str) -> tuple[int, int]:
        """统一返回 ``(mtime_ns, size)``。

        两种来源的戳形状必须一致 —— 书架缓存把 ``(sid, stamp)`` 元组直接
        当键用，浮点和元组混在一起会让「缓存有没有变」的判断失去意义。
        """
        adapter = self._adapter_for(session_id)
        if adapter is None:
            return (0, 0)
        try:
            return adapter.mtime_of(session_id)
        except (OSError, ValueError):
            return (0, 0)

    def exists(self, session_id: str) -> bool:
        """只读判断 —— 不用 ``mtime > 0``，因为戳已经是元组了。"""
        return self.mtime_of(session_id) != (0, 0)

    def source_name(self, session_id: str) -> str:
        adapter = self._adapter_for(session_id)
        return adapter.name if adapter is not None else ""

    def ai_source_keys(self, session_id: str) -> list[str]:
        """这场会话来自哪个 AI(内部键,见 ``Source.ai_source_keys``)。"""
        adapter = self._adapter_for(session_id)
        if adapter is None:
            return []
        try:
            return adapter.ai_source_keys(session_id)
        except (OSError, ValueError):
            # 坏文件/坏 sid 不该让整个书架消失 —— 没有标签比没有书架好。
            return []


def default_registry() -> SourceRegistry:
    """生产用的注册表：Claude / Codex / Kimi / Gemini / DeepSeek
    + 教程 + 书内对话 + 导入。"""
    return SourceRegistry([ClaudeCodeSource(), CodexSource(), KimiCodeSource(),
                           GeminiSource(), DeepSeekSource(),
                           BuiltinSource(), LiveSource(), ImportedSource()])
