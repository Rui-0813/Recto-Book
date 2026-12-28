"""来源注册表测试 —— 多来源分发，不碰真实书库。

用假适配器验证「按 sid 分发」和「戳形状一致」；再确认生产注册表里
确实同时挂了 Claude Code、内置教程和书内对话。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_sources_registry.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book.model import BLOCK_TEXT, Block, SourceSession  # noqa: E402
from book.sources.base import Source  # noqa: E402
from book.sources.builtin import TUTORIAL_SID  # noqa: E402
from book.sources.live import LiveSource  # noqa: E402
from book.sources.registry import SourceRegistry, default_registry  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class FakeSource(Source):
    """内存里的一个来源，用来观察分发有没有走对适配器。"""

    def __init__(self, name: str, sid: str) -> None:
        self.name = name
        self.sid = sid

    def list_sessions(self):
        return [(self.sid, f"{self.name} 的书")]

    def read_session(self, session_id):
        return SourceSession(session_id=session_id, title=self.name, blocks=[
            Block(block_id="x:0", kind=BLOCK_TEXT, role="human", text=self.name),
        ])

    def mtime_of(self, session_id):
        return (123, 456) if session_id == self.sid else (0, 0)


def main() -> int:
    a = FakeSource("alpha", "a" * 32)
    b = FakeSource("beta", "b" * 32)

    with tempfile.TemporaryDirectory(prefix="registry-test-") as tmp:
        live = LiveSource(Path(tmp) / "live")
        sid = live.create_session()
        live.append_message(sid, "human", "书里聊出来的话")

        reg = SourceRegistry([a, b, live])

        print("── 1. 清单与分发 ───────────────────────────────────")
        pairs = dict(reg.list_sessions())
        check(len(pairs) == 3, "三个来源的会话都在", f"{len(pairs)} 场")
        check(pairs.get("a" * 32) == "alpha 的书", "alpha 的标题来自 alpha")
        check(pairs.get(sid) == "书里聊出来的话", "live 的标题来自 live")

        check(reg.read_session("a" * 32).title == "alpha", "read 分发到 alpha")
        check(reg.read_session(sid).blocks[0].text == "书里聊出来的话",
              "read 分发到 live")
        check(reg.source_name(sid) == "live", "source_name 分发正确")
        check(reg.source_name("a" * 32) == "alpha", "source_name 不是全局名")

        print("\n── 2. 戳形状 ───────────────────────────────────────")
        stamp = reg.mtime_of(sid)
        check(isinstance(stamp, tuple) and len(stamp) == 2,
              "live 戳是元组", repr(stamp))
        check(reg.mtime_of("a" * 32) == (123, 456), "假来源的戳原样透传")
        check(reg.mtime_of("c" * 32) == (0, 0), "未知 sid 返回 (0, 0)")
        check(not reg.exists("c" * 32), "未知 sid exists=False")
        check(reg.exists(sid), "live 会话 exists=True")

        print("\n── 3. 未知 sid ─────────────────────────────────────")
        try:
            reg.read_session("c" * 32)
            check(False, "未知 sid 应报找不到")
        except FileNotFoundError:
            check(True, "未知 sid 报 FileNotFoundError")

        print("\n── 4. 生产注册表 ───────────────────────────────────")
        prod = default_registry()
        check(prod.get("claude-code") is not None, "生产注册表挂着 Claude Code")
        check(prod.get("codex-cli") is not None, "生产注册表挂着 Codex CLI")
        check(prod.get("kimi-code") is not None, "生产注册表挂着 Kimi Code")
        check(prod.get("gemini") is not None, "生产注册表挂着 Gemini")
        check(prod.get("deepseek-harness") is not None,
              "生产注册表挂着 DeepSeek Harness")
        check(prod.get("builtin") is not None, "生产注册表挂着内置教程")
        check(prod.get("live") is not None, "生产注册表挂着 live")
        check(prod.get("imported") is not None, "生产注册表挂着导入来源")
        check(len(prod.adapters) == 8, "生产注册表正好八个适配器",
              f"{len(prod.adapters)} 个")
        check(prod.source_name(TUTORIAL_SID) == "builtin",
              "教程 sid 分发到 builtin")
        check(prod.get("live") is not live, "default_registry 每次都是新实例")
        check(prod.source_name(sid) == "live" or prod.source_name(sid) == "",
              "生产注册表也能识别 live（若被扫描到）")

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
